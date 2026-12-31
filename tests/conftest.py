import sys
from pathlib import Path

# src layout：保证未安装包时也能 import shiftscope
SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import pytest  # noqa: E402

import fixtures  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_signal_disk_cache(monkeypatch):
    """默认测试纯内存路径；磁盘索引/列缓存在专用测试中通过 tmp 目录显式开启。"""
    monkeypatch.setenv("SHIFTSCOPE_SIGNAL_DISK_CACHE_MB", "0")
    monkeypatch.setenv("SHIFTSCOPE_SIGNAL_CACHE_MB", "0")


@pytest.fixture()
def g1_bundle():
    return fixtures.g1_bundle()


@pytest.fixture()
def g1_config():
    return fixtures.g1_config()


@pytest.fixture()
def p1_bundle():
    return fixtures.p1_bundle()


@pytest.fixture()
def p1_config():
    return fixtures.p1_config()
