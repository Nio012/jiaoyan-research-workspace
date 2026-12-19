from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


VERSION_PATTERN = re.compile(r"<!--\s*prompt-version:\s*([0-9]+\.[0-9]+\.[0-9]+)\s*-->")
VARIABLE_PATTERN = re.compile(r"{{\s*([A-Za-z_][A-Za-z0-9_]*)\s*}}")


@dataclass(frozen=True, slots=True)
class RenderedPrompt:
    name: str
    version: str
    text: str
    path: Path


class PromptRenderer:
    def __init__(self, prompt_root: Path):
        self.root = prompt_root

    def load(self, name: str) -> RenderedPrompt:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            raise ValueError("Prompt 名称不合法")
        path = (self.root / f"{name}.md").resolve()
        if self.root.resolve() not in path.parents or not path.exists():
            raise FileNotFoundError(f"Prompt 模板不存在: {name}")
        text = path.read_text(encoding="utf-8")
        match = VERSION_PATTERN.search(text)
        if not match:
            raise ValueError(f"Prompt 模板缺少版本: {name}")
        return RenderedPrompt(name=name, version=match.group(1), text=text, path=path)

    def render(self, name: str, values: dict[str, Any]) -> RenderedPrompt:
        template = self.load(name)
        required = set(VARIABLE_PATTERN.findall(template.text))
        missing = sorted(key for key in required if key not in values)
        if missing:
            raise ValueError(f"缺少 Prompt 变量: {', '.join(missing)}")
        text = VARIABLE_PATTERN.sub(lambda match: str(values[match.group(1)]), template.text)
        return RenderedPrompt(name=name, version=template.version, text=text, path=template.path)
