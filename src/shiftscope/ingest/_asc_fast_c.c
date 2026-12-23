/* CANoe ASC 帧扫描 C 扩展 —— ShiftScope 热路径
 *
 * 逐帧 python-can ASCReader 解析 257 万行需 ~20s（正则 + split + Message 对象）。
 * 本扩展用 C 按固定列格式批量解析，产出与 BLF C 扩展相同的四个 numpy 数组：
 *   (fids: int64[], timestamps: float64[], datas: uint8[N,64], lengths: int64[])
 *
 * 支持行格式（CANoe ASC 经典 CAN）：
 *   "  0.000000 2 18fe5be8x Rx d 8 57 ff ff 7d 7d ff 04 ff"
 *   字段: 时间 通道 CAN-ID(hex，后缀 x 表示扩展帧) 方向 d 长度 数据字节...
 * 不符合格式的行（注释/元数据/其他帧类型）跳过，与 python-can 回退路径一致。
 */
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <ctype.h>
#include <numpy/arrayobject.h>

#define MAX_DATA_LEN 64
#define EXT_ID_MASK 0x1FFFFFFFu

typedef struct {
    int64_t *fids;
    double  *ts;
    uint8_t *data;   /* N * 64 */
    int64_t *lens;
    size_t n;
    size_t cap;
} Frames;

static int frames_reserve(Frames *f, size_t need) {
    if (need <= f->cap) return 0;
    size_t cap = f->cap ? f->cap * 2 : 8192;
    while (cap < need) {
        if (cap > SIZE_MAX / 2) return -1;
        cap *= 2;
    }
    if (cap > SIZE_MAX / sizeof(int64_t)) return -1;
    if (cap > SIZE_MAX / MAX_DATA_LEN) return -1;
    int64_t *p = (int64_t *)realloc(f->fids, cap * sizeof(int64_t));
    if (!p) return -1;
    f->fids = p;
    p = (int64_t *)realloc(f->lens, cap * sizeof(int64_t));
    if (!p) return -1;
    f->lens = p;
    double *d = (double *)realloc(f->ts, cap * sizeof(double));
    if (!d) return -1;
    f->ts = d;
    uint8_t *b = (uint8_t *)realloc(f->data, cap * MAX_DATA_LEN);
    if (!b) return -1;
    f->data = b;
    f->cap = cap;
    return 0;
}

/* 跳过空白，返回新位置 */
static const char *skip_ws(const char *p, const char *end) {
    while (p < end && (*p == ' ' || *p == '\t')) ++p;
    return p;
}
/* 解析到空白为止的 token 长度 */
static size_t token_len(const char *p, const char *end) {
    const char *q = p;
    while (q < end && *q != ' ' && *q != '\t' && *q != '\r' && *q != '\n') ++q;
    return (size_t)(q - p);
}

/* 解析十六进制 CAN ID（可带 'x' 扩展标志），成功返回 1 */
static int parse_can_id(const char *p, size_t n, int *is_ext, uint32_t *id) {
    if (n == 0) return 0;
    *is_ext = 0;
    if (p[n - 1] == 'x' || p[n - 1] == 'X') { *is_ext = 1; --n; }
    if (n == 0 || n > 8) return 0;
    uint32_t v = 0;
    for (size_t i = 0; i < n; ++i) {
        char c = p[i];
        unsigned d;
        if (c >= '0' && c <= '9') d = (unsigned)(c - '0');
        else if (c >= 'a' && c <= 'f') d = (unsigned)(c - 'a' + 10);
        else if (c >= 'A' && c <= 'F') d = (unsigned)(c - 'A' + 10);
        else return 0;
        v = (v << 4) | d;
    }
    *id = v;
    return 1;
}

static int parse_hex_byte(const char *p, size_t n, uint8_t *out) {
    if (n != 2) return 0;
    unsigned hi, lo;
    if (p[0] >= '0' && p[0] <= '9') hi = (unsigned)(p[0] - '0');
    else if (p[0] >= 'a' && p[0] <= 'f') hi = (unsigned)(p[0] - 'a' + 10);
    else if (p[0] >= 'A' && p[0] <= 'F') hi = (unsigned)(p[0] - 'A' + 10);
    else return 0;
    if (p[1] >= '0' && p[1] <= '9') lo = (unsigned)(p[1] - '0');
    else if (p[1] >= 'a' && p[1] <= 'f') lo = (unsigned)(p[1] - 'a' + 10);
    else if (p[1] >= 'A' && p[1] <= 'F') lo = (unsigned)(p[1] - 'A' + 10);
    else return 0;
    *out = (uint8_t)((hi << 4) | lo);
    return 1;
}

static PyObject *asc_parse(PyObject *self, PyObject *args) {
    PyObject *text_obj;
    if (!PyArg_ParseTuple(args, "O", &text_obj)) return NULL;
    Py_ssize_t text_len = 0;
    const char *text = PyUnicode_AsUTF8AndSize(text_obj, &text_len);
    if (!text) return NULL;

    Frames f;
    memset(&f, 0, sizeof(f));
    const char *cur = text;
    const char *end = text + text_len;

    while (cur < end) {
        const char *line_end = cur;
        while (line_end < end && *line_end != '\n') ++line_end;

        const char *p = skip_ws(cur, line_end);
        /* 注释行或空行 */
        if (p >= line_end || *p == '/' || *p == ';') { cur = line_end + 1; continue; }

        /* 字段1: 时间戳（秒） */
        size_t l = token_len(p, line_end);
        if (l == 0) { cur = line_end + 1; continue; }
        char tbuf[64];
        if (l >= sizeof(tbuf)) { cur = line_end + 1; continue; }
        memcpy(tbuf, p, l); tbuf[l] = '\0';
        char *tend = NULL;
        double ts = strtod(tbuf, &tend);
        if (tend == tbuf || *tend != '\0') { cur = line_end + 1; continue; }
        p = skip_ws(p + l, line_end);

        /* 字段2: 通道号（忽略） */
        l = token_len(p, line_end);
        if (l == 0) { cur = line_end + 1; continue; }
        p = skip_ws(p + l, line_end);

        /* 字段3: CAN ID 或错误帧标记（如 "ErrorFrame"） */
        l = token_len(p, line_end);
        int is_ext = 0; uint32_t cid = 0;
        if (!parse_can_id(p, l, &is_ext, &cid)) {
            /* 错误帧：python-can 产出 arbitration_id=0、空 data 的 Message。
               此类帧不匹配任何 DBC 报文，但为全量一致性仍产出占位帧。 */
            if (frames_reserve(&f, f.n + 1) != 0) { PyErr_NoMemory(); goto fail; }
            memset(f.data + f.n * MAX_DATA_LEN, 0, MAX_DATA_LEN);
            f.fids[f.n] = 0;
            f.ts[f.n] = ts;
            f.lens[f.n] = 0;
            f.n++;
            cur = line_end + 1;
            continue;
        }
        p = skip_ws(p + l, line_end);

        /* 字段4: 方向 Rx/Tx（忽略） */
        l = token_len(p, line_end);
        if (l == 0) { cur = line_end + 1; continue; }
        p = skip_ws(p + l, line_end);

        /* 字段5: 必须是 'd'（经典 CAN 数据帧） */
        l = token_len(p, line_end);
        if (l != 1 || p[0] != 'd') { cur = line_end + 1; continue; }
        p = skip_ws(p + l, line_end);

        /* 字段6: 数据长度 */
        l = token_len(p, line_end);
        if (l == 0) { cur = line_end + 1; continue; }
        uint32_t dlen = 0;
        for (size_t i = 0; i < l; ++i) {
            if (p[i] < '0' || p[i] > '9') { dlen = 1000; break; }
            dlen = dlen * 10 + (uint32_t)(p[i] - '0');
        }
        if (dlen > MAX_DATA_LEN) { cur = line_end + 1; continue; }
        p = skip_ws(p + l, line_end);

        if (frames_reserve(&f, f.n + 1) != 0) { PyErr_NoMemory(); goto fail; }
        size_t row = f.n * MAX_DATA_LEN;
        memset(f.data + row, 0, MAX_DATA_LEN);
        /* 数据字节：最多 dlen 个两字符 hex token */
        for (uint32_t b = 0; b < dlen; ++b) {
            p = skip_ws(p, line_end);
            l = token_len(p, line_end);
            uint8_t val = 0;
            if (!parse_hex_byte(p, l, &val)) break;   /* 残缺数据：剩余保持 0 */
            f.data[row + b] = val;
            p += l;
        }

        /* 帧 ID：扩展帧去掉 x 标志后即 arbitration_id；python-can 对 ext 帧
           的 arbitration_id 就是 ID 数值，与 BLF 路径一致 */
        f.fids[f.n] = (int64_t)(cid & EXT_ID_MASK);
        f.ts[f.n] = ts;
        f.lens[f.n] = (int64_t)dlen;
        f.n++;

        cur = line_end + 1;
    }

    if (f.n == 0) {
        PyErr_SetString(PyExc_ValueError, "no CAN frames parsed from ASC");
        goto fail;
    }

    npy_intp d1[1] = {(npy_intp)f.n};
    npy_intp d2[2] = {(npy_intp)f.n, MAX_DATA_LEN};
    PyObject *a_fids = PyArray_SimpleNewFromData(1, d1, NPY_INT64, f.fids);
    PyObject *a_ts   = PyArray_SimpleNewFromData(1, d1, NPY_DOUBLE, f.ts);
    PyObject *a_data = PyArray_SimpleNewFromData(2, d2, NPY_UINT8, f.data);
    PyObject *a_lens = PyArray_SimpleNewFromData(1, d1, NPY_INT64, f.lens);
    if (!a_fids || !a_ts || !a_data || !a_lens) {
        Py_XDECREF(a_fids); Py_XDECREF(a_ts);
        Py_XDECREF(a_data); Py_XDECREF(a_lens);
        goto fail;
    }
    PyArray_ENABLEFLAGS((PyArrayObject *)a_fids, NPY_ARRAY_OWNDATA);
    PyArray_ENABLEFLAGS((PyArrayObject *)a_ts,   NPY_ARRAY_OWNDATA);
    PyArray_ENABLEFLAGS((PyArrayObject *)a_data, NPY_ARRAY_OWNDATA);
    PyArray_ENABLEFLAGS((PyArrayObject *)a_lens, NPY_ARRAY_OWNDATA);

    PyObject *ret = PyTuple_Pack(4, a_fids, a_ts, a_data, a_lens);
    Py_DECREF(a_fids); Py_DECREF(a_ts); Py_DECREF(a_data); Py_DECREF(a_lens);
    return ret;

fail:
    free(f.fids); free(f.ts); free(f.data); free(f.lens);
    return NULL;
}

static PyMethodDef AscMethods[] = {
    {"parse", asc_parse, METH_VARARGS,
     "parse(text) -> (fids, timestamps, datas, lengths)"},
    {NULL, NULL, 0, NULL}
};

static struct PyModuleDef ascmodule = {
    PyModuleDef_HEAD_INIT,
    "_asc_fast_c",
    "ASC frame scanning C extension for ShiftScope",
    -1,
    AscMethods
};

PyMODINIT_FUNC PyInit__asc_fast_c(void) {
    import_array();
    return PyModule_Create(&ascmodule);
}
