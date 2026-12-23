/* BLF 帧扫描 C 扩展 —— ShiftScope 热路径
 *
 * 职责：接收已解压的容器字节串，一次性扫描全部 LOBJ 对象，输出
 *   (fids: int64[], timestamps: float64[], datas: uint8[N,64], lengths: int64[])
 *
 * 与 blf_fast.py 的 numpy 向量化实现语义完全一致（已全量比对 887481 帧）。
 * 不在 C 层做 zlib 解压：解压交由 Python 标准库，避免 Windows 分发额外 DLL。
 */
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <numpy/arrayobject.h>

#define MAX_DATA_LEN 64
#define OBJ_BASE_SIZE 16

#define OT_CAN_MESSAGE      1
#define OT_CAN_MESSAGE2     86
#define OT_CAN_ERROR_EXT    73
#define OT_CAN_FD_MESSAGE   100
#define OT_CAN_FD_MESSAGE64 101
#define EXT_ID_MASK 0x1FFFFFFFu

typedef struct {
    int64_t *fids;
    double  *ts;
    uint8_t *data;   /* N * 64 */
    int64_t *lens;
    size_t n;
    size_t cap;
} Frames;

static inline uint16_t rd16(const uint8_t *p) {
    return (uint16_t)((uint16_t)p[0] | ((uint16_t)p[1] << 8));
}
static inline uint32_t rd32(const uint8_t *p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}
static inline uint64_t rd64(const uint8_t *p) {
    return (uint64_t)rd32(p) | ((uint64_t)rd32(p + 4) << 32);
}
static inline int supported_type(uint32_t t) {
    return t == OT_CAN_MESSAGE || t == OT_CAN_MESSAGE2 ||
           t == OT_CAN_ERROR_EXT || t == OT_CAN_FD_MESSAGE ||
           t == OT_CAN_FD_MESSAGE64;
}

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

/* 扫描单个容器。arr/n 为解压后的容器字节。 */
static int scan_container(Frames *f, const uint8_t *arr, size_t n, double start) {
    size_t pos = 0;
    while (n >= 4 && pos <= n - 4) {
        const uint8_t *q = (const uint8_t *)memchr(arr + pos, 'L', n - pos);
        if (!q) break;
        size_t p = (size_t)(q - arr);
        if (p + 4 > n || memcmp(q, "LOBJ", 4) != 0 || p + OBJ_BASE_SIZE > n) {
            pos = p + 1;
            continue;
        }
        uint16_t hsize = rd16(arr + p + 4);
        uint16_t hver  = rd16(arr + p + 6);
        uint32_t objsz = rd32(arr + p + 8);
        uint32_t otype = rd32(arr + p + 12);

        if (hsize < 16 || hsize > 128 || (hver != 1 && hver != 2) ||
            (size_t)objsz > n - p || !supported_type(otype)) {
            pos = p + 1;
            continue;
        }

        /* flags: v1 低 2 字节，v2 低 1 字节；timestamp 固定在 +24 */
        uint64_t flags = (hver == 1) ? (uint64_t)rd16(arr + p + 16)
                                     : (uint64_t)arr[p + 16];
        uint64_t raw_ts = rd64(arr + p + 24);
        double ts = start + (flags == 1 ? (double)raw_ts * 1e-5
                                        : (double)raw_ts * 1e-9);

        /* CAN_ERROR_EXT 在 numpy 实现里 cid/dlen 均为 0，保持同语义 */
        uint32_t cid = 0;
        size_t doff = 0, dlen = 0;
        if (otype == OT_CAN_MESSAGE || otype == OT_CAN_MESSAGE2 ||
            otype == OT_CAN_FD_MESSAGE) {
            size_t o = p + hsize + 5;
            if (o + 4 <= n) cid = rd32(arr + o);
            size_t dl_pos = p + hsize + (otype == OT_CAN_FD_MESSAGE ? 6 : 4);
            if (dl_pos < n) dlen = arr[dl_pos];
            doff = p + hsize + 9;
        } else if (otype == OT_CAN_FD_MESSAGE64) {
            size_t o = p + hsize + 4;
            if (o + 4 <= n) cid = rd32(arr + o);
            size_t d2 = p + hsize + 2;
            size_t de = p + hsize + 35;
            if (d2 < n) dlen = arr[d2];
            if (de < n && arr[de] != 0 && arr[de] < dlen) dlen = arr[de];
            doff = p + hsize + 40;
        }

        if (frames_reserve(f, f->n + 1) != 0) return -1;

        size_t row = f->n * MAX_DATA_LEN;
        for (size_t c = 0; c < MAX_DATA_LEN; ++c) {
            size_t idx = doff + c;
            uint8_t v = arr[idx < n ? idx : n - 1];
            f->data[row + c] = (c < dlen) ? v : 0;
        }
        f->fids[f->n] = (int64_t)(cid & EXT_ID_MASK);
        f->ts[f->n] = ts;
        f->lens[f->n] = (int64_t)dlen;
        f->n++;

        pos = p + 4;   /* 后续对象从当前 sig 之后继续找 */
    }
    return 0;
}

static PyObject *blf_parse(PyObject *self, PyObject *args) {
    PyObject *seq_obj, *start_obj, *count_obj;
    if (!PyArg_ParseTuple(args, "OOO", &seq_obj, &start_obj, &count_obj))
        return NULL;

    PyObject *fast = PySequence_Fast(seq_obj, "containers must be a sequence");
    if (!fast) return NULL;
    Py_ssize_t ncont = PySequence_Fast_GET_SIZE(fast);

    double start = PyFloat_AsDouble(start_obj);
    if (PyErr_Occurred()) { Py_DECREF(fast); return NULL; }
    long long object_count = PyLong_AsLongLong(count_obj);
    if (PyErr_Occurred()) { Py_DECREF(fast); return NULL; }

    Frames f;
    memset(&f, 0, sizeof(f));

    for (Py_ssize_t i = 0; i < ncont; ++i) {
        PyObject *item = PySequence_Fast_GET_ITEM(fast, i);
        if (!PyBytes_Check(item)) {
            PyErr_SetString(PyExc_TypeError, "container must be bytes");
            goto fail;
        }
        const uint8_t *arr = (const uint8_t *)PyBytes_AS_STRING(item);
        size_t n = (size_t)PyBytes_GET_SIZE(item);
        if (n < 16) continue;
        if (scan_container(&f, arr, n, start) != 0) {
            PyErr_NoMemory();
            goto fail;
        }
    }
    Py_DECREF(fast);
    fast = NULL;

    if (f.n == 0) {
        PyErr_SetString(PyExc_ValueError, "no frames");
        goto fail;
    }
    /* 与 numpy 版一致的宽松校验：损坏容器跳过时帧数会偏少 */
    long long tolerance = ncont * 2;
    if (tolerance < 10) tolerance = 10;
    if (object_count > 0 && (long long)f.n + tolerance < object_count) {
        PyErr_Format(PyExc_ValueError, "frame count check failed: %zu vs %lld",
                     f.n, object_count);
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
    if (fast) Py_DECREF(fast);
    free(f.fids); free(f.ts); free(f.data); free(f.lens);
    return NULL;
}

static PyMethodDef BlfMethods[] = {
    {"parse", blf_parse, METH_VARARGS,
     "parse(containers, start_timestamp, object_count) -> (fids, timestamps, datas, lengths)"},
    {NULL, NULL, 0, NULL}
};

static struct PyModuleDef blfmodule = {
    PyModuleDef_HEAD_INIT,
    "_blf_fast_c",
    "BLF frame scanning C extension for ShiftScope",
    -1,
    BlfMethods
};

PyMODINIT_FUNC PyInit__blf_fast_c(void) {
    import_array();
    return PyModule_Create(&blfmodule);
}
