import os

import requests


class TonghuashunConnector:
    """Configurable boundary; endpoint paths must come from official API/Skill docs."""

    def __init__(self):
        self.base_url = os.getenv("THS_API_BASE_URL", "").rstrip("/")
        self.api_key = os.getenv("THS_API_KEY", "")
        self.key_header = os.getenv("THS_API_KEY_HEADER", "X-API-Key")

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key)

    def get(self, path: str, params: dict | None = None) -> dict:
        if not self.configured:
            raise RuntimeError("同花顺官方 API 地址或 key 未配置")
        response = requests.get(f"{self.base_url}/{path.lstrip('/')}", params=params, headers={self.key_header: self.api_key}, timeout=15)
        response.raise_for_status()
        return response.json()
