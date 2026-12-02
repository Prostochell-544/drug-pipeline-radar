"""PubMed E-utilities adapter (esearch → esummary → snapshots).

Даты: ``sortpubdate`` = "2017/03/15 12:34" → берём год; ``pubdate`` = "2017 Mar"
тоже даёт год. ``publication_date`` = YYYY, что валидно для partial date.
"""
from __future__ import annotations

import json
from typing import Any

from .base import AdapterError, BaseAdapter, utc_iso

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"


class PubMedAdapter(BaseAdapter):
    """Retrieve PubMed abstracts linked to prostate cancer trials."""

    source_name = "pubmed"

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
            if isinstance(obj, dict) and obj.get("uid") and obj.get("title"):
                found.append(obj)
        return found

    # -- helpers ----------------------------------------------------------

    @staticmethod
    def _year(record: dict[str, Any]) -> str | None:
        sort = record.get("sortpubdate")
        if isinstance(sort, str):
            head = sort.split("/", 1)[0].strip()
            if len(head) == 4 and head.isdigit():
                return head
        pub = record.get("pubdate")
        if isinstance(pub, str):
            token = pub.strip().split(" ", 1)[0]
            if len(token) == 4 and token.isdigit():
                return token
        return None

    # -- public -----------------------------------------------------------

    def search(
        self, term: str, *, retmax: int = 50,
        reldate_days: int | None = None,
    ) -> list[dict[str, Any]]:
        term = term.strip()
        if not term:
            raise ValueError("term must not be empty")
        if not 1 <= retmax <= 1000:
            raise ValueError("retmax must be between 1 and 1000")
        if reldate_days is not None and reldate_days < 1:
            raise ValueError("reldate_days must be positive")

        if self.offline:
            needle = term.casefold()
            return [
                r for r in self._load_json_records()
                if needle in json.dumps(r, ensure_ascii=False).casefold()
            ]

        started = utc_iso()
        results: list[dict[str, Any]] = []
        last_status: int | None = None
        last_path: str | None = None

        params = {"db": "pubmed", "term": term, "retmax": retmax, "retmode": "json"}
        if reldate_days is not None:
            params.update({"datetype": "pdat", "reldate": reldate_days})

        try:
            search_response = self._request(
                "GET", f"{EUTILS}/esearch.fcgi", params=params
            )
            last_status = search_response.status_code
            page = search_response.json()
            ids = page.get("esearchresult", {}).get("idlist", []) or []
            if not ids:
                self._record_fetch(
                    status="EMPTY", started_at=started, query=term,
                    http_status=last_status, n_records=0,
                )
                return []

            fetch_response = self._request(
                "GET", f"{EUTILS}/esummary.fcgi",
                params={"db": "pubmed", "id": ",".join(ids), "retmode": "json"},
            )
            last_status = fetch_response.status_code
            summaries = fetch_response.json().get("result", {})

            for pmid in ids:
                record = summaries.get(pmid)
                if not isinstance(record, dict):
                    continue
                saved = self._save_json_record(
                    external_id=str(pmid), payload=record,
                    source_url=f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                    raw_response=json.dumps(
                        record, ensure_ascii=False, separators=(",", ":")
                    ).encode("utf-8"),
                    publication_date=self._year(record),
                )
                last_path = saved["snapshot_path"]
                results.append(record)

            self._record_fetch(
                status="OK" if results else "EMPTY", started_at=started,
                query=term, http_status=last_status, n_records=len(results),
                snapshot_path=last_path,
            )
            return results
        except Exception as exc:
            self._record_fetch(
                status="FAILED", started_at=started, query=term,
                http_status=last_status, n_records=len(results),
                snapshot_path=last_path, error=str(exc),
            )
            raise