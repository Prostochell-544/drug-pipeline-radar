"""ClinicalTrials.gov API v2 → сырые записи + ``StagedRecord`` (record_kind = TRIAL).

Запрос: ``query.cond`` по терапевтической области и
``filter.advanced = AREA[LastUpdatePostDate]RANGE[from,to]`` — в окно попадают КИ,
у которых за период что-то изменилось (новый протокол, старт набора, результаты,
смена статуса). Фазы — I, I/II, II, II/III и III (III нужна для контекста досье).

CT.gov включает и многие КИ с центрами в Китае и Японии: страны центров
сохраняются в ``trial.countries``, чтобы покрытие по странам было видно в выпуске.
"""
from __future__ import annotations

from datetime import date
from typing import Any
from urllib.parse import quote

from . import normalize
from .base import BaseAdapter, utc_iso

API_URL = "https://clinicaltrials.gov/api/v2/studies"
STUDY_URL = "https://clinicaltrials.gov/study"
PARSER = {"kind": "DETERMINISTIC", "name": "ctgov_v2", "version": "0.2.0", "model": None}

PHASE_FILTER = "(AREA[Phase]EARLY_PHASE1 OR AREA[Phase]PHASE1 OR AREA[Phase]PHASE2 OR AREA[Phase]PHASE3)"

STATUS_MAP = {
    "NOT_YET_RECRUITING", "RECRUITING", "ENROLLING_BY_INVITATION", "ACTIVE_NOT_RECRUITING",
    "COMPLETED", "SUSPENDED", "TERMINATED", "WITHDRAWN",
}
PRODUCT_TYPES = {"DRUG", "BIOLOGICAL", "GENETIC", "COMBINATION_PRODUCT"}
EXPERIMENTAL_ARMS = {"EXPERIMENTAL"}
CONTROL_ARMS = {"ACTIVE_COMPARATOR", "PLACEBO_COMPARATOR", "SHAM_COMPARATOR", "NO_INTERVENTION"}


def map_phase(phases: list[str] | None) -> str:
    p = set(phases or [])
    if not p:
        return "UNKNOWN"
    if p == {"NA"}:
        return "NOT_APPLICABLE"
    if {"PHASE1", "PHASE2"} <= p:
        return "PHASE1_2"
    if {"PHASE2", "PHASE3"} <= p:
        return "PHASE2_3"
    for code in ("PHASE4", "PHASE3", "PHASE2", "PHASE1", "EARLY_PHASE1"):
        if code in p:
            return code
    return "UNKNOWN"


def _d(struct: dict[str, Any] | None) -> str | None:
    value = (struct or {}).get("date")
    return value if isinstance(value, str) and value[:4].isdigit() else None


def _in_window(value: str | None, start: str | None, end: str | None) -> bool:
    if not value or not start or not end:
        return False
    # Частичная дата («2026-11») попадает в окно, если пересекается с ним.
    return value[: len(start)] >= start[: len(value)] and value[: len(end)] <= end[: len(value)]


def _arm_roles(arms_module: dict[str, Any]) -> dict[str, str]:
    """Название вмешательства → роль в КИ по типам групп (arm groups)."""
    arm_types = {a.get("label"): (a.get("type") or "").upper() for a in arms_module.get("armGroups", []) or []}
    roles: dict[str, str] = {}
    for iv in arms_module.get("interventions", []) or []:
        types = {arm_types.get(lbl, "") for lbl in iv.get("armGroupLabels", []) or []}
        exp, ctrl = bool(types & EXPERIMENTAL_ARMS), bool(types & CONTROL_ARMS)
        roles[iv.get("name", "")] = (
            "BOTH_ARMS" if exp and ctrl else "EXPERIMENTAL" if exp else "CONTROL" if ctrl else "UNSPECIFIED"
        )
    return roles


def pick_event(trial: dict[str, Any], start: str | None, end: str | None) -> tuple[str | None, str]:
    """Дата и тип изменения, ради которого запись попала в окно."""
    status = trial["overall_status"]
    if _in_window(trial["results_first_posted_date"], start, end):
        return trial["results_first_posted_date"], "результаты опубликованы в реестре"
    if status in ("TERMINATED", "SUSPENDED", "WITHDRAWN"):
        return trial["last_update_date"], f"статус {status}"
    if _in_window(trial["first_posted_date"], start, end):
        return trial["first_posted_date"], "новый протокол"
    if _in_window(trial["start_date"], start, end):
        return trial["start_date"], "старт набора"
    return trial["last_update_date"], "обновление записи"


def to_staged(study: dict[str, Any], *, window: tuple[str | None, str | None] = (None, None),
              load_date: str | None = None) -> dict[str, Any]:
    """Сырой JSON исследования → ``StagedRecord`` (контракт v1)."""
    protocol = study.get("protocolSection") or {}
    ident = protocol.get("identificationModule") or {}
    status = protocol.get("statusModule") or {}
    design = protocol.get("designModule") or {}
    conditions_mod = protocol.get("conditionsModule") or {}
    arms = protocol.get("armsInterventionsModule") or {}
    outcomes = protocol.get("outcomesModule") or {}
    sponsor_mod = protocol.get("sponsorCollaboratorsModule") or {}
    locations = (protocol.get("contactsLocationsModule") or {}).get("locations", []) or []

    nct_id = ident["nctId"]
    url = f"{STUDY_URL}/{quote(nct_id)}"
    warnings: list[str] = []
    title = ident.get("officialTitle") or ident.get("briefTitle")
    conditions = [c for c in conditions_mod.get("conditions", []) or [] if isinstance(c, str)]

    roles = _arm_roles(arms)
    interventions = []
    for iv in arms.get("interventions", []) or []:
        name = (iv.get("name") or "").strip()
        itype = (iv.get("type") or "").upper()
        # Плацебо остаётся в списке (роль CONTROL видна в досье), но молекулой его не делает radar-core.
        if not name or (itype not in PRODUCT_TYPES and "placebo" not in name.lower()):
            continue
        others = [o for o in iv.get("otherNames", []) or [] if isinstance(o, str) and o.strip()]
        hint, _why = normalize.modality_hint(name + " " + " ".join(others), itype)
        interventions.append({
            "name_raw": name,
            "inn": None,  # CT.gov не помечает МНН явно — сшивка по названию в radar-core
            "dev_codes": normalize.dev_codes(name, *others),
            "synonyms": [o for o in others if o.upper() not in normalize.dev_codes(o)],
            "modality_hint": hint,
            "arm_role": roles.get(iv.get("name", ""), "UNSPECIFIED"),
            "quote": None,
        })
    if not interventions:
        warnings.append("нет вмешательств типа DRUG/BIOLOGICAL/GENETIC")

    status_raw = status.get("overallStatus")
    overall = status_raw if status_raw in STATUS_MAP else "UNKNOWN"
    if overall == "UNKNOWN" and status_raw:
        warnings.append(f"статус {status_raw} не входит в словарь контракта")

    enroll = design.get("enrollmentInfo") or {}
    count = enroll.get("count") if isinstance(enroll.get("count"), int) and enroll.get("count") > 0 else None
    etype = (enroll.get("type") or "").upper()
    enrollment = {"count": count, "kind": "ACTUAL" if etype == "ACTUAL" else "ANTICIPATED" if etype == "ESTIMATED" else "UNKNOWN"}

    has_results = study.get("hasResults")
    endpoints: list[dict[str, Any]] = []
    seen: set[str] = set()
    for group, kind in ((outcomes.get("primaryOutcomes"), "primaryOutcomes"), (outcomes.get("secondaryOutcomes"), "secondaryOutcomes")):
        for o in group or []:
            label = o.get("measure") or ""
            code, pk = normalize.endpoint_code(label)
            if not code or code in seen:
                continue
            seen.add(code)
            endpoints.append({
                "endpoint_code": code, "progression_kind": pk, "endpoint_label_raw": label[:300],
                "status": "NOT_EXTRACTED", "value": None, "unit": None, "ci_low": None, "ci_high": None,
                "denominator": None, "source_url": url, "quote": None, "ci_level": None,
                "median_experimental": None, "median_control": None, "median_unit": None,
                "median_exp_not_reached": None, "median_ctrl_not_reached": None,
                "parse_rule": f"ctgov_v2: {kind}; числа не извлекаются без однозначного сопоставления"
                              + (" (в реестре есть результаты — см. досье)" if has_results else " (результатов в реестре нет)"),
                "data_kind": "OBSERVED",
            })

    area, state, cohort = normalize.disease_hints(conditions, title)
    secondary = [s.get("id") for s in ident.get("secondaryIdInfos", []) or [] if s.get("id")]
    org_id = (ident.get("orgStudyIdInfo") or {}).get("id")
    if org_id:
        secondary.insert(0, org_id)

    trial = {
        "registry": "CTGOV", "registry_id": nct_id,
        "secondary_ids": list(dict.fromkeys(secondary)),
        "title": title, "acronym": ident.get("acronym"),
        "phase": map_phase(design.get("phases")), "phase_raw": ",".join(design.get("phases") or []) or None,
        "overall_status": overall, "status_raw": status_raw, "why_stopped": status.get("whyStopped"),
        "sponsor": (sponsor_mod.get("leadSponsor") or {}).get("name"),
        "conditions": conditions, "disease_area": area, "disease_state_hint": state, "cohort_hint": cohort,
        "enrollment": enrollment,
        "start_date": _d(status.get("startDateStruct")),
        "primary_completion_date": _d(status.get("primaryCompletionDateStruct")),
        "completion_date": _d(status.get("completionDateStruct")),
        "first_posted_date": _d(status.get("studyFirstPostDateStruct")),
        "last_update_date": _d(status.get("lastUpdatePostDateStruct")),
        "results_first_posted_date": _d(status.get("resultsFirstPostDateStruct")),
        "countries": sorted({l.get("country") for l in locations if l.get("country")}),
        "has_results": has_results if isinstance(has_results, bool) else None,
        "endpoints": endpoints, "safety_events": [], "guideline_diff": None, "competitors_5y": [],
    }
    event_date, why = pick_event(trial, *window)
    return {
        "contract_version": 1, "record_kind": "TRIAL", "source": "ctgov",
        "external_id": nct_id, "source_url": url,
        "event_date": event_date, "publication_date": trial["last_update_date"],
        "load_date": load_date or utc_iso(), "data_kind": "OBSERVED", "extractor": dict(PARSER),
        "interventions": interventions, "trial": trial, "regulatory": None,
        "publication": None, "rf_registration": None,
        "warnings": warnings + [f"в окно попало: {why}"],
    }


class ClinicalTrialsAdapter(BaseAdapter):
    """Поиск КИ в ClinicalTrials.gov за окно дат с сохранением сырых ответов."""

    source_name = "ctgov"

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("therapeutic_areas", ("oncology/prostate",))
        super().__init__(source_name=self.source_name, **kwargs)

    def _save_study(self, study: dict[str, Any], window: tuple[str | None, str | None],
                    raw_response: bytes | None = None) -> dict[str, Any]:
        staged = to_staged(study, window=window)
        saved = self._save_json_record(
            external_id=staged["external_id"], payload=study, source_url=staged["source_url"],
            raw_response=raw_response, event_date=staged["event_date"],
            publication_date=staged["publication_date"],
        )
        self._stage_normalized(raw_record_id=saved["raw_record_id"], record=staged)
        return saved

    def get_study(self, nct_id: str) -> dict[str, Any]:
        nct_id = nct_id.strip().upper()
        if len(nct_id) != 11 or not nct_id.startswith("NCT") or not nct_id[3:].isdigit():
            raise ValueError(f"Invalid ClinicalTrials.gov ID: {nct_id!r}")
        if self.offline:
            return self._load_json_record(nct_id)
        started = utc_iso()
        try:
            response = self._request("GET", f"{API_URL}/{quote(nct_id)}", params={"format": "json"})
            study = response.json()
            saved = self._save_study(study, (None, None), raw_response=response.content)
            self._record_fetch(status="OK", started_at=started, query=nct_id,
                               http_status=response.status_code, n_records=1,
                               snapshot_path=saved["snapshot_path"])
            return study
        except Exception as exc:
            self._record_fetch(status="FAILED", started_at=started, query=nct_id, error=str(exc))
            raise

    def search_window(self, area: str, start: date, end: date, *, page_size: int = 100,
                      max_pages: int = 5, condition: str | None = None) -> list[dict[str, Any]]:
        """КИ области ``area`` с изменениями в окне [start, end]."""
        cond = condition or normalize.AREA_QUERIES.get(area, area)
        advanced = f"AREA[LastUpdatePostDate]RANGE[{start.isoformat()},{end.isoformat()}] AND AREA[StudyType]INTERVENTIONAL AND {PHASE_FILTER}"
        return self._search({"query.cond": cond, "filter.advanced": advanced},
                            label=f"{area}: {cond} | {start}..{end}",
                            window=(start.isoformat(), end.isoformat()),
                            page_size=page_size, max_pages=max_pages)

    def search_studies(self, query: str, *, page_size: int = 100, max_pages: int = 10) -> list[dict[str, Any]]:
        """Полнотекстовый поиск (без окна); офлайн — по сохранённым срезам."""
        query = query.strip()
        if not query:
            raise ValueError("query must not be empty")
        if self.offline:
            needle = query.casefold()
            return [s for s in self._load_json_records()
                    if "protocolSection" in s and needle in str(s.get("protocolSection")).casefold()]
        return self._search({"query.term": query}, label=query, window=(None, None),
                            page_size=page_size, max_pages=max_pages)

    def _search(self, base_params: dict[str, Any], *, label: str, window: tuple[str | None, str | None],
                page_size: int, max_pages: int) -> list[dict[str, Any]]:
        if not 1 <= page_size <= 1000:
            raise ValueError("page_size must be between 1 and 1000")
        started = utc_iso()
        results: list[dict[str, Any]] = []
        token: str | None = None
        last_status: int | None = None
        last_path: str | None = None
        slug = "search-" + "".join(ch for ch in label.split(":")[0] if ch.isalnum())[:20]
        try:
            for page_no in range(1, max_pages + 1):
                params = {**base_params, "pageSize": page_size, "format": "json"}
                if token:
                    params["pageToken"] = token
                response = self._request("GET", API_URL, params=params)
                last_status = response.status_code
                page = response.json()
                if not isinstance(page, dict) or not isinstance(page.get("studies", []), list):
                    raise ValueError("Invalid ClinicalTrials.gov search response")
                last_path = str(self._write_snapshot(f"{slug}-{page_no:03d}.json", response.content,
                                                     url=str(response.url), http_status=last_status))
                for study in page.get("studies", []):
                    if isinstance(study, dict) and (study.get("protocolSection") or {}).get("identificationModule", {}).get("nctId"):
                        self._save_study(study, window)  # сырьё — в файле страницы, запись — в raw_records
                        results.append(study)
                token = page.get("nextPageToken")
                if not token:
                    break
            self._record_fetch(status="OK" if results else "EMPTY", started_at=started, query=label,
                               http_status=last_status, n_records=len(results), snapshot_path=last_path)
            return results
        except Exception as exc:
            self._record_fetch(status="FAILED", started_at=started, query=label, http_status=last_status,
                               n_records=len(results), snapshot_path=last_path, error=str(exc))
            raise

    def get_parsed_study(self, nct_id: str) -> dict[str, Any]:
        return to_staged(self.get_study(nct_id))
