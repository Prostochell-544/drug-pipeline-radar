"""ГРЛС (РФ): импорт выгрузки, сделанной вручную на grls.minzdrav.gov.ru (.xlsx/.csv).

Автоматический опрос ГРЛС не делается (у сайта нет API, бывают блокировки).
Пользователь скачивает выгрузку реестра и передаёт путь к файлу:
``radar-ingest grls-import --file выгрузка.xlsx``. Каждая строка становится
``RF_REGISTRATION`` с ``extractor.kind = MANUAL``. Статус, который не удалось
однозначно сопоставить, — ``NOT_VERIFIED`` (это не утверждение об отсутствии РУ).
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .base import BaseAdapter, utc_iso

GRLS_URL = "https://grls.rosminzdrav.ru/Grls_View_v2.aspx?routingGuid={guid}"
GRLS_SEARCH_URL = "https://grls.rosminzdrav.ru/GRLS.aspx"
PARSER = {"kind": "MANUAL", "name": "grls_manual_export", "version": "0.1.0", "model": None}

COLUMNS = {
    "registration_number": ("регистрационный номер", "номер ру", "№ ру"),
    "registration_date": ("дата регистрации", "дата государственной регистрации"),
    "trade_name": ("торговое наименование",),
    "inn": ("мнн", "международное непатентованное", "группировочное"),
    "holder": ("владелец", "держатель", "заявитель"),
    "status": ("статус", "состояние"),
    "forms": ("лекарственная форма", "формы выпуска"),
    "guid": ("guid", "routingguid"),
}


def _pick(row: dict[str, Any], key: str) -> str | None:
    for header, value in row.items():
        h = str(header).strip().lower()
        if any(h.startswith(p) for p in COLUMNS[key]) and value not in (None, ""):
            return str(value).strip()
    return None


def _iso(value: str | None) -> str | None:
    if not value:
        return None
    m = re.match(r"(\d{2})\.(\d{2})\.(\d{4})", value)
    if m:
        return f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", value)
    return m.group(0) if m else None


def grls_status(raw: str | None) -> str:
    low = (raw or "").lower()
    if not low:
        return "NOT_VERIFIED"
    if "аннулир" in low or "исключ" in low or "отменен" in low:
        return "NOT_REGISTERED"
    if "действ" in low or "зарегистр" in low:
        return "REGISTERED"
    return "NOT_VERIFIED"


class GrlsAdapter(BaseAdapter):
    source_name = "grls"

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("therapeutic_areas", ())
        super().__init__(source_name=self.source_name, **kwargs)

    def fetch(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        """Еженедельный запуск: ГРЛС не опрашивается автоматически."""
        self.record_not_available("NOT_IMPLEMENTED", "ГРЛС: автоматический опрос не выполняется; "
                                  "загрузите выгрузку командой grls-import --file …")
        return []

    def import_file(self, path: str | Path) -> int:
        from excel_io import import_workbook  # локальный импорт: openpyxl нужен только здесь

        started = utc_iso()
        path = Path(path)
        sheets = import_workbook(path).sheets
        n = 0
        for rows in sheets.values():
            for i, row in enumerate(rows, start=2):
                inn = _pick(row, "inn")
                if not inn:
                    continue
                reg = _pick(row, "registration_number")
                guid = _pick(row, "guid")
                url = GRLS_URL.format(guid=guid) if guid else GRLS_SEARCH_URL
                status_raw = _pick(row, "status") or ""
                rec = {
                    "contract_version": 1, "record_kind": "RF_REGISTRATION", "source": "grls",
                    "external_id": reg or f"{path.name}#R{i}", "source_url": url,
                    "event_date": _iso(_pick(row, "registration_date")), "publication_date": None,
                    "load_date": started, "data_kind": "OBSERVED", "extractor": dict(PARSER),
                    "interventions": [], "trial": None, "regulatory": None, "publication": None,
                    "rf_registration": {
                        "registration_number": reg, "trade_name": _pick(row, "trade_name"),
                        "inn_raw": inn, "holder": _pick(row, "holder"),
                        "registration_date": _iso(_pick(row, "registration_date")),
                        "status_raw": status_raw or "не указан в выгрузке",
                        "grls_status": grls_status(status_raw),
                        "dosage_forms": [f for f in [_pick(row, "forms")] if f],
                    },
                    "warnings": [f"ручная выгрузка {path.name}, строка {i}"]
                    + ([] if guid else ["нет GUID карточки — ссылка ведёт на поиск ГРЛС"]),
                }
                saved = self._save_json_record(external_id=rec["external_id"], payload={k: str(v) for k, v in row.items()},
                                               source_url=url, event_date=rec["event_date"])
                self._stage_normalized(raw_record_id=saved["raw_record_id"], record=rec)
                n += 1
        self._record_fetch(status="OK" if n else "EMPTY", started_at=started, query=f"файл {path.name}", n_records=n)
        return n
