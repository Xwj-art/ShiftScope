"""ShiftScope 统一异常类型。

层间只允许抛出本模块定义的异常（或其子类），禁止裸 Exception 穿透层边界。
"""

from __future__ import annotations


class ShiftScopeError(Exception):
    """所有 ShiftScope 异常的基类。"""


class FormatNotRecognizedError(ShiftScopeError):
    """无法按文件头签名识别数据文件格式。"""


class UnknownSignalError(ShiftScopeError):
    """按名称取信号失败（信号不存在于该 Recording）。"""


class ConfigError(ShiftScopeError):
    """配置不合法或缺少必要配置（如 BLF 缺 DBC）。"""


class EngineError(ShiftScopeError):
    """引擎分析过程中的不可恢复错误。"""


class ExportError(ShiftScopeError):
    """导出失败（如输出文件被占用）。"""
