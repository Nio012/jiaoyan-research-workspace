"""Local MCP configuration bridge. Credentials never enter data snapshots."""
from __future__ import annotations

import copy
import json
import os
import shlex
import subprocess
import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import requests


class MCPError(RuntimeError):
    def __init__(self, message: str, *, category: str = "error"):
        super().__init__(message)
        self.category = category


_DISCOVER_LOCK = threading.Lock()
_DISCOVER_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}
_DISCOVER_TTL_SECONDS = 15.0

_STATUS_LOCK = threading.Lock()
_STATUS_CACHE: dict[str, tuple[float, list[dict]]] = {}
_STATUS_TTL_SECONDS = 60.0


class ResearchMCP:
    def __init__(self, config, timeout=20):
        self.config = config
        self.timeout = timeout
        self.headers = {"Accept": "application/json, text/event-stream"}
        self.sequence = 0
        self.ready = False

    def _request(self, method, params, notification=False):
        self.sequence += 1
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            body["id"] = self.sequence
        last_exc = None
        for attempt in range(2):
            try:
                with requests.post(
                    self.config["url"],
                    json=body,
                    headers=self.headers,
                    timeout=self.timeout,
                    stream=True,
                    allow_redirects=False,
                ) as response:
                    if response.status_code in (401, 403):
                        raise MCPError(f"MCP 鉴权失败 (HTTP {response.status_code})", category="auth")
                    if response.status_code >= 500:
                        raise MCPError(f"MCP 服务端错误 (HTTP {response.status_code})", category="server")
                    if response.status_code >= 300:
                        raise MCPError(f"MCP HTTP {response.status_code}", category="http")
                    if response.headers.get("Mcp-Session-Id"):
                        self.headers["Mcp-Session-Id"] = response.headers["Mcp-Session-Id"]
                    if notification:
                        return {}
                    if "text/event-stream" in response.headers.get("Content-Type", ""):
                        size = 0
                        for line in response.iter_lines():
                            size += len(line)
                            if size > 8_000_000:
                                raise MCPError("MCP 响应过大", category="parse")
                            if line.startswith(b"data:"):
                                result = json.loads(line[5:])
                                if result.get("id") == self.sequence:
                                    break
                        else:
                            raise MCPError("MCP 未返回结果", category="parse")
                    else:
                        raw = bytearray()
                        for chunk in response.iter_content(8192):
                            raw.extend(chunk)
                            if len(raw) > 8_000_000:
                                raise MCPError("MCP 响应过大", category="parse")
                        result = json.loads(raw)
                    if result.get("error"):
                        raise MCPError("MCP 服务返回错误", category="server")
                    return result.get("result", {})
            except MCPError:
                raise
            except requests.Timeout as exc:
                last_exc = exc
                if attempt == 0:
                    time.sleep(0.35)
                    continue
                raise MCPError("MCP 请求超时", category="timeout") from exc
            except requests.RequestException as exc:
                last_exc = exc
                if attempt == 0:
                    time.sleep(0.35)
                    continue
                raise MCPError("MCP 网络连接失败", category="network") from exc
            except (ValueError, json.JSONDecodeError) as exc:
                raise MCPError("MCP 响应解析失败", category="parse") from exc
            except Exception as exc:
                last_exc = exc
                if attempt == 0:
                    time.sleep(0.35)
                    continue
        raise MCPError("MCP 网络或响应解析失败", category="network") from last_exc

    def connect(self):
        if self.ready:
            return
        self.headers.update(self.config.get("http_headers") or self.config.get("headers") or {})
        helper = self.config.get("http_headers_helper")
        if helper:
            try:
                result = subprocess.run(shlex.split(helper), capture_output=True, timeout=10, check=True, text=True)
                headers = json.loads(result.stdout)
                if not isinstance(headers, dict):
                    raise ValueError()
                self.headers.update(headers)
            except Exception:
                raise MCPError("MCP 凭据读取失败", category="auth") from None
        result = self._request(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "jiaoyan-research", "version": "1.0"},
            },
        )
        self.headers["MCP-Protocol-Version"] = result.get("protocolVersion", "2025-03-26")
        self._request("notifications/initialized", {}, notification=True)
        self.ready = True

    def tools(self):
        self.connect()
        return self._request("tools/list", {}).get("tools", [])

    def call(self, name, arguments):
        self.connect()
        result = self._request("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError"):
            raise MCPError("MCP 工具执行失败", category="server")
        data = result.get("structuredContent")
        if data is None:
            texts = [x.get("text", "") for x in result.get("content", []) if x.get("type") == "text"]
            if not texts:
                raise MCPError("MCP 数据为空", category="parse")
            try:
                data = json.loads("\n".join(texts))
            except ValueError:
                data = {"text": "\n".join(texts)}
        if isinstance(data, dict) and (data.get("code") not in (None, 0, 200, "0", "200") or data.get("data", True) in (None, [], {})):
            raise MCPError("MCP 返回错误码或空数据", category="server")
        return data


def discover(home=None, *, use_cache: bool = True):
    home_path = Path(home or Path.home())
    fuyao_key = str(os.environ.get("FUYAO_API_KEY") or "").strip()
    cache_key = (str(home_path), fuyao_key)
    now_mono = time.monotonic()
    if use_cache:
        with _DISCOVER_LOCK:
            cached = _DISCOVER_CACHE.get(cache_key)
            if cached and (now_mono - cached[0]) < _DISCOVER_TTL_SECONDS:
                return copy.deepcopy(cached[1])

    connections = {}
    # 1. Local config files (lowest priority)
    try:
        config = tomllib.loads((home_path / ".codex/config.toml").read_text(encoding="utf-8"))
        for key, value in config.get("mcp_servers", {}).items():
            if key.startswith("fuyao-") and value.get("url") and value.get("enabled", True):
                connections[key] = value
    except (OSError, ValueError):
        pass
    for path in (home_path / ".gemini/config/plugins").glob("*/mcp_config.json"):
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
            for key, value in config.get("mcpServers", {}).items():
                if key.startswith("fuyao-") and value.get("url") and not value.get("disabled", False):
                    connections.setdefault(key, value)
        except (OSError, ValueError):
            pass
    for path in (home_path / ".workbuddy/connectors").glob("*/mcp.json"):
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
            for key, value in config.get("mcpServers", {}).items():
                if "mx-ds" in key and value.get("url"):
                    if "miaoxiang" not in connections or not value.get("disabled", False):
                        connections["miaoxiang"] = value
        except (OSError, ValueError):
            pass

    # 2. Explicit environment variable ALWAYS overrides local config files
    if fuyao_key:
        for key, endpoint in (
            ("fuyao-a-share", "https://fuyao.aicubes.cn/mcp/a-share"),
            ("fuyao-a-share-index", "https://fuyao.aicubes.cn/mcp/a-share-index"),
            ("fuyao-fund", "https://fuyao.aicubes.cn/mcp/fund"),
            ("fuyao-meta", "https://fuyao.aicubes.cn/mcp/meta"),
        ):
            connections[key] = {"url": endpoint, "headers": {"X-api-key": fuyao_key}}

    with _DISCOVER_LOCK:
        _DISCOVER_CACHE[cache_key] = (now_mono, copy.deepcopy(connections))
    return connections


def connection_status(home=None, *, force: bool = False):
    home_key = str(Path(home or Path.home()))
    now_mono = time.monotonic()
    if not force:
        with _STATUS_LOCK:
            cached = _STATUS_CACHE.get(home_key)
            if cached and (now_mono - cached[0]) < _STATUS_TTL_SECONDS:
                return copy.deepcopy(cached[1])

    configs = discover(home=home, use_cache=not force)
    targets = [
        ("fuyao-a-share", "同花顺 A股 MCP"),
        ("fuyao-a-share-index", "同花顺指数 MCP"),
        ("fuyao-fund", "同花顺基金 MCP"),
        ("fuyao-meta", "同花顺元数据 MCP"),
        ("miaoxiang", "妙想 MCP"),
    ]

    def _probe_one(item: tuple[str, str]) -> dict:
        key, name = item
        config = configs.get(key)
        if not config:
            return {"key": key, "name": name, "status": "未配置"}
        if config.get("disabled"):
            return {"key": key, "name": name, "status": "配置已停用", "detail": "需在连接器设置启用"}
        try:
            count = len(ResearchMCP(config, timeout=10).tools())
            return {"key": key, "name": name, "status": "已连接", "detail": f"{count} 个工具"}
        except MCPError as exc:
            return {"key": key, "name": name, "status": "连接失败", "detail": str(exc), "error_category": exc.category}

    with ThreadPoolExecutor(max_workers=len(targets)) as pool:
        rows = list(pool.map(_probe_one, targets))

    with _STATUS_LOCK:
        _STATUS_CACHE[home_key] = (time.monotonic(), copy.deepcopy(rows))
    return rows
