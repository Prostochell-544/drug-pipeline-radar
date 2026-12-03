"""Общая часть адаптеров: HTTP с корпоративной сетью, сырые срезы, запись в SQLite.

* HTTP только через ``httpx`` с ``trust_env=True`` (``HTTP_PROXY``/``HTTPS_PROXY``/
  ``NO_PROXY``) и корневым сертификатом из ``SSL_CERT_FILE``/``REQUESTS_CA_BUNDLE``.
* Повторы с паузой на 429/5xx (учитывается ``Retry-After``), нейтральный User-Agent.
* Каждый ответ сохраняется побайтно в ``data/snapshots/<дата>/<источник>/`` и
  перечисляется в ``manifest.json`` (URL без ключей API, HTTP-статус, SHA-256).
* Несколько адаптеров могут писать в один срез: если ``snapshot_id`` уже есть в БД,
  новый срез не создаётся и не закрывается адаптером (это делает ``cli.py``).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import ssl
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlencode

import httpx
import radar_db

USER_AGENT = "pharma-radar/0.1"
SECRET_PARAMS = {"api_key", "apikey", "key", "token", "email"}
RETRY_STATUSES = {429, 500, 502, 503, 504}


class AdapterError(RuntimeError):
    """Базовая ошибка адаптера."""


class SourceUnavailableError(AdapterError):
    """Источник недоступен или вернул ошибку HTTP."""


class OfflineDataNotFoundError(AdapterError):
    """Запрошенной записи нет в локальных срезах."""


def utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def safe_filename(value: str) -> str:
    value = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip()).strip("._")
    return value or "record"


def redact_url(url: str, params: Mapping[str, Any] | None = None) -> str:
    """URL запроса без секретов (ключи API, e-mail) — для манифеста и source_fetches."""
    clean = {k: v for k, v in (params or {}).items() if k.lower() not in SECRET_PARAMS}
    return f"{url}?{urlencode(clean, doseq=True)}" if clean else url


class BaseAdapter:
    """HTTP, сырые срезы, журнал загрузок и офлайн-режим для всех адаптеров."""

    source_name = "unknown"

    def __init__(
        self, *, source_name: str | None = None,
        data_dir: str | Path = radar_db.DATA_DIR / "snapshots",
        db_path: str | Path | None = None, offline: bool = False,
        snapshot_id: str | None = None, snapshot_kind: str = "MANUAL",
        therapeutic_areas: tuple[str, ...] | list[str] = (),
        timeout: float = 30.0, max_retries: int = 3, min_interval: float = 0.35,
    ) -> None:
        self.source_name = source_name or self.source_name
        if self.source_name == "unknown":
            raise ValueError("Subclass must define source_name")
        if timeout <= 0:
            raise ValueError("timeout must be positive")

        self.data_dir = Path(data_dir)
        self.offline = offline
        self.timeout = timeout
        self.max_retries = max_retries
        self.min_interval = min_interval
        self._last_request = 0.0
        self.snapshot_id = snapshot_id or (
            f"{self.source_name}-{datetime.now(timezone.utc):%Y%m%d}-{uuid.uuid4().hex[:8]}"
        )
        # Папка среза = id среза (weekly-<дата окна>): два среза одного дня не перезаписывают друг друга.
        self.snapshot_dir = self.data_dir / self.snapshot_id / self.source_name
        self._manifest: list[dict[str, Any]] = []
        self._client: httpx.Client | None = None
        self._conn: sqlite3.Connection | None = None
        self._owns_snapshot = False

        if offline:
            return
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        self._conn = radar_db.connect(db_path or radar_db.DEFAULT_DB)
        try:
            radar_db.apply_migrations(self._conn)
            exists = self._conn.execute(
                "SELECT 1 FROM snapshots WHERE id = ?", (self.snapshot_id,)
            ).fetchone()
            if not exists:
                with self._conn:
                    radar_db.create_snapshot(
                        self._conn, self.snapshot_id, kind=snapshot_kind,
                        therapeutic_areas=therapeutic_areas,
                        snapshot_dir=str(self.snapshot_dir.parent),
                        note=f"Source adapter: {self.source_name}",
                    )
                self._owns_snapshot = True
        except Exception:
            self._conn.close()
            self._conn = None
            raise

    # -- HTTP -------------------------------------------------------------

    def _create_http_client(self) -> httpx.Client:
        ca = os.getenv("SSL_CERT_FILE") or os.getenv("REQUESTS_CA_BUNDLE")
        verify: ssl.SSLContext | bool = ssl.create_default_context(cafile=ca) if ca else True
        return httpx.Client(
            trust_env=True, verify=verify, timeout=self.timeout,
            follow_redirects=True, headers={"User-Agent": USER_AGENT},
        )

    @property
    def client(self) -> httpx.Client:
        if self.offline:
            raise AdapterError("HTTP is disabled in offline mode")
        if self._client is None:
            self._client = self._create_http_client()
        return self._client

    def _request(self, method: str, url: str, *,
                 params: Mapping[str, Any] | None = None) -> httpx.Response:
        if self.offline:
            raise AdapterError("HTTP is disabled in offline mode")
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            wait = self.min_interval - (time.monotonic() - self._last_request)
            if wait > 0:
                time.sleep(wait)
            self._last_request = time.monotonic()
            try:
                response = self.client.request(method, url, params=params)
            except httpx.HTTPError as exc:
                last_exc = exc
                time.sleep(min(2 ** attempt, 8))
                continue
            if response.status_code in RETRY_STATUSES and attempt < self.max_retries:
                retry_after = response.headers.get("Retry-After", "")
                delay = float(retry_after) if retry_after.isdigit() else min(2 ** attempt, 8)
                time.sleep(delay)
                continue
            if response.status_code == 404:
                return response  # «нет данных» — решает адаптер (openFDA отвечает 404 на пустой поиск)
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise SourceUnavailableError(
                    f"{self.source_name}: HTTP {exc.response.status_code} for {redact_url(url, params)}"
                ) from exc
            return response
        raise SourceUnavailableError(f"{self.source_name}: {last_exc}")

    # -- снимки -----------------------------------------------------------

    def _write_snapshot(self, filename: str, content: bytes, *, url: str | None = None,
                        http_status: int | None = None) -> Path:
        path = self.snapshot_dir / safe_filename(filename)
        temp = path.with_suffix(path.suffix + ".tmp")
        temp.write_bytes(content)
        temp.replace(path)
        self._manifest.append({
            "file": path.name, "url": url, "http_status": http_status,
            "sha256": hashlib.sha256(content).hexdigest(), "bytes": len(content),
            "saved_at": utc_iso(),
        })
        return path

    def _write_manifest(self) -> None:
        if self.offline or not self._manifest:
            return
        path = self.snapshot_dir / "manifest.json"
        existing: list[dict[str, Any]] = []
        if path.exists():
            try:
                existing = json.loads(path.read_text(encoding="utf-8")).get("files", [])
            except (OSError, json.JSONDecodeError, AttributeError):
                existing = []
        doc = {
            "source": self.source_name, "snapshot_id": self.snapshot_id,
            "user_agent": USER_AGENT, "files": existing + self._manifest,
        }
        path.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
        self._manifest = []

    def _save_json_record(
        self, *, external_id: str, payload: dict[str, Any], source_url: str,
        raw_response: bytes | None = None, event_date: str | None = None,
        publication_date: str | None = None,
    ) -> dict[str, Any]:
        if self.offline:
            raise AdapterError("Cannot save records in offline mode")
        # Файл пишется только для отдельного ответа API (raw_response). Записи из страницы
        # поиска уже лежат побайтно в файле страницы — дублировать их не нужно.
        raw_bytes = raw_response if raw_response is not None else json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        path = self._write_snapshot(f"{safe_filename(external_id)}.json", raw_bytes, url=source_url) if raw_response is not None else None
        assert self._conn is not None
        with self._conn:
            existing = self._conn.execute(
                "SELECT id FROM raw_records WHERE snapshot_id = ? AND source = ? AND external_id = ?",
                (self.snapshot_id, self.source_name, external_id),
            ).fetchone()
            raw_id = existing[0] if existing else radar_db.insert_raw_record(
                self._conn, snapshot_id=self.snapshot_id, source=self.source_name,
                external_id=external_id, payload=payload, source_url=source_url,
                event_date=event_date, publication_date=publication_date,
            )
        return {
            "raw_record_id": raw_id, "external_id": external_id,
            "source_url": source_url, "snapshot_path": str(path) if path else None,
            "raw_response_sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "is_new": existing is None,
        }

    def _stage_normalized(self, *, raw_record_id: int, record: dict[str, Any]) -> int | None:
        """Кладёт нормализованную запись в буфер для ``radar-core process``."""
        if self.offline or self._conn is None:
            return None
        try:
            with self._conn:
                return radar_db.stage_record(self._conn, raw_record_id, record)
        except sqlite3.IntegrityError:
            return None  # уже в буфере (повторный запуск того же среза)
        except radar_db.ContractError as exc:
            print(f"[{self.source_name}] запись {record.get('external_id')} не прошла контракт: {exc}")
            return None

    def _record_fetch(
        self, *, status: str, started_at: str, query: str | None = None,
        http_status: int | None = None, n_records: int | None = None,
        snapshot_path: str | None = None, error: str | None = None,
    ) -> int | None:
        if self.offline or self._conn is None:
            return None
        with self._conn:
            return radar_db.record_fetch(
                self._conn, snapshot_id=self.snapshot_id, source=self.source_name,
                status=status, started_at=started_at, finished_at=utc_iso(),
                query=query, http_status=http_status, n_records=n_records,
                snapshot_path=snapshot_path, error=error,
            )

    def record_not_available(self, status: str, reason: str, query: str | None = None) -> None:
        """Явная отметка, что источник не опрашивался (NOT_IMPLEMENTED / BLOCKED / SKIPPED_OFFLINE)."""
        self._record_fetch(status=status, started_at=utc_iso(), query=query,
                           error=reason if status in ("BLOCKED", "FAILED") else reason)

    # -- офлайн -----------------------------------------------------------

    def _iter_saved(self) -> list[dict[str, Any]]:
        found = []
        for path in sorted(self.data_dir.glob(f"*/{self.source_name}/*.json")):
            if path.name == "manifest.json" or path.name.startswith(("search-", "page-", "events-", "labels-")):
                continue
            try:
                obj = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(obj, dict):
                found.append(obj)
        return found

    def _load_json_records(self) -> list[dict[str, Any]]:
        if not self.offline:
            raise AdapterError("Offline loading requires offline=True")
        return self._iter_saved()

    def _load_json_record(self, external_id: str) -> dict[str, Any]:
        if not self.offline:
            raise AdapterError("Offline loading requires offline=True")
        target = safe_filename(external_id) + ".json"
        for path in sorted(self.data_dir.glob(f"*/{self.source_name}/{target}"), reverse=True):
            try:
                obj = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(obj, dict):
                return obj
        raise OfflineDataNotFoundError(f"No saved {self.source_name} record: {external_id}")

    # -- жизненный цикл ---------------------------------------------------

    def finish(self, status: str = "COMPLETE", note: str | None = None) -> None:
        self._write_manifest()
        if self.offline or self._conn is None or not self._owns_snapshot:
            return
        with self._conn:
            radar_db.finish_snapshot(self._conn, self.snapshot_id, status, note)
        self._owns_snapshot = False

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None
        if self._conn is not None:
            if self._owns_snapshot:
                self.finish("PARTIAL", "Adapter closed before explicit finish")
            self._conn.close()
            self._conn = None

    def __enter__(self) -> "BaseAdapter":
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.finish("FAILED" if exc_type else "COMPLETE", str(exc) if exc else None)
        self.close()
