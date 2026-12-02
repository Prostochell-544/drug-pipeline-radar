"""ClinicalTrials.gov API v2 adapter."""
from __future__ import annotations

from typing import Any
from urllib.parse import quote

from .base import BaseAdapter, utc_iso

API_URL = "https://clinicaltrials.gov/api/v2/studies"
STUDY_URL = "https://clinicaltrials.gov/study"


class ClinicalTrialsAdapter(BaseAdapter):
    """Retrieve ClinicalTrials.gov records and preserve raw source responses."""

    source_name = "ctgov"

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

    @staticmethod
    def _nct_id(study: dict[str, Any]) -> str:
        protocol = study.get("protocolSection") or {}
        ident = protocol.get("identificationModule") or {}
        value = ident.get("nctId")
        if not isinstance(value, str) or not value.startswith("NCT"):
            raise ValueError("Study JSON has no valid NCT ID")
        return value

    @staticmethod
    def _dates(study: dict[str, Any]) -> tuple[str | None, str | None]:
        status = (study.get("protocolSection") or {}).get("statusModule") or {}
        # Registry submission/first-posted date is an event date, not a paper publication date.
        event_date = status.get("studyFirstSubmitDate")
        if not isinstance(event_date, str):
            event_date = None
        return event_date, None

    @staticmethod
    def _parse_study(study: dict[str, Any]) -> dict[str, Any]:
        protocol = study.get("protocolSection") or {}
        ident = protocol.get("identificationModule") or {}
        status = protocol.get("statusModule") or {}
        design = protocol.get("designModule") or {}
        conditions = protocol.get("conditionsModule") or {}
        interventions = (protocol.get("armsInterventionsModule") or {}).get("interventions", [])
        outcomes = protocol.get("outcomesModule") or {}
        return {
            "nct_id": ident.get("nctId"),
            "brief_title": ident.get("briefTitle"),
            "official_title": ident.get("officialTitle"),
            "overall_status": status.get("overallStatus"),
            "study_type": design.get("studyType"),
            "phases": design.get("phases", []),
            "start_date": (status.get("startDateStruct") or {}).get("date"),
            "primary_completion_date": (status.get("primaryCompletionDateStruct") or {}).get("date"),
            "completion_date": (status.get("completionDateStruct") or {}).get("date"),
            "conditions": conditions.get("conditions", []),
            "interventions": [
                x.get("name") for x in interventions
                if isinstance(x, dict) and x.get("name")
            ],
            "primary_outcomes": outcomes.get("primaryOutcomes", []),
            "secondary_outcomes": outcomes.get("secondaryOutcomes", []),
        }

    def _save_study(
            self, study: dict[str, Any], *, raw_response: bytes | None = None
        ) -> dict[str, Any]:
            nct_id = self._nct_id(study)
            event_date, publication_date = self._dates(study)
            
            # 1. Сохраняем сырой ответ
            saved = self._save_json_record(
                external_id=nct_id, payload=study,
                source_url=f"{STUDY_URL}/{quote(nct_id)}",
                raw_response=raw_response,
                event_date=event_date, publication_date=publication_date,
            )
            
            # 2. Формируем нормализованный контракт (как в staged_trial_ctgov.json)
            parsed = self._parse_study(study)
            
            # Безопасный парсинг фазы (упрощенно)
            phase_raw = (parsed.get("phases") or ["UNKNOWN"])[0]
            phase_map = {"Phase 1": "PHASE1", "Phase 2": "PHASE2", "Phase 3": "PHASE3"}
            phase = phase_map.get(phase_raw, "UNKNOWN")
            
            staged_record = {
                "contract_version": 1,
                "record_kind": "TRIAL",
                "source": self.source_name,
                "external_id": nct_id,
                "source_url": f"{STUDY_URL}/{nct_id}",
                "load_date": utc_iso(),
                "data_kind": "OBSERVED",
                "extractor": {
                    "kind": "DETERMINISTIC",
                    "name": "ctgov_v2_adapter",
                    "version": "0.1.0"
                },
                "trial": {
                    "registry": "CTGOV",
                    "registry_id": nct_id,
                    "phase": phase,
                    "overall_status": parsed.get("overall_status") or "UNKNOWN",
                    "title": parsed.get("official_title"),
                    "enrollment": {"kind": "UNKNOWN"} # Пока не парсим Enrollment
                }
            }
            
            # 3. Кладем в буфер для Rust
            self._stage_normalized(
                raw_record_id=saved["raw_record_id"], 
                record=staged_record
            )
            
            return saved
    
    def get_study(self, nct_id: str) -> dict[str, Any]:
        """Get one study by NCT identifier, from API or local snapshots."""
        nct_id = nct_id.strip().upper()
        if len(nct_id) != 11 or not nct_id.startswith("NCT") or not nct_id[3:].isdigit():
            raise ValueError(f"Invalid ClinicalTrials.gov ID: {nct_id!r}")
        if self.offline:
            return self._load_json_record(nct_id)

        started = utc_iso()
        try:
            response = self._request("GET", f"{API_URL}/{quote(nct_id)}", params={"format": "json"})
            study = response.json()
            if not isinstance(study, dict):
                raise ValueError("ClinicalTrials.gov returned a non-object JSON response")
            saved = self._save_study(study, raw_response=response.content)
            self._record_fetch(
                status="OK", started_at=started, query=nct_id,
                http_status=response.status_code, n_records=1,
                snapshot_path=saved["snapshot_path"],
            )
            return study
        except Exception as exc:
            self._record_fetch(status="FAILED", started_at=started, query=nct_id, error=str(exc))
            raise

    def search_studies(
        self, query: str, *, page_size: int = 100, max_pages: int = 10,
    ) -> list[dict[str, Any]]:
        """Search studies; offline mode searches only saved JSON snapshots."""
        query = query.strip()
        if not query:
            raise ValueError("query must not be empty")
        if not 1 <= page_size <= 1000:
            raise ValueError("page_size must be between 1 and 1000")
        if max_pages < 1:
            raise ValueError("max_pages must be at least 1")

        if self.offline:
            needle = query.casefold()
            results = []
            for study in self._load_json_records():
                parsed = self._parse_study(study)
                haystack = " ".join([
                    str(parsed.get("brief_title") or ""),
                    str(parsed.get("official_title") or ""),
                    " ".join(parsed.get("conditions") or []),
                    " ".join(parsed.get("interventions") or []),
                ]).casefold()
                if needle in haystack:
                    results.append(study)
            return results

        started = utc_iso()
        results: list[dict[str, Any]] = []
        token: str | None = None
        last_status: int | None = None
        last_path: str | None = None
        try:
            for page_no in range(1, max_pages + 1):
                params: dict[str, Any] = {
                    "query.term": query, "pageSize": page_size, "format": "json",
                }
                if token:
                    params["pageToken"] = token
                response = self._request("GET", API_URL, params=params)
                last_status = response.status_code
                page = response.json()
                if not isinstance(page, dict) or not isinstance(page.get("studies", []), list):
                    raise ValueError("Invalid ClinicalTrials.gov search response")

                # Keep the complete API page byte-for-byte, as well as each study JSON.
                page_path = self._write_snapshot(f"search-page-{page_no:04d}.json", response.content)
                last_path = str(page_path)
                for study in page.get("studies", []):
                    if isinstance(study, dict):
                        saved = self._save_study(study)
                        last_path = saved["snapshot_path"]
                        results.append(study)

                token = page.get("nextPageToken")
                if not token or not page.get("studies"):
                    break

            self._record_fetch(
                status="OK" if results else "EMPTY", started_at=started,
                query=query, http_status=last_status, n_records=len(results),
                snapshot_path=last_path,
            )
            return results
        except Exception as exc:
            self._record_fetch(
                status="FAILED", started_at=started, query=query,
                http_status=last_status, n_records=len(results),
                snapshot_path=last_path, error=str(exc),
            )
            raise

    def get_parsed_study(self, nct_id: str) -> dict[str, Any]:
        """Return selected fields while preserving raw study data in snapshots."""
        return self._parse_study(self.get_study(nct_id))