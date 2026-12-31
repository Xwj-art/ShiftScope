"""core.logging_setup —— 统一日志配置（每次运行一个 UTF-8 日志文件）。

目标：出问题时能仅凭日志还原「用户做了什么 → 程序读了哪个文件/信号 →
耗时多久 → 成功还是失败」。因此：

- 日志落在用户本机可写目录：``%LOCALAPPDATA%\\ShiftScope\\logs``
  （可用环境变量 ``SHIFTSCOPE_LOG_DIR`` 覆盖；非 Windows 回退
  ``~/.shiftscope/logs``）；每次启动新建 ``shiftscope_<时间>_<pid>.log``，
  只保留最近 30 个，避免无限增长。
- 文件日志默认 DEBUG（含逐文件/逐信号耗时、缓存命中），控制台仅 WARNING。
  可用环境变量 ``SHIFTSCOPE_LOG_LEVEL``（DEBUG/INFO/WARNING/...）调整。
- 安装 ``sys.excepthook`` / ``threading.excepthook`` 以及 Qt 消息处理器：
  未捕获异常、Qt 警告（如平台插件/对话框异常）也写进同一份日志。
- 模块级不 import PySide6（Qt 处理器在运行时惰性导入），可在无 Qt 环境使用。
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import platform
import sys
import threading
import time
from pathlib import Path

_RUN_TS = time.strftime("%Y%m%d_%H%M%S")
_LOG_FORMAT = "%(asctime)s.%(msecs)03d %(levelname)-7s [%(threadName)s] %(name)s: %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
_KEEP_FILES = 30
_FILE_MAX_BYTES = 8 * 1024 * 1024
_FILE_BACKUPS = 3

_configured = False
_current_file: Path | None = None


def log_dir() -> Path:
    """日志目录：SHIFTSCOPE_LOG_DIR → %LOCALAPPDATA%/ShiftScope/logs → ~/.shiftscope/logs。"""
    env = os.environ.get("SHIFTSCOPE_LOG_DIR", "").strip()
    if env:
        return Path(env)
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if base:
        return Path(base) / "ShiftScope" / "logs"
    return Path.home() / ".shiftscope" / "logs"


def current_log_file() -> Path | None:
    """本次运行的日志文件路径（未初始化时为 None）。"""
    return _current_file


def _prune_logs(folder: Path) -> None:
    try:
        files = sorted(
            (p for p in folder.glob("shiftscope_*.log") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in files[_KEEP_FILES:]:
            try:
                old.unlink()
            except OSError:
                pass
    except OSError:
        pass


def _install_excepthooks() -> None:
    log = logging.getLogger("shiftscope.uncaught")

    def _sys_hook(exc_type, exc, tb):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        log.critical("未捕获异常", exc_info=(exc_type, exc, tb))

    def _thread_hook(args):
        if issubclass(args.exc_type, SystemExit):
            return
        log.critical(
            "线程 %s 未捕获异常",
            getattr(args.thread, "name", "?"),
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = _sys_hook
    threading.excepthook = _thread_hook


def install_qt_message_handler() -> None:
    """把 Qt 的 qWarning/qCritical 等消息转到日志（Qt 插件/对话框异常可见）。"""
    try:
        from PySide6.QtCore import QtMsgType, qInstallMessageHandler
    except Exception:  # pragma: no cover - 无 Qt 环境
        return

    log = logging.getLogger("shiftscope.qt")
    level_map = {
        QtMsgType.QtDebugMsg: logging.DEBUG,
        QtMsgType.QtInfoMsg: logging.INFO,
        QtMsgType.QtWarningMsg: logging.WARNING,
        QtMsgType.QtCriticalMsg: logging.ERROR,
        QtMsgType.QtFatalMsg: logging.CRITICAL,
    }

    def handler(mode, context, message):  # noqa: ANN001
        level = level_map.get(mode, logging.INFO)
        where = ""
        if context is not None and getattr(context, "file", ""):
            where = f" ({context.file}:{context.line})"
        log.log(level, "[Qt] %s%s", message, where)

    try:
        qInstallMessageHandler(handler)
    except Exception:  # pragma: no cover
        pass


def setup_logging(level: str | None = None) -> Path | None:
    """配置 root/shiftscope 日志处理器并返回本次日志文件路径。

    重复调用安全（只配置一次）。文件写入失败（目录不可写等）时静默降级为
    仅控制台日志，不影响功能。
    """
    global _configured, _current_file
    if _configured:
        return _current_file
    _configured = True

    app_level_name = (level or os.environ.get("SHIFTSCOPE_LOG_LEVEL") or "DEBUG").upper()
    app_level = getattr(logging, app_level_name, logging.DEBUG)

    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    formatter = logging.Formatter(_LOG_FORMAT, datefmt=_DATE_FORMAT)

    console = logging.StreamHandler(sys.stderr)
    console.setLevel(logging.WARNING)
    console.setFormatter(formatter)
    root.addHandler(console)

    try:
        folder = log_dir()
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"shiftscope_{_RUN_TS}_{os.getpid()}.log"
        file_handler = logging.handlers.RotatingFileHandler(
            path, maxBytes=_FILE_MAX_BYTES, backupCount=_FILE_BACKUPS,
            encoding="utf-8", delay=False,
        )
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
        _current_file = path
        _prune_logs(folder)
    except Exception as exc:  # pragma: no cover - 取决于磁盘权限
        root.warning("日志文件初始化失败，仅输出到控制台: %s", exc)

    app_log = logging.getLogger("shiftscope")
    app_log.setLevel(app_level)
    # 第三方库降噪：只在文件里保留 WARNING 以上
    for noisy in ("asammdf", "cantools", "can", "matplotlib", "PIL"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    _install_excepthooks()
    install_qt_message_handler()
    log_banner()
    return _current_file


def log_banner() -> None:
    """记录运行环境信息：排障时先看这一段判断环境差异。"""
    log = logging.getLogger("shiftscope.startup")
    log.info("=" * 72)
    log.info("ShiftScope 启动 pid=%s python=%s", os.getpid(), sys.version.split()[0])
    log.info("平台: %s", platform.platform())
    log.info("可执行文件: %s", sys.executable)
    log.info("启动参数: %s", sys.argv)
    log.info("当前目录: %s", os.getcwd())
    log.info("日志文件: %s", _current_file)
    log.info("帧缓存上限: %s MB (环境变量 SHIFTSCOPE_FRAME_CACHE_MB 可调)",
             os.environ.get("SHIFTSCOPE_FRAME_CACHE_MB", "768"))
    log.info("=" * 72)


__all__ = [
    "log_dir", "current_log_file", "setup_logging", "log_banner",
    "install_qt_message_handler",
]
