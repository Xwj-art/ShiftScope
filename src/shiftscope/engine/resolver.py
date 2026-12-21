"""engine.resolver —— 值语义查询与未标注值去重记 issue。

不认识"版本"，只认识 cfg.values 里用户打的标签。
值可为数值或字符串枚举（统一经 core.values 规范化）。
"""

from __future__ import annotations

from shiftscope.core import (
    EngineConfig,
    KIND_GEAR,
    UNLABELLED,
    ValidationIssue,
    Value,
    ValueDef,
    format_value,
    value_key,
)


class Resolver:
    def __init__(self, cfg: EngineConfig, issues: list[ValidationIssue]) -> None:
        self.cfg = cfg
        self.issues = issues
        self._noted: set[tuple[str, tuple[str, Value]]] = set()
        self._lookup_cache: dict[tuple[str, tuple[str, Value]], ValueDef | None] = {}
        self._ord_cache: dict[tuple[str, tuple[str, Value]], int | None] = {}

    def value_def(self, signal: str, value: Value) -> ValueDef | None:
        key = (signal, value_key(value))
        if key not in self._lookup_cache:
            vd = self.cfg.value_def(signal, value)
            self._lookup_cache[key] = vd
            if vd is None and key not in self._noted:
                self._noted.add(key)
                self.issues.append(
                    ValidationIssue(
                        "UNLABELLED_VALUE",
                        "WARN",
                        f"信号 {signal} 的取值 {format_value(value)} 未标注语义（按忽略处理）",
                        {"signal": signal, "value": format_value(value)},
                    )
                )
        return self._lookup_cache[key]

    def gear_label(self, signal: str, value: Value) -> str:
        vd = self.value_def(signal, value)
        if vd and vd.kind == KIND_GEAR and vd.label:
            return vd.label
        return UNLABELLED

    def gear_ordinal(self, signal: str, value: Value) -> int | None:
        key = (signal, value_key(value))
        if key not in self._ord_cache:
            vd = self.value_def(signal, value)
            self._ord_cache[key] = vd.ordinal if vd and vd.kind == KIND_GEAR else None
        return self._ord_cache[key]
