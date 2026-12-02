from __future__ import annotations

import json
import os
import shutil
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Mapping, Protocol

import httpx


class HookError(RuntimeError):
    """A notification hook failed."""


@dataclass
class HookResult:
    hook: str
    ok: bool
    detail: str = ""


class Hook(Protocol):
    def send(self, payload: Mapping[str, Any]) -> HookResult: ...


def _json_safe(payload: Mapping[str, Any]) -> dict[str, Any]:
    # Round-trip guarantees that the outbound webhook is JSON serialisable.
    try:
        return json.loads(json.dumps(dict(payload), ensure_ascii=False, default=str))
    except (TypeError, ValueError) as exc:
        raise HookError(f"Payload is not JSON serialisable: {exc}") from exc


class WebhookHook:
    """POST JSON to Telegram-compatible gateways, Teams, Mattermost, Bitrix24, n8n, etc.

    Provider-specific message cards differ. This sends a generic JSON envelope;
    configure an n8n/automation endpoint or adapt the body for a strict provider.
    """
    def __init__(self, url: str | None = None, token: str | None = None,
                 *, timeout: float = 20.0, verify: bool = True):
        self.url = url or os.getenv("RADAR_WEBHOOK_URL")
        self.token = token or os.getenv("RADAR_WEBHOOK_TOKEN")
        self.timeout = timeout
        self.verify = verify

    def send(self, payload: Mapping[str, Any]) -> HookResult:
        if not self.url:
            return HookResult("webhook", False, "RADAR_WEBHOOK_URL is not configured")
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            response = httpx.post(
                self.url, json=_json_safe(payload), headers=headers,
                timeout=self.timeout, verify=self.verify
            )
            response.raise_for_status()
            return HookResult("webhook", True, f"HTTP {response.status_code}")
        except httpx.HTTPError as exc:
            return HookResult("webhook", False, str(exc))


class FileDropHook:
    """Copy generated XLSX/Markdown releases into RADAR_FILEDROP_DIR."""
    def __init__(self, directory: str | Path | None = None):
        configured = directory or os.getenv("RADAR_FILEDROP_DIR")
        self.directory = Path(configured).expanduser() if configured else None

    def send_files(self, *files: str | Path) -> HookResult:
        if self.directory is None:
            return HookResult("filedrop", False, "RADAR_FILEDROP_DIR is not configured")
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            copied = []
            for source in files:
                source = Path(source)
                if not source.is_file():
                    raise FileNotFoundError(source)
                target = self.directory / source.name
                # Copy to a temporary file then atomically replace destination.
                temporary = target.with_name(target.name + ".tmp")
                shutil.copy2(source, temporary)
                os.replace(temporary, target)
                copied.append(target.name)
            return HookResult("filedrop", True, ", ".join(copied) or "No files supplied")
        except OSError as exc:
            return HookResult("filedrop", False, str(exc))

    def send(self, payload: Mapping[str, Any]) -> HookResult:
