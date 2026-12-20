"""Bounded, keyless Antigravity CLI synthesis using the local user's signed-in account."""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from advisor.llm.codex_cli import is_codex_profile
from advisor.llm.codex_runtime import runtime_environment


class AgyCLIError(ValueError):
    """Terminal Antigravity CLI failure; callers must not retry or substitute mock output."""


def is_agy_profile(profile: dict[str, Any]) -> bool:
    return profile.get("provider_type") == "agy_cli" or profile.get("api_style") == "agy_cli"


def is_keyless_profile(profile: dict[str, Any]) -> bool:
    return is_codex_profile(profile) or is_agy_profile(profile)


def binary_for(profile: dict[str, Any]) -> str:
    if profile.get("agy_binary"):
        return str(profile["agy_binary"])
    found = shutil.which("agy")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/agy", "/usr/local/bin/agy"):
        if Path(candidate).is_file():
            return candidate
    return "agy"


_TRANSIENT_NETWORK_TOKENS = (
    "eof",
    "connection reset",
    "broken pipe",
    "tls handshake",
    "i/o timeout",
    "connection refused",
    "remote error",
    "http2: client connection lost",
)


def _is_transient_startup_network_error(err_msg: str, elapsed_seconds: float) -> bool:
    """Only retry fast startup network/TLS drops (<30s); never retry long timeouts or model errors."""
    if elapsed_seconds > 30.0:
        return False
    lower = (err_msg or "").lower()
    return any(tok in lower for tok in _TRANSIENT_NETWORK_TOKENS)


def complete(
    profile: dict[str, Any],
    messages: list[dict[str, str]],
    response_format: str,
    timeout: int,
    cancel_event: threading.Event | None = None,
) -> tuple[str, dict[str, Any]]:
    binary = binary_for(profile)
    if not Path(binary).is_file():
        raise AgyCLIError("未找到 Antigravity CLI（agy），请运行 brew install --cask antigravity-cli 并登录")
    limit = min(max(float(timeout), 5), 1800)
    if cancel_event and cancel_event.is_set():
        raise AgyCLIError("Antigravity 分析已取消")

    max_attempts = 2
    for attempt in range(max_attempts):
        started = time.monotonic()
        try:
            return _complete_once(binary, profile, messages, response_format, limit, cancel_event)
        except AgyCLIError as exc:
            elapsed = time.monotonic() - started
            if attempt < max_attempts - 1 and _is_transient_startup_network_error(str(exc), elapsed):
                if cancel_event and cancel_event.is_set():
                    raise
                time.sleep(1.5)
                continue
            raise
    raise AgyCLIError("Antigravity CLI 调用失败")


def _complete_once(
    binary: str,
    profile: dict[str, Any],
    messages: list[dict[str, str]],
    response_format: str,
    limit: float,
    cancel_event: threading.Event | None = None,
) -> tuple[str, dict[str, Any]]:
    with tempfile.TemporaryDirectory(prefix="advisor-agy-") as folder:
        root = Path(folder)
        preamble = (
            "You are the final research synthesis engine for 椒盐研究. "
            "Use strictly Simplified Chinese with full-width Chinese punctuation. "
            "Use the supplied evidence and conversation as primary input; state missing evidence and uncertainty explicitly. "
            "CRITICAL EXECUTION RULES: Read ONLY the single staged file `research_input.json` once. "
            "Do NOT run shell commands, do NOT call web search, browser, or MCP tools, and do NOT invoke subagents. "
            "Complete the full synthesis directly in a single turn without extra tool loops. "
            + (
                "Return a single valid JSON object only, with no markdown code fences.\n\n"
                if response_format == "json"
                else "Return the requested report directly in clean Markdown.\n\n"
            )
        )
        payload_text = json.dumps(messages, ensure_ascii=False)
        args = [
            binary,
            "--output-format",
            "json",
            "--disable-slash-commands",
            "--print-timeout",
            f"{int(limit)}s",
        ]
        model = str(profile.get("model") or "").strip()
        if model and model not in {"unknown", "default", "agy-default"}:
            args.extend(["--model", model])
        effort = str(profile.get("effort") or "").strip()
        if effort and not model.endswith(("-low", "-medium", "-high", "-xhigh", "-max")):
            args.extend(["--effort", effort])

        # Always stage research context to a 0600 temp file so sensitive prompts/holdings never appear in argv (`ps`).
        input_path = root / "research_input.json"
        fd = os.open(str(input_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload_text)
        args.extend(["--add-dir", folder])
        prompt_arg = (
            preamble
            + f"The full structured evidence messages are stored at `{input_path}`. "
            "Read that file and produce the final output directly."
        )
        args.append(f"--print={prompt_arg}")

        with (root / "stdout.json").open("w+", encoding="utf-8") as stdout, (root / "stderr.txt").open("w+", encoding="utf-8") as stderr:
            try:
                process = subprocess.Popen(
                    args,
                    stdin=subprocess.DEVNULL,
                    stdout=stdout,
                    stderr=stderr,
                    cwd=folder,
                    start_new_session=True,
                    env=runtime_environment(),
                )
            except OSError as exc:
                raise AgyCLIError("无法启动 Antigravity CLI，请检查安装和登录状态") from exc

            deadline = time.monotonic() + limit + 15
            try:
                while process.poll() is None:
                    if cancel_event and cancel_event.is_set():
                        raise AgyCLIError("Antigravity 分析已取消")
                    if time.monotonic() >= deadline:
                        raise AgyCLIError(f"Antigravity 分析超时（{limit:g} 秒）")
                    time.sleep(0.1)
            finally:
                if process.poll() is None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()

            stdout.flush()
            stderr.flush()
            stdout.seek(0)
            stderr.seek(0)
            raw_out = stdout.read().strip()
            raw_err = stderr.read().strip()

            parsed: dict[str, Any] | None = None
            for line in reversed(raw_out.splitlines()):
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    candidate = json.loads(line)
                    if isinstance(candidate, dict):
                        parsed = candidate
                        break
                except json.JSONDecodeError:
                    continue

            if process.returncode != 0:
                parsed_err = str((parsed or {}).get("error") or "").strip()
                # Do not expose raw CLI stderr (may contain local paths, auth tokens, or config details).
                err_msg = parsed_err[:200] if parsed_err else f"退出码 {process.returncode}（请检查 agy 登录与网络状态）"
                raise AgyCLIError(f"Antigravity CLI 调用失败：{err_msg}")
            if not parsed:
                raise AgyCLIError("Antigravity CLI 未返回有效 JSON 响应")
            if str(parsed.get("status") or "").upper() not in {"SUCCESS", "OK", ""}:
                raise AgyCLIError(f"Antigravity CLI 返回错误：{parsed.get('error') or parsed.get('status')}")

            text = str(parsed.get("response") or "").strip()
            if not text:
                raise AgyCLIError("Antigravity CLI 返回空内容")
            if response_format == "json":
                cleaned = text
                if cleaned.startswith("```"):
                    cleaned = "\n".join(line for line in cleaned.splitlines() if not line.strip().startswith("```")).strip()
                try:
                    obj = json.loads(cleaned)
                    if not isinstance(obj, dict):
                        raise ValueError("object required")
                    text = cleaned
                except ValueError as exc:
                    raise AgyCLIError("Antigravity CLI 未返回有效 JSON 对象") from exc

            usage = dict(parsed.get("usage") or {})
            usage["total_tokens"] = int(
                usage.get("total_tokens")
                or (int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0))
            )
            usage["engine"] = "agy_cli"
            return text, usage
