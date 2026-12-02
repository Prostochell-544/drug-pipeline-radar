"""openFDA — Drugs@FDA / drug/event / drug/label API adapter.

Две конечные точки:
* ``drug/event.json`` — ICSR (нежелательные явления) по препарату/показанию;
* ``drug/label.json`` — одобренные инструкции (drugs@fda).

Важно: openFDA отдаёт даты в формате ``YYYYMMDD``. ``radar_db.is_partial_date``
такие строки отвергает, поэтому адаптер конвертирует их в ISO: ``YYYY-MM-DD``
или ``YYYY-MM``. Непарсибельная строка → ``None`` (не «сегодня»).
"""
from __future__ import annotations

import json
from typing import Any

from .base import AdapterError, BaseAdapter, utc_iso

EVENT_URL = "https://api.fda.gov/drug/event.json"
LABEL_URL = "https://api.fda.gov/drug/label.json"


def _fda_date(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    v = value.strip()
    if len(v) == 8 and v.isdigit():
        return f"{v[0:4]}-{v[4:6]}-{v[6:8]}"
    if len(v) == 6 and v.isdigit():
        return f"{v[0:4]}-{v[4:6]}"
    if len(v) == 4 and v.isdigit():
        return v
    return None


class OpenFDAAdapter(BaseAdapter):
    """Retrieve openFDA event and label records with full raw snapshots."""

    source_name = "openfda"

    def __init__(
        self, *, data_dir: str = "data/snapshots",
        db_path: str | None = None, offline: bool = False,
        snapshot_id: str | None = None, snapshot_kind: str = "MANUAL",
        therapeutic_areas: tuple[str, ...] | list[str] = ("oncology/prostate",),
        timeout: float = 30.0,
    ) -> None:
        super().__init__(
            source_name=self.source_name, data_dir=data_dir, db_path=db_path,
            offline=offline, snapshot_id=snapshot_id, snapshot_kind=snapshot_kind,
            therapeutic_areas=therapeutic_areas, timeout=timeout,
        )

    # -- helpers ----------------------------------------------------------

    @staticmethod
    def _record_id(record: dict[str, Any], index: int) -> str:
        for key in ("safetyreportid", "safetyreportversion", "set_id", "id"):
            value = record.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        raise ValueError(f"openFDA record #{index} has no id field")

    @staticmethod
    def _dates(record: dict[str, Any]) -> tuple[str | None, str | None]:
        # receivedate — дата получения сообщения FDA (event date).
        # publication_date для ICSR не определена; НЕ подставляем receivedate.
        return _fda_date(record.get("receivedate")), None

    def _save_record(
        self, record: dict[str, Any], *,
        source_url: str, raw_bytes: bytes | None = None,
    ) -> dict[str, Any]:
        external_id = self._record_id(record, 0)
        event_date, publication_date = self._dates(record)
        return self._save_json_record(
            external_id=external_id, payload=record, source_url=source_url,
            raw_response=raw_bytes,
            event_date=event_date, publication_date=publication_date,
        )

    # -- offline ----------------------------------------------------------

    def _load_json_records(self) -> list[dict[str, Any]]:
        if not self.offline:
            raise AdapterError("Offline loading requires offline=True")
        found = []
        for path in sorted(self.data_dir.glob(f"*/{self.source_name}/*.json")):
            try:
                obj = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(obj, dict) and (
                "safetyreportid" in obj or "set_id" in obj
            ):
                found.append(obj)
        return found

    # -- public -----------------------------------------------------------

    def fetch_events(
        self, search: str, *, limit: int = 100, max_pages: int = 5,
    ) -> list[dict[str, Any]]:
        """Search ``drug/event.json``; offline фильтрует локальные снапшоты."""
        search = search.strip()
        if not search:
            raise ValueError("search must not be empty")
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        if max_pages < 1:
            raise ValueError("max_pages must be at least 1")

        if self.offline:
            needle = search.casefold()
            return [
                r for r in self._load_json_records()
                if needle in json.dumps(r, ensure_ascii=False).casefold()
            ]

        started = utc_iso()
        results: list[dict[str, Any]] = []
        last_status: int | None = None
        last_path: str | None = None
        try:
            for page_no in range(max_pages):
                params = {"search": search, "limit": limit, "skip": page_no * limit}
                response = self._request("GET", EVENT_URL, params=params)
                last_status = response.status_code
                page = response.json()
                if not isinstance(page, dict):
                    raise ValueError("openFDA returned a non-object JSON response")
                page_path = self._write_snapshot(
                    f"events-{page_no:04d}.json", response.content
                )
                last_path = str(page_path)
                records = page.get("results", [])
                if not isinstance(records, list):
                    raise ValueError("openFDA events response has no results array")
                for record in records:
                    if not isinstance(record, dict):
                        continue
                    saved = self._save_record(
                        record,
                        source_url="https://open.fda.gov/apis/drug/event/",
                        raw_bytes=json.dumps(
                            record, ensure_ascii=False, separators=(",", ":")
                        ).encode("utf-8"),
                    )
                    last_path = saved["snapshot_path"]
                    results.append(record)
                if len(records) < limit:
                    break
            self._record_fetch(
                status="OK" if results else "EMPTY", started_at=started,
                query=search, http_status=last_status, n_records=len(results),
                snapshot_path=last_path,
            )
            return results
        except Exception as exc:
            self._record_fetch(
                status="FAILED", started_at=started, query=search,
                http_status=last_status, n_records=len(results),
                snapshot_path=last_path, error=str(exc),
            )
            raise

    def fetch_labels(
        self, search: str, *, limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Search ``drug/label.json`` (одобренные инструкции)."""
        search = search.strip()
        if not search:
            raise ValueError("search must not be empty")
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")

        if self.offline:
            needle = search.casefold()
            return [
                r for r in self._load_json_records()
                if "set_id" in r and needle in json.dumps(r, ensure_ascii=False).casefold()
            ]

        started = utc_iso()
        last_status: int | None = None
        last_path: str | None = None
        results: list[dict[str, Any]] = []
        try:
            response = self._request(
                "GET", LABEL_URL, params={"search": search, "limit": limit}
            )
            last_status = response.status_code
            page = response.json()
            if not isinstance(page, dict):
                raise ValueError("openFDA returned a non-object JSON response")
            page_path = self._write_snapshot("labels-0000.json", response.content)
            last_path = str(page_path)
            for record in page.get("results", []):
                if not isinstance(record, dict):
                    continue
                set_id = record.get("set_id")
                if not isinstance(set_id, str) or not set_id.strip():
                    continue
                saved = self._save_record(
                    record,
                    source_url="https://open.fda.gov/apis/drug/label/",
                    raw_bytes=json.dumps(
                        record, ensure_ascii=False, separators=(",", ":")
                    ).encode("utf-8"),
                )
                last_path = saved["snapshot_path"]
                results.append(record)
            self._record_fetch(
                status="OK" if results else "EMPTY", started_at=started,
                query=search, http_status=last_status, n_records=len(results),
                snapshot_path=last_path,
            )
            return results
        except Exception as exc:
            self._record_fetch(
                status="FAILED", started_at=started, query=search,
                http_status=last_status, error=str(exc),
                snapshot_path=last_path,
            )
            raise