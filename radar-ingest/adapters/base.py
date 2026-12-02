
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import ssl
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import httpx
import radar_db


class AdapterError(RuntimeError):
    """Base adapter error."""


class SourceUnavailableError(AdapterError):
    """Remote source unavailable or returned an HTTP error."""


class OfflineDataNotFoundError(AdapterError):
    """Requested record is not available in local snapshots."""


def utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def safe_filename(value: str) -> str:
    value = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip()).strip("._")
    return value or "record"


class BaseAdapter:
    """Shared HTTPX, snapshot, SQLite logging and offline functionality."""

    source_name = "unknown"
            
    def __init__(
        self, *, source_name: str | None = None,
        data_dir: str | Path = "data/snapshots",
        db_path: str | Path | None = None, offline: bool = False,
        snapshot_id: str | None = None, snapshot_kind: str = "MANUAL",
        therapeutic_areas: tuple[str, ...] | list[str] = (),
        timeout: float = 30.0,
    ) -> None:
        self.source_name = source_name or self.source_name
        if self.source_name == "unknown":
            raise ValueError("Subclass must define source_name")
        if timeout <= 0:
            raise ValueError("timeout must be positive")

        self.data_dir = Path(data_dir)
        self.offline = offline
        self.timeout = timeout
        self.snapshot_id = snapshot_id or (
            f"{self.source_name}-{datetime.now(timezone.utc):%Y%m%d}-{uuid.uuid4().hex[:8]}"
        )
        self.snapshot_dir = self.data_dir / datetime.now(timezone.utc).date().isoformat() / self.source_name
        if not self.offline:
            self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        self._client: httpx.Client | None = None
        self._conn: sqlite3.Connection | None = None
        self._snapshot_started = False

        if not offline:
            self._conn = radar_db.connect(db_path or radar_db.DEFAULT_DB)
            try:
                radar_db.apply_migrations(self._conn)
                radar_db.create_snapshot(
                    self._conn, self.snapshot_id, kind=snapshot_kind,
                    therapeutic_areas=therapeutic_areas,
                    snapshot_dir=str(self.snapshot_dir),
                    note=f"Source adapter: {self.source_name}",
                )
                self._conn.commit()
                self._snapshot_started = True
            except Exception:
                self._conn.close()
                self._conn = None
                raise

    def _create_http_client(self) -> httpx.Client:
        ca = os.getenv("SSL_CERT_FILE") or os.getenv("REQUESTS_CA_BUNDLE")
        verify = ssl.create_default_context(cafile=ca) if ca else True
        return httpx.Client(
            trust_env=True, verify=verify, timeout=self.timeout,
            follow_redirects=True,
            headers={"User-Agent": "radar-ingest/0.1.0"},
        )
    def _stage_normalized(
        self, *, raw_record_id: int, record: dict[str, Any]
    ) -> int | None:
        """Сохраняет нормализованную запись для Rust-ядра."""
        if self.offline or self._conn is None:
            return None
        try:
            with self._conn:
                return radar_db.stage_record(self._conn, raw_record_id, record)
        except radar_db.ContractError as exc:
            print(f"[{self.source_name}] Ошибка валидации staged_record: {exc}")
            return None
            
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
        try:
            response = self.client.request(method, url, params=params)
            response.raise_for_status()
            return response
        except httpx.HTTPStatusError as exc:
            raise SourceUnavailableError(
                f"{self.source_name}: HTTP {exc.response.status_code} for {exc.request.url}"
            ) from exc
        except httpx.HTTPError as exc:
            raise SourceUnavailableError(f"{self.source_name}: {exc}") from exc

    def _write_snapshot(self, filename: str, content: bytes) -> Path:
        path = self.snapshot_dir / safe_filename(filename)
        temp = path.with_suffix(path.suffix + ".tmp")
        temp.write_bytes(content)
        temp.replace(path)
        return path

    def _save_json_record(
        self, *, external_id: str, payload: dict[str, Any], source_url: str,
        raw_response: bytes | None = None, event_date: str | None = None,
        publication_date: str | None = None,
    ) -> dict[str, Any]:
        if self.offline:
            raise AdapterError("Cannot save records in offline mode")
        raw_bytes = raw_response if raw_response is not None else json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        path = self._write_snapshot(f"{safe_filename(external_id)}.json", raw_bytes)
        assert self._conn is not None
        with self._conn:
            raw_id = radar_db.insert_raw_record(
                self._conn, snapshot_id=self.snapshot_id, source=self.source_name,
                external_id=external_id, payload=payload, source_url=source_url,
                event_date=event_date, publication_date=publication_date,
            )
        return {
            "raw_record_id": raw_id, "external_id": external_id,
            "source_url": source_url, "snapshot_path": str(path),
            "raw_response_sha256": hashlib.sha256(raw_bytes).hexdigest(),
        }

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

    def _load_json_records(self) -> list[dict[str, Any]]:
        if not self.offline:
            raise AdapterError("Offline loading requires offline=True")
        found = []
        for path in sorted(self.data_dir.glob(f"*/{self.source_name}/*.json")):
            try:
                obj = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(obj, dict) and "protocolSection" in obj:
                found.append(obj)
        return found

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

    def finish(self, status: str = "COMPLETE", note: str | None = None) -> None:
        if self.offline or self._conn is None or not self._snapshot_started:
            return
        with self._conn:
            radar_db.finish_snapshot(self._conn, self.snapshot_id, status, note)
        self._snapshot_started = False

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None
        if self._conn is not None:
            if self._snapshot_started:
                self.finish("PARTIAL", "Adapter closed before explicit finish")
            self._conn.close()
            self._conn = None

    def __enter__(self) -> "BaseAdapter":
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.finish("FAILED" if exc_type else "COMPLETE", str(exc) if exc else None)
        self.close()
