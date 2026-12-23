"""真实测试数据的统一路径与按需解压。

仓库里的真实案例位于 ``tests/data/``：
- ``blf/`` / ``dbc/`` / ``asc/自学习三.asc`` 直接入库；
- 超过 GitHub 单文件 100MB 限制的两个大文件以 ``.gz`` 入库
  （ND02513 ASC、MSCFGSEQ MDF3），首次使用时按需解压到同目录。

不要在测试或脚本里写死 /tmp、U 盘或桌面绝对路径。
"""
from __future__ import annotations

import gzip
import shutil
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_ROOT = REPO_ROOT / "tests" / "data"


def data_path(rel: str, *, extract: bool = False) -> Path:
    """返回 ``tests/data/<rel>`` 的路径；``extract=True`` 时按需解压同名 .gz。"""
    path = DATA_ROOT / rel
    if extract and not path.exists():
        gz = Path(str(path) + ".gz")
        if gz.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".part")
            with gzip.open(gz, "rb") as src, open(tmp, "wb") as dst:
                shutil.copyfileobj(src, dst, length=1024 * 1024)
            tmp.replace(path)
    return path
