"""openFDA Drugs@FDA → регистрационные события (record_kind = REGULATORY_ACTION).

Запрос: ``drug/drugsfda.json`` с ``submissions.submission_status_date:[YYYYMMDD TO YYYYMMDD]``.
В выпуск идут только NDA/BLA (новые препараты и биопрепараты); ANDA — дженерики,
это не новая молекула, такие заявки пропускаются с отметкой в счётчике.

Правило типа события (``parse_rule`` в предупреждениях записи):
* ``ORIG`` + ``AP`` → ``APPROVAL``;
* ``SUPPL`` с классом ``EFFICACY`` + ``AP`` → ``NEW_INDICATION``;
* ``TA`` (tentative approval) → ``STATUS_CHANGE``;
* прочие дополнения (маркировка, производство) — не регистрационное событие, пропуск.

Даты openFDA приходят как ``YYYYMMDD`` и переводятся в ISO.
"""
from __future__ import annotations

from datetime import date
from typing import Any

from . import normalize
from .base import BaseAdapter, utc_iso

DRUGSFDA_URL = "https://api.fda.gov/drug/drugsfda.json"
APP_URL = "https://www.accessdata.fda.gov/scripts/cder/daf/index.cfm?event=overview.process&ApplNo={n}"
PARSER = {"kind": "DETERMINISTIC", "name": "openfda_drugsfda", "version": "0.2.0", "model": None}


def fda_date(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    v = value.strip()
    if len(v) == 8 and v.isdigit():
        return f"{v[0:4]}-{v[4:6]}-{v[6:8]}"
    return None


def classify(sub: dict[str, Any]) -> tuple[str | None, str]:
    stype = (sub.get("submission_type") or "").upper()
    status = (sub.get("submission_status") or "").upper()
    klass = (sub.get("submission_class_code") or "").upper()
    if status == "TA":
        return "STATUS_CHANGE", "submission_status = TA (предварительное одобрение)"
    if status != "AP":
        return None, f"submission_status = {status or '—'}"
    if stype == "ORIG":
        return "APPROVAL", "ORIG + AP → APPROVAL"
    if stype == "SUPPL" and klass == "EFFICACY":
        return "NEW_INDICATION", "SUPPL + EFFICACY + AP → NEW_INDICATION"
    return None, f"{stype} {klass}: не регистрационное событие"


def to_staged(app: dict[str, Any], sub: dict[str, Any], action: str, rule: str,
              load_date: str | None = None) -> dict[str, Any]:
    appno = app.get("application_number") or ""
    digits = "".join(ch for ch in appno if ch.isdigit())
    url = APP_URL.format(n=digits)
    of = app.get("openfda") or {}
    generic = [g for g in of.get("generic_name", []) or [] if isinstance(g, str)]
    brands = [b for b in of.get("brand_name", []) or [] if isinstance(b, str)]
    products = app.get("products") or []
    ingredients: list[str] = []
    for p in products:
        for ai in p.get("active_ingredients", []) or []:
            name = (ai.get("name") or "").strip()
            if name and name not in ingredients:
                ingredients.append(name)
        if p.get("brand_name") and p["brand_name"] not in brands:
            brands.append(p["brand_name"])
    interventions = []
    for name in ingredients or generic:
        inn = name.lower() if len(generic) == 1 and generic[0].lower() == name.lower() else None
        hint, _ = normalize.modality_hint(name)
        if hint is None and appno.startswith("BLA"):
            hint = None  # BLA — биопрепарат, но класс (антитело/белок/клетки) по номеру не определить
        interventions.append({
            "name_raw": name, "inn": inn, "dev_codes": [], "synonyms": brands[:5],
            "modality_hint": hint, "arm_role": "UNSPECIFIED", "quote": None,
        })
    action_date = fda_date(sub.get("submission_status_date"))
    return {
        "contract_version": 1, "record_kind": "REGULATORY_ACTION", "source": "openfda",
        "external_id": f"{appno}:{sub.get('submission_type')}-{sub.get('submission_number')}",
        "source_url": url, "event_date": action_date, "publication_date": None,
        "load_date": load_date or utc_iso(), "data_kind": "OBSERVED", "extractor": dict(PARSER),
        "interventions": interventions, "trial": None,
        "regulatory": {
            "authority": "FDA", "action": action, "application_number": appno,
            "product_name": brands[0] if brands else None, "sponsor": app.get("sponsor_name"),
            "indication_text": None, "action_date": action_date, "document_url": None,
        },
        "publication": None, "rf_registration": None,
        "warnings": [f"правило: {rule}", "показание в drugsfda не указано — см. инструкцию (label)"],
    }


class OpenFDAAdapter(BaseAdapter):
    """Регистрационные события FDA за окно дат."""

    source_name = "openfda"

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("therapeutic_areas", ())
        super().__init__(source_name=self.source_name, **kwargs)

    def fetch_approvals(self, start: date, end: date, *, limit: int = 100, max_pages: int = 5) -> list[dict[str, Any]]:
        search = (f"submissions.submission_status_date:[{start:%Y%m%d} TO {end:%Y%m%d}]"
                  " AND (application_number:NDA* OR application_number:BLA*)")
        if self.offline:
            return [r for r in self._load_json_records() if "application_number" in r]
        started = utc_iso()
        staged = 0
        skipped = 0
        last_status: int | None = None
        last_path: str | None = None
        try:
            for page_no in range(max_pages):
                params = {"search": search, "limit": limit, "skip": page_no * limit}
                response = self._request("GET", DRUGSFDA_URL, params=params)
                last_status = response.status_code
                if response.status_code == 404:  # openFDA: «ничего не найдено»
                    break
                page = response.json()
                last_path = str(self._write_snapshot(f"page-{page_no:03d}.json", response.content,
                                                     url=str(response.url), http_status=last_status))
                apps = page.get("results", []) or []
                for app in apps:
                    for sub in app.get("submissions", []) or []:
                        d = fda_date(sub.get("submission_status_date"))
                        if not d or not (start.isoformat() <= d <= end.isoformat()):
                            continue
                        action, rule = classify(sub)
                        if action is None:
                            skipped += 1
                            continue
                        rec = to_staged(app, sub, action, rule)
                        saved = self._save_json_record(
                            external_id=rec["external_id"], payload=app, source_url=rec["source_url"],
                            event_date=rec["event_date"],
                        )
                        self._stage_normalized(raw_record_id=saved["raw_record_id"], record=rec)
                        staged += 1
                if len(apps) < limit:
                    break
            self._record_fetch(status="OK" if staged else "EMPTY", started_at=started,
                               query=f"{search} (пропущено не-регистрационных дополнений: {skipped})",
                               http_status=last_status, n_records=staged, snapshot_path=last_path)
            return []
        except Exception as exc:
            self._record_fetch(status="FAILED", started_at=started, query=search, http_status=last_status,
                               n_records=staged, snapshot_path=last_path, error=str(exc))
            raise


def _by_name(self: "OpenFDAAdapter", name: str) -> int:
    """Все регистрационные действия FDA по МНН (без окна дат) — для точечного поиска молекулы."""
    search = f'openfda.generic_name:"{name}" OR products.active_ingredients.name:"{name.upper()}"'
    started = utc_iso()
    response = self._request("GET", DRUGSFDA_URL, params={"search": search, "limit": 20})
    if response.status_code == 404:
        self._record_fetch(status="EMPTY", started_at=started, query=search, http_status=404, n_records=0)
        return 0
    path = str(self._write_snapshot(f"page-{name}.json", response.content, url=str(response.url), http_status=response.status_code))
    n = 0
    for app in response.json().get("results", []) or []:
        for sub in app.get("submissions", []) or []:
            action, rule = classify(sub)
            if action is None:
                continue
            rec = to_staged(app, sub, action, rule)
            saved = self._save_json_record(external_id=rec["external_id"], payload=app, source_url=rec["source_url"], event_date=rec["event_date"])
            self._stage_normalized(raw_record_id=saved["raw_record_id"], record=rec)
            n += 1
    self._record_fetch(status="OK" if n else "EMPTY", started_at=started, query=search, http_status=response.status_code,
                       n_records=n, snapshot_path=path)
    return n


OpenFDAAdapter.fetch_by_name = _by_name
