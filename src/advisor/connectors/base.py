from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class FetchResult:
    data: Any
    source: str
    from_cache: bool = False
    warnings: list[str] = field(default_factory=list)


def safe_fetch(call: Callable[[], Any], source: str, fallback: Callable[[], Any] | None = None) -> FetchResult:
    try:
        return FetchResult(call(), source)
    except Exception as exc:
        warning = f"{source} 不可用: {type(exc).__name__}: {exc}"
        if fallback:
            try:
                return FetchResult(fallback(), source, from_cache=True, warnings=[warning])
            except Exception as fallback_exc:
                warning += f"；降级失败: {fallback_exc}"
        return FetchResult(None, source, warnings=[warning])

