from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from advisor.web.db import ResearchDatabase
from advisor.web.secrets import MemorySecretStore
from advisor.web.server import AdvisorRequestHandler, AdvisorWebApp


class _HtmlInspector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.ids: set[str] = set()
        self.data_views: set[str] = set()
        self.meta: dict[str, str] = {}
        self.title: str = ""
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k: (v or "") for k, v in attrs}
        if "id" in attr_map and attr_map["id"]:
            self.ids.add(attr_map["id"])
        if "data-view" in attr_map and attr_map["data-view"]:
            self.data_views.add(attr_map["data-view"])
        if tag == "meta" and attr_map.get("name"):
            self.meta[attr_map["name"]] = attr_map.get("content", "")
        if tag == "title":
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data


def inspect_html(html: str) -> _HtmlInspector:
    parser = _HtmlInspector()
    parser.feed(html)
    return parser


def assert_valid_javascript(js_source: str) -> None:
    node = shutil.which("node")
    if not node:
        assert len(js_source.strip()) > 100
        return
    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=True) as tmp:
        tmp.write(js_source)
        tmp.flush()
        proc = subprocess.run([node, "--check", tmp.name], capture_output=True, text=True, timeout=10)
        assert proc.returncode == 0, f"JavaScript 语法校验失败: {proc.stderr}"


class LiveAdvisorServer:
    """在测试中启动真实本地 ThreadingHTTPServer 的上下文管理器。"""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.db = ResearchDatabase(tmp_path / "smoke.sqlite3")
        self.secrets = MemorySecretStore()
        self.app = AdvisorWebApp(tmp_path, db=self.db, secrets=self.secrets)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), AdvisorRequestHandler)
        self.server.app = self.app  # type: ignore[attr-defined]
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "LiveAdvisorServer":
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.server.shutdown()
        self.server.server_close()

    def request_raw(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        csrf: bool = False,
    ) -> tuple[int, dict[str, str], bytes]:
        headers = {"Host": f"127.0.0.1:{self.port}"}
        data: bytes | None = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if csrf:
            headers["X-CSRF-Token"] = self.app.csrf_token
        safe_path = urllib.parse.quote(path, safe="/?=&:%+-._~")
        req = urllib.request.Request(f"{self.base_url}{safe_path}", data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=5) as resp:
                return resp.status, dict(resp.headers.items()), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers.items()), exc.read()

    def get_text(self, path: str) -> tuple[int, dict[str, str], str]:
        status, headers, raw = self.request_raw("GET", path)
        return status, headers, raw.decode("utf-8")

    def get_json(self, path: str) -> tuple[int, Any]:
        status, _, raw = self.request_raw("GET", path)
        return status, json.loads(raw.decode("utf-8"))

    def post_json(self, path: str, payload: dict[str, Any], *, csrf: bool = True) -> tuple[int, Any]:
        status, _, raw = self.request_raw("POST", path, payload=payload, csrf=csrf)
        return status, json.loads(raw.decode("utf-8"))

    def put_json(self, path: str, payload: dict[str, Any], *, csrf: bool = True) -> tuple[int, Any]:
        status, _, raw = self.request_raw("PUT", path, payload=payload, csrf=csrf)
        return status, json.loads(raw.decode("utf-8"))

    def delete_json(self, path: str, *, csrf: bool = True) -> tuple[int, Any]:
        status, _, raw = self.request_raw("DELETE", path, csrf=csrf)
        return status, json.loads(raw.decode("utf-8"))
