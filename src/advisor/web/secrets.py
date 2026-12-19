from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path


class KeychainSecretStore:
    """Store LLM keys in macOS Keychain; never return them through the web API."""

    service = "a-share-research-advisor"

    def __init__(self):
        if not shutil.which("security"):
            raise RuntimeError("当前系统没有 macOS security 命令，无法安全保存 API Key")

    @staticmethod
    def _account(profile_id: str) -> str:
        return f"llm:{profile_id}"

    @staticmethod
    def _data_account(source: str) -> str:
        return f"datasource:{source}"

    def _set_account(self, account: str, value: str) -> None:
        if len(value.strip()) < 8:
            raise ValueError("API Key 长度异常")
        subprocess.run(["security", "add-generic-password", "-U", "-s", self.service, "-a", account, "-w", value.strip()], check=True, capture_output=True, text=True)

    def _get_account(self, account: str) -> str | None:
        result = subprocess.run(["security", "find-generic-password", "-s", self.service, "-a", account, "-w"], capture_output=True, text=True)
        return result.stdout.strip() if result.returncode == 0 else None

    def _has_account(self, account: str) -> bool:
        result = subprocess.run(["security", "find-generic-password", "-s", self.service, "-a", account], capture_output=True, text=True)
        return result.returncode == 0

    def _delete_account(self, account: str) -> bool:
        result = subprocess.run(["security", "delete-generic-password", "-s", self.service, "-a", account], capture_output=True, text=True)
        return result.returncode == 0

    def set(self, profile_id: str, value: str) -> None:
        self._set_account(self._account(profile_id), value)

    def get(self, profile_id: str) -> str | None:
        return self._get_account(self._account(profile_id))

    def delete(self, profile_id: str) -> bool:
        return self._delete_account(self._account(profile_id))

    def has(self, profile_id: str) -> bool:
        return self._has_account(self._account(profile_id))

    def set_data_source(self, source: str, value: str) -> None:
        self._set_account(self._data_account(source), value)

    def get_data_source(self, source: str) -> str | None:
        return self._get_account(self._data_account(source))

    def has_data_source(self, source: str) -> bool:
        return self._has_account(self._data_account(source))

    def delete_data_source(self, source: str) -> bool:
        return self._delete_account(self._data_account(source))


class MemorySecretStore:
    def __init__(self):
        self.values: dict[str, str] = {}

    def set(self, profile_id: str, value: str) -> None:
        self.values[profile_id] = value

    def get(self, profile_id: str) -> str | None:
        return self.values.get(profile_id)

    def delete(self, profile_id: str) -> bool:
        return self.values.pop(profile_id, None) is not None

    def has(self, profile_id: str) -> bool:
        return profile_id in self.values

    def set_data_source(self, source: str, value: str) -> None:
        self.set(f"datasource:{source}", value)

    def get_data_source(self, source: str) -> str | None:
        return self.get(f"datasource:{source}")

    def has_data_source(self, source: str) -> bool:
        return self.has(f"datasource:{source}")

    def delete_data_source(self, source: str) -> bool:
        return self.delete(f"datasource:{source}")


class LocalFileSecretStore:
    """Cross-platform fallback secret store for Linux/Windows (0600 local JSON + env vars)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _load(self) -> dict[str, str]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save(self, data: dict[str, str]) -> None:
        self.path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    @staticmethod
    def _env_key(account: str) -> str:
        safe = "".join(ch if ch.isalnum() else "_" for ch in account.upper())
        return f"ADVISOR_SECRET_{safe}"

    def _get_account(self, account: str) -> str | None:
        env_val = os.environ.get(self._env_key(account))
        if env_val:
            return env_val.strip()
        if account == "datasource:eastmoney" and os.environ.get("EM_API_KEY"):
            return os.environ["EM_API_KEY"].strip()
        return self._load().get(account)

    def _set_account(self, account: str, value: str) -> None:
        clean = value.strip()
        if len(clean) < 8:
            raise ValueError("API Key 长度异常")
        data = self._load()
        data[account] = clean
        self._save(data)

    def _delete_account(self, account: str) -> bool:
        data = self._load()
        existed = account in data
        data.pop(account, None)
        self._save(data)
        return existed

    def set(self, profile_id: str, value: str) -> None:
        self._set_account(f"llm:{profile_id}", value)

    def get(self, profile_id: str) -> str | None:
        return self._get_account(f"llm:{profile_id}")

    def delete(self, profile_id: str) -> bool:
        return self._delete_account(f"llm:{profile_id}")

    def has(self, profile_id: str) -> bool:
        return bool(self.get(profile_id))

    def set_data_source(self, source: str, value: str) -> None:
        self._set_account(f"datasource:{source}", value)

    def get_data_source(self, source: str) -> str | None:
        return self._get_account(f"datasource:{source}")

    def has_data_source(self, source: str) -> bool:
        return bool(self.get_data_source(source))

    def delete_data_source(self, source: str) -> bool:
        return self._delete_account(f"datasource:{source}")


def default_secret_store(project_root: Path):
    if shutil.which("security"):
        return KeychainSecretStore()
    return LocalFileSecretStore(Path(project_root) / "data_cache" / ".local_secrets.json")
