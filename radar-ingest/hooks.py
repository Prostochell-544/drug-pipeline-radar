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
    try:
        return json.loads(json.dumps(dict(payload), ensure_ascii=False, default=str))
    except (TypeError, ValueError) as exc:
        raise HookError(f"Payload is not JSON serialisable: {exc}") from exc


class WebhookHook:
    """POST JSON to Telegram-compatible gateways, Teams, Mattermost, Bitrix24, n8n, etc."""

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
                timeout=self.timeout, verify=self.verify,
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
                temporary = target.with_name(target.name + ".tmp")
                shutil.copy2(source, temporary)
                os.replace(temporary, target)
                copied.append(target.name)
            return HookResult("filedrop", True, ", ".join(copied) or "No files supplied")
        except OSError as exc:
            return HookResult("filedrop", False, str(exc))

    def send(self, payload: Mapping[str, Any]) -> HookResult:
        # filedrop expects send_files(); a bare payload is treated as a .json release
        if self.directory is None:
            return HookResult("filedrop", False, "RADAR_FILEDROP_DIR is not configured")
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            name = str(payload.get("filename") or "release.json")
            target = self.directory / name
            temporary = target.with_name(target.name + ".tmp")
            temporary.write_text(
                json.dumps(_json_safe(payload), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(temporary, target)
            return HookResult("filedrop", True, name)
        except OSError as exc:
            return HookResult("filedrop", False, str(exc))


class EmailHook:
    """SMTP notifier. Configure via env vars:

    RADAR_SMTP_HOST, RADAR_SMTP_PORT (default 587), RADAR_SMTP_USER,
    RADAR_SMTP_PASSWORD, RADAR_MAIL_FROM, RADAR_MAIL_TO (comma-separated),
    RADAR_SMTP_SSL=1 for implicit SSL (port 465), default STARTTLS.
    """

    def __init__(
        self,
        host: str | None = None,
        port: int | None = None,
        username: str | None = None,
        password: str | None = None,
        sender: str | None = None,
        recipients: list[str] | None = None,
        *,
        use_ssl: bool | None = None,
        timeout: float = 30.0,
    ):
        self.host = host or os.getenv("RADAR_SMTP_HOST")
        self.port = port or int(os.getenv("RADAR_SMTP_PORT", "587"))
        self.username = username or os.getenv("RADAR_SMTP_USER")
        self.password = password or os.getenv("RADAR_SMTP_PASSWORD")
        self.sender = sender or os.getenv("RADAR_MAIL_FROM")
        raw_to = ",".join(recipients) if recipients else os.getenv("RADAR_MAIL_TO", "")
        self.recipients = [addr.strip() for addr in raw_to.split(",") if addr.strip()]
        if use_ssl is None:
            use_ssl = os.getenv("RADAR_SMTP_SSL", "0").strip().lower() in {"1", "true", "yes"}
        self.use_ssl = use_ssl
        self.timeout = timeout

    def send(self, payload: Mapping[str, Any]) -> HookResult:
        if not self.host or not self.sender or not self.recipients:
            return HookResult(
                "email", False,
                "RADAR_SMTP_HOST, RADAR_MAIL_FROM, RADAR_MAIL_TO must be set",
            )
        msg = EmailMessage()
        msg["From"] = self.sender
        msg["To"] = ", ".join(self.recipients)
        msg["Subject"] = str(payload.get("subject") or "Radar release")
        body = payload.get("body")
        if body is None:
            body = json.dumps(_json_safe(payload), ensure_ascii=False, indent=2)
        msg.set_content(str(body))
        attachment_path = payload.get("attachment")
        if attachment_path:
            p = Path(attachment_path)
            if p.is_file():
                msg.add_attachment(
                    p.read_bytes(), maintype="application",
                    subtype="octet-stream", filename=p.name,
                )
        try:
            if self.use_ssl:
                context = ssl.create_default_context()
                with smtplib.SMTP_SSL(self.host, self.port, timeout=self.timeout, context=context) as smtp:
                    if self.username:
                        smtp.login(self.username, self.password or "")
                    smtp.send_message(msg)
            else:
                with smtplib.SMTP(self.host, self.port, timeout=self.timeout) as smtp:
                    smtp.ehlo()
                    try:
                        smtp.starttls(context=ssl.create_default_context())
                        smtp.ehlo()
                    except smtplib.SMTPException:
                        pass
                    if self.username:
                        smtp.login(self.username, self.password or "")
                    smtp.send_message(msg)
            return HookResult("email", True, f"sent to {len(self.recipients)} recipient(s)")
        except (smtplib.SMTPException, OSError) as exc:
            return HookResult("email", False, str(exc))


def build_payload(report: Mapping[str, Any], files: list[Any] | None = None, *, snapshot_id: str = "",
                  run_status: str = "COMPLETE", sources: list[dict[str, Any]] | None = None,
                  llm_mode: str = "off") -> dict[str, Any]:
    """Сводка запуска для вебхука (схема ``contracts/schema/hook_payload.schema.json``)."""
    import hashlib

    def top_reason(c: Mapping[str, Any]) -> str | None:
        ev = c.get("events") or []
        return ev[0]["reason"] if ev else None

    artifacts = []
    for f in files or []:
        p = Path(f)
        kind = p.suffix.lstrip(".").lower()
        if kind in {"xlsx", "md", "pdf", "json"} and p.is_file():
            artifacts.append({"kind": kind, "path": str(p), "sha256": hashlib.sha256(p.read_bytes()).hexdigest()})
    cands = report.get("candidates", [])
    return {
        "contract_version": 1,
        "event": "weekly_run_completed",
        "snapshot_id": snapshot_id,
        "generated_at": report.get("generated_at"),
        "window": {"from": str(report["window"]["from"])[:10], "to": str(report["window"]["to"])[:10]},
        "run_status": run_status,
        "llm_mode": llm_mode,
        "sources": sources or [],
        "new_candidates": [
            {"canonical_molecule_id": c["canonical_molecule_id"], "inn": c["inn"], "score": c["score"],
             "decision": c["decision"], "top_reason": top_reason(c)}
            for c in cands if c.get("score_prev") is None
        ],
        "priority_changes": [
            {"canonical_molecule_id": c["canonical_molecule_id"], "inn": c["inn"], "score_prev": c["score_prev"],
             "score": c["score"], "reasons": [e["reason"] for e in c.get("events", [])][:5],
             "source_urls": [e["source_url"] for e in c.get("events", [])][:5]}
            for c in cands if c.get("score_prev") is not None
        ],
        "artifacts": artifacts,
        "warnings": list(report.get("warnings", [])),
    }


def run_hooks(report: Mapping[str, Any], files: list[Any] | None = None, **kw: Any) -> list[HookResult]:
    """Вызывает настроенные хуки; ненастроенные пропускаются, ошибки не роняют запуск."""
    payload = build_payload(report, files, **kw)
    results: list[HookResult] = []
    if os.getenv("RADAR_WEBHOOK_URL"):
        results.append(WebhookHook().send(payload))
    if os.getenv("RADAR_FILEDROP_DIR") and files:
        results.append(FileDropHook().send_files(*files))
    if os.getenv("RADAR_SMTP_HOST"):
        lines = [f"{c['inn']}: {c['score']:.1f} ({c['decision']})" for c in payload["new_candidates"]]
        results.append(EmailHook().send({**payload, "subject": f"Радар: выпуск {payload['window']['from']} … {payload['window']['to']}",
                                         "body": chr(10).join(lines) or "кандидатов нет"}))
    if not results:
        results.append(HookResult("none", True, "хуки не настроены (RADAR_WEBHOOK_URL / RADAR_FILEDROP_DIR / RADAR_SMTP_HOST)"))
    return results
