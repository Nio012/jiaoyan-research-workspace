"""Local MCP configuration bridge. Credentials never enter data snapshots."""
from __future__ import annotations
import json
import os
import shlex
import subprocess
import time
import tomllib
from pathlib import Path
import requests


class MCPError(RuntimeError):
    pass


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
                with requests.post(self.config["url"], json=body, headers=self.headers,
                                   timeout=self.timeout, stream=True, allow_redirects=False) as response:
                    if response.status_code >= 300:
                        raise MCPError(f"MCP HTTP {response.status_code}")
                    if response.headers.get("Mcp-Session-Id"):
                        self.headers["Mcp-Session-Id"] = response.headers["Mcp-Session-Id"]
                    if notification:
                        return {}
                    if "text/event-stream" in response.headers.get("Content-Type", ""):
                        size = 0
                        for line in response.iter_lines():
                            size += len(line)
                            if size > 8_000_000:
                                raise MCPError("MCP 响应过大")
                            if line.startswith(b"data:"):
                                result = json.loads(line[5:])
                                if result.get("id") == self.sequence:
                                    break
                        else:
                            raise MCPError("MCP 未返回结果")
                    else:
                        raw = bytearray()
                        for chunk in response.iter_content(8192):
                            raw.extend(chunk)
                            if len(raw) > 8_000_000:
                                raise MCPError("MCP 响应过大")
                        result = json.loads(raw)
                    if result.get("error"):
                        raise MCPError("MCP 服务返回错误")
                    return result.get("result", {})
            except MCPError:
                raise
            except Exception as exc:
                last_exc = exc
                if attempt == 0:
                    time.sleep(0.35)
                    continue
        raise MCPError("MCP 网络或响应解析失败") from last_exc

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
                raise MCPError("MCP 凭据读取失败") from None
        result = self._request("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "jiaoyan-research", "version": "1.0"}})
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
            raise MCPError("MCP 工具执行失败")
        data = result.get("structuredContent")
        if data is None:
            texts = [x.get("text", "") for x in result.get("content", []) if x.get("type") == "text"]
            if not texts:
                raise MCPError("MCP 数据为空")
            try:
                data = json.loads("\n".join(texts))
            except ValueError:
                data = {"text": "\n".join(texts)}
        if isinstance(data, dict) and (data.get("code") not in (None, 0, 200, "0", "200") or data.get("data", True) in (None, [], {})):
            raise MCPError("MCP 返回错误码或空数据")
        return data


def discover(home=None):
    home = Path(home or Path.home())
    connections = {}
    fuyao_key = str(os.environ.get("FUYAO_API_KEY") or "").strip()
    if fuyao_key:
        for key, endpoint in (
            ("fuyao-a-share", "https://fuyao.aicubes.cn/mcp/a-share"),
            ("fuyao-a-share-index", "https://fuyao.aicubes.cn/mcp/a-share-index"),
            ("fuyao-fund", "https://fuyao.aicubes.cn/mcp/fund"),
            ("fuyao-meta", "https://fuyao.aicubes.cn/mcp/meta"),
        ):
            connections[key] = {"url": endpoint, "headers": {"X-api-key": fuyao_key}}
    try:
        config = tomllib.loads((home / ".codex/config.toml").read_text())
        for key, value in config.get("mcp_servers", {}).items():
            if key.startswith("fuyao-") and value.get("url") and value.get("enabled", True):
                connections[key] = value
    except (OSError, ValueError):
        pass
    for path in (home / ".gemini/config/plugins").glob("*/mcp_config.json"):
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
            for key, value in config.get("mcpServers", {}).items():
                if key.startswith("fuyao-") and value.get("url") and not value.get("disabled", False):
                    connections.setdefault(key, value)
        except (OSError, ValueError):
            pass
    for path in (home / ".workbuddy/connectors").glob("*/mcp.json"):
        try:
            config = json.loads(path.read_text())
            for key, value in config.get("mcpServers", {}).items():
                if "mx-ds" in key and value.get("url"):
                    # Honor disabled credentials/configurations; expose their state in diagnostics.
                    if "miaoxiang" not in connections or not value.get("disabled", False):
                        connections["miaoxiang"] = value
        except (OSError, ValueError):
            pass
    return connections


def connection_status(home=None):
    configs = discover(home=home)
    rows = []
    targets = [
        ("fuyao-a-share", "同花顺 A股 MCP"),
        ("fuyao-a-share-index", "同花顺指数 MCP"),
        ("fuyao-fund", "同花顺基金 MCP"),
        ("fuyao-meta", "同花顺元数据 MCP"),
        ("miaoxiang", "妙想 MCP"),
    ]
    for key, name in targets:
        config = configs.get(key)
        if not config:
            rows.append({"key": key, "name": name, "status": "未配置"})
        elif config.get("disabled"):
            rows.append({"key": key, "name": name, "status": "配置已停用", "detail": "需在连接器设置启用"})
        else:
            try:
                count = len(ResearchMCP(config).tools())
                rows.append({"key": key, "name": name, "status": "已连接", "detail": f"{count} 个工具"})
            except MCPError as exc:
                rows.append({"key": key, "name": name, "status": "连接失败", "detail": str(exc)})
    return rows
