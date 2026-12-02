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
    """Ошибка отправки корпоративного уведомления."""


@dataclass
class HookResult:
    hook: str
    ok: bool
    detail: str = ""


class Hook(Protocol):
    def send(self, payload: Mapping[str, Any]) -> HookResult: ...


def _json_safe(payload: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return json.loads(
            json.dumps(dict(payload), ensure_ascii=False, default=str)
        )
    except (TypeError, ValueError) as exc:
        raise HookError(f"Payload is not JSON serialisable: {exc}") from exc


class WebhookHook:
    """Универсальная JSON-отправка в n8n и совместимые webhook-шлюзы."""

    def __init__(
        self,
        url: str | None = None,
        token: str | None = None,
        *,
        timeout: float = 20.0,
        verify: bool = True,
    ):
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
                self.url,
                json=_json_safe(payload),
                headers=headers,
                timeout=self.timeout,
                verify=self.verify,
            )
            response.raise_for_status()
            return HookResult("webhook", True, f"HTTP {response.status_code}")
        except httpx.HTTPError as exc:
            return HookResult("webhook", False, str(exc))


class SMTPHook:
    """Отправка уведомлений по SMTP с STARTTLS или implicit TLS."""

    def __init__(
        self,
        *,
        host: str | None = None,
        port: int | None = None,
        username: str | None = None,
        password: str | None = None,
        sender: str | None = None,
        recipients: list[str] | None = None,
        use_ssl: bool = False,
        starttls: bool = True,
        timeout: float = 20.0,
    ):
        self.host = host or os.getenv("RADAR_SMTP_HOST")
        self.port = port or int(os.getenv("RADAR_SMTP_PORT", "587"))
        self.username = username or os.getenv("RADAR_SMTP_USERNAME")
        self.password = password or os.getenv("RADAR_SMTP_PASSWORD")
        self.sender = sender or os.getenv("RADAR_SMTP_FROM")
        raw_recipients = os.getenv("RADAR_SMTP_TO", "")
        self.recipients = recipients or [
            x.strip() for x in raw_recipients.split(",") if x.strip()
        ]
        self.use_ssl = use_ssl
        self.starttls = starttls
        self.timeout = timeout

    def send(self, payload: Mapping[str, Any]) -> HookResult:
        if not all([self.host, self.sender, self.recipients]):
            return HookResult(
                "smtp", False,
                "RADAR_SMTP_HOST, RADAR_SMTP_FROM and RADAR_SMTP_TO are required",
            )
        data = _json_safe(payload)
        message = EmailMessage()
        message["Subject"] = str(data.get("subject") or "RADAR: обновление клинического радара")
        message["From"] = self.sender
        message["To"] = ", ".join(self.recipients)
        message.set_content(
            str(data.get("message") or json.dumps(data, ensure_ascii=False, indent=2))
        )
        try:
            if self.use_ssl:
                with smtplib.SMTP_SSL(
                    self.host, self.port, timeout=self.timeout,
                    context=ssl.create_default_context(),
                ) as server:
                    if self.username:
                        server.login(self.username, self.password or "")
                    server.send_message(message)
            else:
                with smtplib.SMTP(self.host, self.port, timeout=self.timeout) as server:
                    server.ehlo()
                    if self.starttls:
                        server.starttls(context=ssl.create_default_context())
                        server.ehlo()
                    if self.username:
                        server.login(self.username, self.password or "")
                    server.send_message(message)
            return HookResult("smtp", True, f"sent to {len(self.recipients)} recipient(s)")
        except (OSError, smtplib.SMTPException) as exc:
            return HookResult("smtp", False, str(exc))


class FileDropHook:
    """Атомарная выгрузка JSON-уведомления и файлов релиза в сетевую папку."""

    def __init__(self, directory: str | Path | None = None):
        configured = directory or os.getenv("RADAR_FILEDROP_DIR")
        self.directory = Path(configured).expanduser() if configured else None

    def send_files(self, *files: str | Path) -> HookResult:
        if self.directory is None:
            return HookResult("filedrop", False, "RADAR_FILEDROP_DIR is not configured")
        copied: list[str] = []
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            for source in files:
                source = Path(source)
                if not source.is_file():
                    raise FileNotFoundError(source)
                target = self.directory / source.name
                temporary = target.with_name(target.name + ".tmp")
                shutil.copy2(source, temporary)
                os.replace(temporary, target)
                copied.append(target.name)
            return HookResult("filedrop", True, ", ".join(copied) or "No files supplied")
        except OSError as exc:
            return HookResult("filedrop", False, str(exc))

    def send(self, payload: Mapping[str, Any]) -> HookResult:
        if self.directory is None:
            return HookResult("filedrop", False, "RADAR_FILEDROP_DIR is not configured")
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            data = json.dumps(_json_safe(payload), ensure_ascii=False, indent=2)
            target = self.directory / "radar_notification.json"
            temporary = target.with_name(target.name + ".tmp")
            temporary.write_text(data, encoding="utf-8")
            os.replace(temporary, target)
            return HookResult("filedrop", True, target.name)
        except OSError as exc:
            return HookResult("filedrop", False, str(exc))


def dispatch_notifications(
    payload: Mapping[str, Any],
    hooks: list[Hook],
    *,
    raise_on_total_failure: bool = False,
) -> list[HookResult]:
    """Запускает все каналы независимо: сбой одного не отменяет остальные."""
    results: list[HookResult] = []
    for hook in hooks:
        try:
            results.append(hook.send(payload))
        except Exception as exc:  # изоляция корпоративных каналов друг от друга
            results.append(
                HookResult(type(hook).__name__, False, f"{type(exc).__name__}: {exc}")
            )
    if raise_on_total_failure and results and not any(r.ok for r in results):
        details = "; ".join(f"{r.hook}: {r.detail}" for r in results)
        raise HookError(f"All notification channels failed: {details}")
    return results
