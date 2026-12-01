from __future__ import annotations

import os
from pathlib import Path

from .errors import SecretMissing


class EnvSecretProvider:
    """Reads secrets from environment variables (laptop).

    Secret name "pat-hmm-usa" is read from variable PAT_HMM_USA. An optional .env
    file (KEY=VALUE lines) is loaded without overriding real environment variables.
    """

    def __init__(self, env_file: str | Path | None = ".env"):
        self._file_values: dict[str, str] = {}
        if env_file and Path(env_file).exists():
            for line in Path(env_file).read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                self._file_values[key.strip()] = value.strip().strip('"').strip("'")

    @staticmethod
    def var_name(secret_name: str) -> str:
        return secret_name.upper().replace("-", "_").replace(".", "_")

    def get(self, name: str) -> str:
        var = self.var_name(name)
        value = os.environ.get(var) or self._file_values.get(var)
        if not value:
            raise SecretMissing(f"Secret '{name}' not found (set environment variable {var})")
        return value

    def setting(self, name: str) -> str:
        """Optional non-secret setting (for example ADOSYNC_SYSTEM_CERTS). Empty string when not set."""
        return os.environ.get(name) or self._file_values.get(name) or ""
