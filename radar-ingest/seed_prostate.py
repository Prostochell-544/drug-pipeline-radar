"""Импорт эталонного справочника РПЖ в единую SQLite-БД «Радара».

Читает все 7 листов ``data/reference/Prostate_Cancer_Trial_Registry.xlsx`` и узлы
клинического маршрута из ``data/reference/Prostate_Cancer_Pathway.html``,
применяет ``migrations/001_init.sql`` (та же схема, что у ``radar-core``) и
загружает данные в одной транзакции.

Принципы:
* каждая непустая строка каждого листа сохраняется без изменений в ``raw_records``
  (``source_url`` указывает на конкретный диапазон ячеек);
* числа извлекаются только детерминированными правилами и только при
  однозначности текста; иначе остаётся дословная цитата и ``NULL`` (не 0);
* неизвестные заголовки, статусы, фазы, состояния болезни или единицы — ошибка
  импорта, а не молчаливое «как-нибудь»;
* повторный запуск идемпотентен: эталонные данные прошлых загрузок заменяются.

Запуск::

    python radar-ingest/seed_prostate.py            # data/radar.db
    python radar-ingest/seed_prostate.py --db other.db --reset
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

import openpyxl
from openpyxl.utils import get_column_letter

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_XLSX = ROOT / "data" / "reference" / "Prostate_Cancer_Trial_Registry.xlsx"
DEFAULT_PATHWAY = ROOT / "data" / "reference" / "Prostate_Cancer_Pathway.html"
DEFAULT_DB = ROOT / "data" / "radar.db"
MIGRATION = ROOT / "migrations" / "001_init.sql"

SOURCE_XLSX = "reference_xlsx"
SOURCE_PATHWAY = "reference_pathway_html"
DISEASE_AREA = "oncology/prostate"
HEADER_ROW = 6
FIRST_DATA_ROW = 7

EXPECTED_SHEETS = ["Исследования", "Пример ФЭ", "Препараты", "Регистрация РФ", "Критерии", "РФ 2024", "Как использовать"]

EXPECTED_HEADERS = {
    "Исследования": [
        "ID", "Исследование", "Публикации", "Фаза", "Состояние болезни", "Популяция", "N включённых",
        "Экспериментальная схема", "Контроль", "Тип точки прогрессирования", "Результат этой точки", "OS", "ORR",
        "PR rate", "Безопасность", "Контекст и ограничения", "Первичные источники", "Дата проверки", "Статус PFS",
        "Статус OS", "Статус ORR", "Статус PR", "Статус безопасности",
    ],
    "Препараты": ["МНН", "Исследования", "ID исследований", "Роль в данных", "Регистрационный контекст"],
    "Регистрация РФ": [
        "МНН или режим", "Препарат и реквизиты", "Показание в найденном источнике", "Уровень проверки",
        "Статус ГРЛС", "Первичные источники", "Дата проверки",
    ],
    "Критерии": ["Код", "Название или профиль", "Определение", "Обязательный контекст", "Источник"],
    "РФ 2024": ["Показатель", "Значение", "Единица", "Печатная страница", "Источник"],
    "Как использовать": ["Тема", "Правило", "Практическое следствие"],
}

ENDPOINT_STATUSES = {
    "AVAILABLE", "AVAILABLE_WITH_NOT_REACHED", "NOT_EXTRACTED",
    "NO_SIGNIFICANT_DIFFERENCE_WITH_MISSING_ESTIMATE", "NOT_APPLICABLE",
}
STATUS_ALLOWS_ESTIMATE = {"AVAILABLE", "AVAILABLE_WITH_NOT_REACHED"}
STATUS_ALLOWS_MEDIANS = STATUS_ALLOWS_ESTIMATE | {"NO_SIGNIFICANT_DIFFERENCE_WITH_MISSING_ESTIMATE"}

# (код конечной точки, колонка результата, колонка статуса)
ENDPOINT_COLUMNS = [
    ("PFS", "Результат этой точки", "Статус PFS"),
    ("OS", "OS", "Статус OS"),
    ("ORR", "ORR", "Статус ORR"),
    ("PR_RATE", "PR rate", "Статус PR"),
    ("SAFETY", "Безопасность", "Статус безопасности"),
]


class SeedError(RuntimeError):
    """Входной файл не соответствует ожидаемому контракту."""


# ---------------------------------------------------------------------------
# Словарь молекул (ручной, версия seed_curated_v1)
# ---------------------------------------------------------------------------
# МНН на русском — ровно как на листе «Препараты». Английские МНН, коды разработки
# и синонимы нужны для сшивки с ClinicalTrials.gov/jRCT/ChiCTR (Этап 4) и
# подлежат сверке. Механизм/мишень здесь НЕ заполняются: это задача экстракции
# из первичных источников.

@dataclass(frozen=True)
class MoleculeDef:
    inn_ru: str
    inn: str
    stems: tuple[str, ...]          # подстроки для поиска в русскоязычных схемах (нижний регистр)
    modality: str
    dev_codes: tuple[str, ...] = ()
    synonyms: tuple[str, ...] = ()
    background: bool = False        # сопутствующий компонент (глюкокортикоид) — не «исследуемая молекула»

    @property
    def canonical_id(self) -> str:
        return "mol_" + re.sub(r"[^a-z0-9]+", "_", self.inn.lower()).strip("_")


MOLECULES: tuple[MoleculeDef, ...] = (
    MoleculeDef("абиратерон", "abiraterone", ("абиратерон",), "SMALL_MOLECULE", ("CB7630",), ("abiraterone acetate", "Zytiga", "Зитига")),
    MoleculeDef("апалутамид", "apalutamide", ("апалутамид",), "SMALL_MOLECULE", ("ARN-509", "JNJ-56021927"), ("Erleada", "Эрлеада")),
    MoleculeDef("бикалутамид", "bicalutamide", ("бикалутамид",), "SMALL_MOLECULE", ("ICI-176334",), ("Casodex",)),
    MoleculeDef("гозерелин", "goserelin", ("гозерелин",), "PEPTIDE", ("ICI-118630",), ("Zoladex", "Золадекс")),
    MoleculeDef("даролутамид", "darolutamide", ("даролутамид",), "SMALL_MOLECULE", ("ODM-201", "BAY-1841788"), ("Nubeqa", "Нубека")),
    MoleculeDef("дегареликс", "degarelix", ("дегареликс",), "PEPTIDE", ("FE-200486",), ("Firmagon", "Фирмагон")),
    MoleculeDef("деносумаб", "denosumab", ("деносумаб",), "MONOCLONAL_ANTIBODY", ("AMG-162",), ("Xgeva", "Prolia")),
    MoleculeDef("доцетаксел", "docetaxel", ("доцетаксел",), "SMALL_MOLECULE", ("RP-56976",), ("Taxotere",)),
    MoleculeDef("золедроновая кислота", "zoledronic acid", ("золедрон",), "SMALL_MOLECULE", ("CGP-42446",), ("Zometa",)),
    MoleculeDef("кабазитаксел", "cabazitaxel", ("кабазитаксел",), "SMALL_MOLECULE", ("XRP6258",), ("Jevtana",)),
    MoleculeDef("карбоплатин", "carboplatin", ("карбоплатин",), "SMALL_MOLECULE"),
    MoleculeDef("лейпрорелин", "leuprorelin", ("лейпрорелин", "лейпролид"), "PEPTIDE", (), ("leuprolide", "Lupron", "Eligard", "Люкрин")),
    MoleculeDef("лютеция-177 випивотид тетраксетан", "lutetium (177Lu) vipivotide tetraxetan", ("лютеци", "177lu", "psma-617"), "RADIOPHARMACEUTICAL", ("AAA617",), ("177Lu-PSMA-617", "Pluvicto")),
    MoleculeDef("митоксантрон", "mitoxantrone", ("митоксантрон",), "SMALL_MOLECULE"),
    MoleculeDef("нилутамид", "nilutamide", ("нилутамид",), "SMALL_MOLECULE", (), ("Anandron",)),
    MoleculeDef("нирапариб", "niraparib", ("нирапариб",), "SMALL_MOLECULE", ("MK-4827",), ("Zejula",)),
    MoleculeDef("олапариб", "olaparib", ("олапариб",), "SMALL_MOLECULE", ("AZD2281", "KU-0059436"), ("Lynparza", "Линпарза")),
    MoleculeDef("пембролизумаб", "pembrolizumab", ("пембролизумаб",), "MONOCLONAL_ANTIBODY", ("MK-3475",), ("Keytruda", "Китруда", "Пемброриа")),
    MoleculeDef("преднизон", "prednisone", ("преднизон",), "SMALL_MOLECULE", background=True),
    MoleculeDef("радия-223 дихлорид", "radium-223 dichloride", ("радия-223", "радий-223", "радий 223", "радия 223"), "RADIOPHARMACEUTICAL", ("BAY-88-8223",), ("Xofigo", "Ксофиго", "Alpharadin")),
    MoleculeDef("релуголикс", "relugolix", ("релуголикс",), "SMALL_MOLECULE", ("TAK-385",), ("Orgovyx",)),
    MoleculeDef("талазопариб", "talazoparib", ("талазопариб",), "SMALL_MOLECULE", ("BMN-673",), ("Talzenna", "Талценна")),
    MoleculeDef("трипторелин", "triptorelin", ("трипторелин",), "PEPTIDE", (), ("Diphereline", "Диферелин")),
    MoleculeDef("флутамид", "flutamide", ("флутамид",), "SMALL_MOLECULE"),
    MoleculeDef("энзалутамид", "enzalutamide", ("энзалутамид",), "SMALL_MOLECULE", ("MDV3100",), ("Xtandi", "Кстанди")),
    MoleculeDef("цисплатин", "cisplatin", ("цисплатин",), "SMALL_MOLECULE"),
    MoleculeDef("этопозид", "etoposide", ("этопозид",), "SMALL_MOLECULE"),
    MoleculeDef("преднизолон", "prednisolone", ("преднизолон",), "SMALL_MOLECULE", background=True),
)
MOLECULE_BY_RU = {m.inn_ru: m for m in MOLECULES}
DICTIONARY_SOURCE = "seed_curated_v1: МНН(ru) из листа «Препараты»; англ. МНН, коды и синонимы внесены вручную и подлежат сверке (Этап 4)"


def find_molecules(text: str | None) -> list[tuple[int, MoleculeDef]]:
    """Все молекулы словаря, упомянутые в тексте, с позицией первого упоминания."""
    if not text:
        return []
    low = text.lower()
    found = []
    for m in MOLECULES:
        positions = [low.find(s) for s in m.stems if s in low]
        if positions:
            found.append((min(positions), m))
    return sorted(found, key=lambda x: x[0])


# ---------------------------------------------------------------------------
# Детерминированные правила нормализации
# ---------------------------------------------------------------------------

PHASE_MAP = {"I": "PHASE1", "II": "PHASE2", "III": "PHASE3", "IV": "PHASE4", "I–II": "PHASE1_2", "II–III": "PHASE2_3"}


def parse_phase(raw: str) -> tuple[str, str | None]:
    head, _, rest = raw.partition(",")
    key = head.strip().replace("-", "–").replace("/", "–")
    if key not in PHASE_MAP:
        raise SeedError(f"неизвестная фаза {raw!r}")
    return PHASE_MAP[key], (rest.strip() or None)


def map_disease_state(raw: str) -> tuple[str, str | None, str, str]:
    """→ (disease_state, cohort_node_id, cohort_status, rule)."""
    s = raw.strip()
    low = s.lower()
    if s == "mHSPC":
        return "MHSPC", "mhspc", "CONFIRMED", "состояние «mHSPC» → узел mhspc"
    if s.startswith("mCRPC"):
        return "MCRPC", "mcrpc", "CONFIRMED", f"состояние «{s}» начинается с mCRPC → узел mcrpc"
    if low.startswith("нмкррпж"):
        return "NMCRPC", "nmcrpc", "CONFIRMED", "состояние «нмКРРПЖ…» → узел nmcrpc"
    if "биохимический рецидив" in low:
        return "BCR", "bcr", "CONFIRMED", "состояние содержит «биохимический рецидив» → узел bcr"
    if "стадии d2" in low:
        return "METASTATIC_UNSPECIFIED", None, "UNMAPPED", "метастатический (D2), гормональная чувствительность не указана — узел не выбран"
    if low in ("распространённый рпж", "распространённый рпж, показана адт", "рпж любой стадии, показана адт"):
        return "ADT_CANDIDATE", None, "UNMAPPED", "показана АДТ без уточнения M-статуса и чувствительности — узел не выбран"
    raise SeedError(f"неизвестное состояние болезни {raw!r}")


def map_progression_kind(raw: str) -> str:
    low = raw.lower()
    rules = [
        (low.startswith("mfs"), "MFS"),
        ("sre" in low, "TIME_TO_SRE"),
        ("тестостерон" in low, "TESTOSTERONE_SUPPRESSION"),
        ("неудачи лечения" in low, "TIME_TO_TREATMENT_FAILURE"),
        (low.startswith("клиническая pfs"), "CLINICAL_PFS"),
        (low.startswith("композитная pfs"), "COMPOSITE_PFS"),
        ("биохимического, симптоматического или радиографического" in low, "TIME_TO_COMPOSITE_PROGRESSION"),
        (low.startswith("rpfs"), "RPFS"),
        (low.startswith("psa-pfs") or low.startswith("psa pfs"), "PSA_PFS"),
        ("pfs не извлечена" in low, "UNSPECIFIED"),
    ]
    for cond, kind in rules:
        if cond:
            return kind
    raise SeedError(f"неизвестный тип точки прогрессирования {raw!r}")


NUM = r"\d+(?:[,.]\d+)?"
DEC = r"\d+[,.]\d+"
RE_HR = re.compile(rf"\bHR\s+({DEC})(?:\s*\((?:({NUM})%\s*ДИ\s*)?({DEC})\s*[–-]\s*({DEC})\))?")
RE_ANY_CI = re.compile(rf"{DEC}\s*\((?:[^()]*?ДИ\s*)?{DEC}\s*[–-]\s*{DEC}\)")
RE_MEDIANS = re.compile(rf"(?<![\d,.%])({DEC})\s+против\s+({DEC})\s+мес")
RE_MEDIAN_NR_VS = re.compile(rf"медиана не достигнута против\s+({DEC})\s+мес", re.IGNORECASE)
RE_CUTOFF = re.compile(r"(?:[Дд]ата среза|[Сс]рез)\s+(\d{2})\.(\d{2})\.(\d{4})")
RE_CHECK_DATE = re.compile(r"Проверка\s+(\d{2})\.(\d{2})\.(\d{4})")
RE_VERSION_DATE = re.compile(r"Версия\s+(\d{2})\.(\d{2})\.(\d{4})")
RE_YEAR = re.compile(r"\b(19\d{2}|20\d{2})\b")
RE_URL = re.compile(r"https?://\S+")
RE_REF_CODES = re.compile(r"\[(R\d+(?:[–-]R\d+)?)\]")

MEDIAN_RULE_NOTE = "порядок «экспериментальная, затем контроль» — правило листа «Как использовать»"


def num(s: str) -> float:
    return float(s.replace(",", "."))


def dmy_to_iso(m: re.Match[str]) -> str:
    d, mo, y = m.groups()
    datetime(int(y), int(mo), int(d))  # календарная проверка
    return f"{y}-{mo}-{d}"


@dataclass
class ParsedNumbers:
    value: float | None = None
    unit: str | None = None
    ci_low: float | None = None
    ci_high: float | None = None
    ci_level: float | None = None
    median_experimental: float | None = None
    median_control: float | None = None
    median_unit: str | None = None
    median_exp_not_reached: bool | None = None
    median_ctrl_not_reached: bool | None = None
    rules: list[str] = field(default_factory=list)


def parse_time_to_event(text: str, status: str) -> ParsedNumbers:
    """HR и медианы из текста PFS/OS — только при однозначном совпадении."""
    out = ParsedNumbers()
    if status in STATUS_ALLOWS_ESTIMATE:
        hrs = RE_HR.findall(text)
        n_ci = len(RE_ANY_CI.findall(text))
        if len(hrs) == 1 and n_ci <= 1:
            hr, level, lo, hi = hrs[0]
            out.value, out.unit = num(hr), "HR"
            if lo and hi:
                out.ci_low, out.ci_high = num(lo), num(hi)
                out.ci_level = num(level) if level else None
            out.rules.append("HR: единственное «HR x (…ДИ a–b)» в тексте" + ("; уровень ДИ не указан — не подставлен" if lo and not level else ""))
        elif hrs:
            out.rules.append(f"HR не извлечён: неоднозначно ({len(hrs)} HR, {n_ci} интервалов) — см. цитату")
    if status in STATUS_ALLOWS_MEDIANS:
        meds = RE_MEDIANS.findall(text)
        nr = RE_MEDIAN_NR_VS.findall(text)
        if len(meds) == 1 and not nr:
            out.median_experimental, out.median_control = num(meds[0][0]), num(meds[0][1])
            out.median_unit = "months"
            out.median_exp_not_reached = out.median_ctrl_not_reached = False
            out.rules.append(f"медианы: единственное «a против b мес»; {MEDIAN_RULE_NOTE}")
        elif len(nr) == 1 and not meds:
            out.median_control, out.median_unit = num(nr[0]), "months"
            out.median_exp_not_reached, out.median_ctrl_not_reached = True, False
            out.rules.append(f"медианы: «медиана не достигнута против b мес» → эксп. NR; {MEDIAN_RULE_NOTE}")
        elif meds or nr:
            out.rules.append("медианы не извлечены: несколько совпадений — см. цитату")
    if not out.rules:
        out.rules.append("числа не извлекались: нет однозначного шаблона; хранится цитата")
    return out


# ---------------------------------------------------------------------------
# Чтение листов
# ---------------------------------------------------------------------------

@dataclass
class SheetRow:
    sheet: str
    row: int
    cells: dict[str, Any]           # 'A7' → значение
    fields: dict[str, Any]          # заголовок → значение (для табличных листов)
    last_col: str

    @property
    def external_id(self) -> str:
        return f"{self.sheet}!R{self.row}"

    def cell_uri(self, rel_xlsx: str, col: str | None = None) -> str:
        if col:
            return f"file:{rel_xlsx}#{self.sheet}!{col}{self.row}"
        return f"file:{rel_xlsx}#{self.sheet}!A{self.row}:{self.last_col}{self.row}"


def clean(v: Any) -> Any:
    if isinstance(v, str):
        v = v.strip()
        return v or None
    return v


def read_sheet_rows(ws, headers: list[str] | None) -> list[SheetRow]:
    """Все непустые строки листа (начиная со 2-й). Для табличных листов — поля по заголовку."""
    if headers is not None:
        actual = [clean(c.value) for c in ws[HEADER_ROW]][: len(headers)]
        if actual != headers:
            raise SeedError(f"лист «{ws.title}»: заголовки {actual} ≠ ожидаемым {headers}")
        extra = [c.coordinate for c in ws[HEADER_ROW][len(headers):] if clean(c.value) is not None]
        if extra:
            raise SeedError(f"лист «{ws.title}»: неожиданные столбцы {extra}")
    rows = []
    for r in ws.iter_rows(min_row=2):
        cells = {c.coordinate: clean(c.value) for c in r if clean(c.value) is not None}
        if not cells:
            continue
        row_num = r[0].row
        fields: dict[str, Any] = {}
        if headers is not None and row_num >= FIRST_DATA_ROW:
            fields = {h: clean(r[i].value) if i < len(r) else None for i, h in enumerate(headers)}
        rows.append(SheetRow(ws.title, row_num, cells, fields, get_column_letter(ws.max_column)))
    return rows


def data_rows(rows: Iterable[SheetRow]) -> list[SheetRow]:
    return [r for r in rows if r.row >= FIRST_DATA_ROW and r.fields and r.fields.get(next(iter(r.fields))) is not None]


def split_sources(text: str | None) -> tuple[list[str], str | None]:
    if not text:
        return [], None
    urls = [u.rstrip(".,;)") for u in RE_URL.findall(text)]
    rest = RE_URL.sub("", text).strip(" \n;,")
    return urls, (rest or None)


SOURCE_KIND_BY_DOMAIN = [
    (("pubmed.ncbi.nlm.nih.gov", "pmc.ncbi.nlm.nih.gov", "nejm.org", "ascopubs.org", "nature.com", "doi.org", "thelancet.com", "orca.cardiff.ac.uk", "jamanetwork.com", "sciencedirect.com", "cyberleninka.ru"), "PUBLICATION"),
    (("clinicaltrials.gov", "jrct.niph.go.jp", "chictr.org.cn"), "REGISTRY"),
    (("accessdata.fda.gov", "fda.gov", "ema.europa.eu", "nice.org.uk", "pots.minzdrav.gov.ru", "grls.rosminzdrav.ru"), "REGULATOR"),
    (("dailymed.nlm.nih.gov",), "LABEL"),
    (("glavonco.ru",), "STATISTICS"),
    (("recist.eortc.org", "cancer.gov", "dctd.cancer.gov", "gov.uk", "ispor.org"), "METHODOLOGY"),
    (("abbvie.ru", "astrazeneca.ru", "ipsen.com", "ferring.ru", "jnj.com", "bayer.ru", "everpharma.ru", "pfizer.com"), "MANUFACTURER"),
]


def source_kind(url: str) -> tuple[str, str]:
    if url.startswith("file:"):
        return "file", "REFERENCE_FILE"
    domain = (urlparse(url).hostname or "").lower()
    for domains, kind in SOURCE_KIND_BY_DOMAIN:
        if any(domain == d or domain.endswith("." + d) for d in domains):
            return domain, kind
    return domain, "OTHER"


# ---------------------------------------------------------------------------
# Загрузчик
# ---------------------------------------------------------------------------

class Seeder:
    def __init__(self, conn: sqlite3.Connection, xlsx: Path, pathway: Path, load_date: str):
        self.conn = conn
        self.xlsx = xlsx
        self.pathway = pathway
        self.load_date = load_date
        self.rel_xlsx = self._rel(xlsx)
        self.rel_pathway = self._rel(pathway)
        self.sha = hashlib.sha256(xlsx.read_bytes()).hexdigest()
        self.snapshot_id = f"ref-prostate-{self.sha[:8]}"
        self.warnings: list[str] = []
        self.raw_ids: dict[str, int] = {}
        self.reference_version: str | None = None

    @staticmethod
    def _rel(p: Path) -> str:
        try:
            return p.resolve().relative_to(ROOT).as_posix()
        except ValueError:
            return p.resolve().as_posix()

    # --- служебное ------------------------------------------------------------

    def q(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        return self.conn.execute(sql, tuple(params))

    def source_id(self, url: str) -> int:
        domain, kind = source_kind(url)
        self.q("INSERT OR IGNORE INTO sources (url, domain, kind) VALUES (?, ?, ?)", (url, domain, kind))
        return self.q("SELECT id FROM sources WHERE url = ?", (url,)).fetchone()[0]

    def link_sources(self, entity_type: str, entity_id: str, urls: list[str]) -> None:
        for i, url in enumerate(dict.fromkeys(urls), start=1):
            self.q(
                "INSERT OR IGNORE INTO entity_sources (entity_type, entity_id, source_id, ordinal) VALUES (?, ?, ?, ?)",
                (entity_type, entity_id, self.source_id(url), i),
            )

    def raw(self, source: str, external_id: str, payload: dict, source_url: str,
            event_date: str | None = None, publication_date: str | None = None) -> int:
        text = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
        cur = self.q(
            """INSERT INTO raw_records (snapshot_id, source, external_id, raw_payload, payload_sha256,
                                        event_date, publication_date, load_date, source_url)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (self.snapshot_id, source, external_id, text, hashlib.sha256(text.encode()).hexdigest(),
             event_date, publication_date, self.load_date, source_url),
        )
        self.raw_ids[external_id] = cur.lastrowid
        return cur.lastrowid

    def raw_row(self, row: SheetRow, event_date: str | None = None) -> int:
        payload = {"sheet": row.sheet, "row": row.row, "cells": row.cells}
        if row.fields:
            payload["fields"] = row.fields
        return self.raw(SOURCE_XLSX, row.external_id, payload, row.cell_uri(self.rel_xlsx),
                        event_date=event_date, publication_date=self.reference_version)

    # --- очистка прошлой эталонной загрузки ----------------------------------------

    def purge_previous_reference(self) -> int:
        old = [r[0] for r in self.q("SELECT id FROM snapshots WHERE kind = 'REFERENCE' AND therapeutic_areas LIKE '%oncology/prostate%'")]
        if not old:
            return 0
        marks = ",".join("?" * len(old))
        raw_sub = f"SELECT id FROM raw_records WHERE snapshot_id IN ({marks})"
        self.q(f"DELETE FROM entity_sources WHERE entity_type = 'trial' AND entity_id IN (SELECT id FROM trials WHERE registry = 'REFERENCE')")
        self.q("DELETE FROM entity_sources WHERE entity_type IN ('rf_registration', 'rf_epidemiology', 'endpoint_definition', 'pe_example')")
        self.q("DELETE FROM trials WHERE registry = 'REFERENCE'")
        for table in ("rf_registrations", "rf_epidemiology", "endpoint_definitions", "reference_rules"):
            self.q(f"DELETE FROM {table} WHERE raw_record_id IN ({raw_sub}) OR raw_record_id IS NULL", old)
        self.q("DELETE FROM rf_context WHERE source_note LIKE 'Лист «Регистрация РФ»%'")
        self.q("DELETE FROM reference_notes")
        self.q("DELETE FROM pe_example_cells")
        self.q("DELETE FROM assumptions WHERE scenario_id LIKE 'PE_EXAMPLE%'")
        self.q(f"DELETE FROM snapshots WHERE id IN ({marks})", old)
        return len(old)

    # --- основной сценарий ---------------------------------------------------------

    def run(self) -> None:
        wb = openpyxl.load_workbook(self.xlsx)                    # формулы
        wb_values = openpyxl.load_workbook(self.xlsx, data_only=True)  # кэш значений
        if wb.sheetnames != EXPECTED_SHEETS:
            raise SeedError(f"листы {wb.sheetnames} ≠ ожидаемым {EXPECTED_SHEETS}")

        usage_rows = read_sheet_rows(wb["Как использовать"], EXPECTED_HEADERS["Как использовать"])
        version = next((RE_VERSION_DATE.search(str(v)) for r in usage_rows for v in r.cells.values() if RE_VERSION_DATE.search(str(v))), None)
        if not version:
            raise SeedError("не найдена дата версии справочника («Версия ДД.ММ.ГГГГ») на листе «Как использовать»")
        self.reference_version = dmy_to_iso(version)

        self.q(
            """INSERT INTO snapshots (id, created_at, kind, therapeutic_areas, status, source_file, source_sha256, note)
               VALUES (?, ?, 'REFERENCE', ?, 'IN_PROGRESS', ?, ?, ?)""",
            (self.snapshot_id, self.load_date, json.dumps([DISEASE_AREA]), self.rel_xlsx, self.sha,
             f"Эталонный справочник РПЖ, версия {self.reference_version}; узлы маршрута — {self.rel_pathway}"),
        )

        sheets = {name: read_sheet_rows(wb[name], EXPECTED_HEADERS.get(name)) for name in EXPECTED_SHEETS}
        self.load_notes(sheets)
        self.load_cohort_nodes()
        self.load_molecules(sheets["Препараты"])
        self.load_criteria(sheets["Критерии"])
        self.load_trials(sheets["Исследования"], sheets["Препараты"])
        self.load_registrations(sheets["Регистрация РФ"])
        self.load_epidemiology(sheets["РФ 2024"])
        self.load_rules(usage_rows)
        self.load_pe_example(wb["Пример ФЭ"], wb_values["Пример ФЭ"], sheets["Пример ФЭ"])
        self.q("UPDATE snapshots SET status = 'COMPLETE' WHERE id = ?", (self.snapshot_id,))

    # --- оговорки листов --------------------------------------------------------------

    RF_LIMITS_FIRST_ROW = 23  # лист «РФ 2024»: блок «Ограничения интерпретации»

    def load_notes(self, sheets: dict[str, list[SheetRow]]) -> None:
        """Заголовки (строка 2), оговорки (строка 4), строки заголовков таблиц и блок
        ограничений «РФ 2024». Строки данных сохраняются профильными загрузчиками."""
        for name, rows in sheets.items():
            for r in rows:
                limits = name == "РФ 2024" and r.row >= self.RF_LIMITS_FIRST_ROW
                if r.row < HEADER_ROW or limits:
                    for cell, text in r.cells.items():
                        if r.row == 2 or (limits and r.row == self.RF_LIMITS_FIRST_ROW):
                            kind = "SHEET_TITLE"
                        elif r.row == 4:
                            kind = "SHEET_DISCLAIMER"
                        else:
                            kind = "INTERPRETATION_LIMIT"
                        self.q("INSERT INTO reference_notes (sheet, cell, note_kind, text) VALUES (?, ?, ?, ?)",
                               (name, cell, kind, str(text)))
                    self.raw_row(r)
                elif r.row == HEADER_ROW and name in EXPECTED_HEADERS:
                    self.raw_row(r)

    # --- узлы клинического маршрута -------------------------------------------------

    NODE_STATES = {"m0": "M0_HORMONE_SENSITIVE", "mhspc": "MHSPC", "crpc": "CRPC", "nmcrpc": "NMCRPC", "mcrpc": "MCRPC", "bcr": "BCR"}

    def load_cohort_nodes(self) -> None:
        doc = self.pathway.read_text(encoding="utf-8")
        groups = re.findall(r'<g id="([^"]+)">(.*?)</g>', doc, flags=re.S)
        if not groups:
            raise SeedError("в Prostate_Cancer_Pathway.html не найдены узлы <g id=…>")
        for node_id, body in groups:
            texts = [" ".join(html.unescape(re.sub(r"<[^>]+>", "", t)).split())
                     for t in re.findall(r"<text[^>]*>(.*?)</text>", body, flags=re.S)]
            texts = [t for t in texts if t]
            if not texts:
                raise SeedError(f"узел {node_id} без подписи")
            uri = f"file:{self.rel_pathway}#{node_id}"
            kind = "LINK_LABEL" if "link" in node_id else "NODE"
            self.q(
                """INSERT INTO cohort_nodes (node_id, node_kind, label, sublabel, disease_state, source_url)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(node_id) DO UPDATE SET node_kind = excluded.node_kind, label = excluded.label,
                       sublabel = excluded.sublabel, disease_state = excluded.disease_state, source_url = excluded.source_url""",
                (node_id, kind, texts[0], " · ".join(texts[1:]) or None, self.NODE_STATES.get(node_id), uri),
            )
            self.raw(SOURCE_PATHWAY, f"node:{node_id}", {"node_id": node_id, "texts": texts}, uri, publication_date=self.reference_version)

    # --- молекулы -------------------------------------------------------------------

    def load_molecules(self, rows: list[SheetRow]) -> None:
        for r in data_rows(rows):
            self.raw_row(r)
        listed = {r.fields["МНН"] for r in data_rows(rows)}
        unknown = listed - set(MOLECULE_BY_RU)
        if unknown:
            raise SeedError(f"МНН без записи в словаре seed: {sorted(unknown)}")
        for m in MOLECULES:
            if m.inn_ru not in listed:
                raise SeedError(f"словарь содержит МНН {m.inn_ru!r}, которого нет на листе «Препараты»")
            self.q(
                """INSERT INTO molecules (canonical_id, inn, inn_ru, dev_codes_json, synonyms_json, modality,
                                          mechanism, target, izvarino_fit_score, dictionary_source, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?)
                   ON CONFLICT(canonical_id) DO UPDATE SET inn = excluded.inn, inn_ru = excluded.inn_ru,
                       dev_codes_json = excluded.dev_codes_json, synonyms_json = excluded.synonyms_json,
                       modality = excluded.modality, dictionary_source = excluded.dictionary_source, updated_at = excluded.updated_at""",
                (m.canonical_id, m.inn, m.inn_ru, json.dumps(list(m.dev_codes), ensure_ascii=False),
                 json.dumps(list(m.synonyms), ensure_ascii=False), m.modality, DICTIONARY_SOURCE, self.load_date, self.load_date),
            )

    # --- словарь конечных точек -------------------------------------------------------

    CRITERIA_CATEGORY = {
        "OS": "ENDPOINT", "PFS": "ENDPOINT", "rPFS": "ENDPOINT", "MFS": "ENDPOINT", "ORR": "ENDPOINT", "PR rate": "ENDPOINT",
        "RECIST 1.1": "RESPONSE_CRITERIA", "PCWG3": "RESPONSE_CRITERIA", "PCWG4": "RESPONSE_CRITERIA", "iRECIST": "RESPONSE_CRITERIA",
        "PSA50 / PSA90": "BIOCHEMICAL_RESPONSE", "CTCAE": "SAFETY_SCALE",
        "НП": "SOURCE_TEXT_CODE", "NR / не достигнуто": "SOURCE_TEXT_CODE", "Не применимо": "SOURCE_TEXT_CODE", "Не извлечено": "SOURCE_TEXT_CODE",
        "AVAILABLE": "REGISTRY_STATUS_CODE", "AVAILABLE_WITH_NOT_REACHED": "REGISTRY_STATUS_CODE", "NOT_EXTRACTED": "REGISTRY_STATUS_CODE",
        "NO_SIGNIFICANT_DIFFERENCE_WITH_MISSING_ESTIMATE": "REGISTRY_STATUS_CODE",
    }

    def load_criteria(self, rows: list[SheetRow]) -> None:
        self.defined_status_codes: set[str] = set()
        for r in data_rows(rows):
            f = r.fields
            code = f["Код"]
            if code not in self.CRITERIA_CATEGORY:
                raise SeedError(f"лист «Критерии»: неизвестный код {code!r}")
            category = self.CRITERIA_CATEGORY[code]
            if category == "REGISTRY_STATUS_CODE":
                if code not in ENDPOINT_STATUSES:
                    raise SeedError(f"код статуса {code!r} не поддержан схемой")
                self.defined_status_codes.add(code)
            raw_id = self.raw_row(r)
            self.q(
                """INSERT INTO endpoint_definitions (code, category, name, definition, required_context, source_ref, raw_record_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (code, category, f["Название или профиль"], f["Определение"], f["Обязательный контекст"], f["Источник"], raw_id),
            )
            urls, _ = split_sources(f["Источник"])
            self.link_sources("endpoint_definition", code, urls)

    # --- исследования -----------------------------------------------------------------

    def load_trials(self, rows: list[SheetRow], drug_rows: list[SheetRow]) -> None:
        header_note = next((str(r.cells.get("A4")) for r in rows if r.row == 4), "")
        m = RE_CHECK_DATE.search(header_note)
        if not m:
            raise SeedError("лист «Исследования»: не найдена «Проверка ДД.ММ.ГГГГ» в A4")
        check_date = dmy_to_iso(m)
        comparability = RE_CHECK_DATE.sub("", header_note).strip(" .") + "."

        # МНН → ID исследований (лист «Препараты»)
        links: dict[str, list[tuple[MoleculeDef, str | None]]] = {}
        for r in data_rows(drug_rows):
            mol = MOLECULE_BY_RU[r.fields["МНН"]]
            for tid in re.split(r"[;,]\s*", r.fields["ID исследований"] or ""):
                if tid.strip():
                    links.setdefault(tid.strip(), []).append((mol, r.fields["Роль в данных"]))

        seen = set()
        for r in data_rows(rows):
            f = r.fields
            tid = f["ID"]
            if tid in seen:
                raise SeedError(f"дубликат ID исследования {tid}")
            seen.add(tid)

            statuses = {code: f[col] for code, _, col in ENDPOINT_COLUMNS}
            for code, st in statuses.items():
                if st not in ENDPOINT_STATUSES:
                    raise SeedError(f"{tid}: неизвестный статус {code}={st!r}")
                if st not in self.defined_status_codes:
                    raise SeedError(f"{tid}: статус {st} не определён на листе «Критерии»")

            phase, design = parse_phase(f["Фаза"])
            state, node, cohort_status, cohort_rule = map_disease_state(f["Состояние болезни"])
            urls, source_note = split_sources(f["Первичные источники"])
            if not urls:
                raise SeedError(f"{tid}: нет URL первичных источников")
            all_text = " ".join(str(v) for v in f.values() if v is not None)
            cutoffs = sorted({dmy_to_iso(mm) for mm in RE_CUTOFF.finditer(all_text)})
            event_date = cutoffs[0] if len(cutoffs) == 1 else None
            if len(cutoffs) > 1:
                self.warnings.append(f"{tid}: несколько дат среза {cutoffs} — event_date не заполнена")
            years = sorted(int(y) for y in RE_YEAR.findall(f["Публикации"] or ""))
            publication_date = str(years[-1]) if years else None
            n = f["N включённых"]
            if n is not None and (not isinstance(n, (int, float)) or n != int(n) or n <= 0):
                raise SeedError(f"{tid}: некорректное N включённых {n!r}")
            if f["Дата проверки"] is not None:
                raise SeedError(f"{tid}: «Дата проверки» в строке заполнена — нужна поддержка в seed")

            raw_id = self.raw_row(r, event_date=event_date)

            # конечные точки
            endpoints = []
            for code, text_col, status_col in ENDPOINT_COLUMNS:
                status, quote = f[status_col], f[text_col]
                col_letter = get_column_letter(EXPECTED_HEADERS["Исследования"].index(text_col) + 1)
                ep: dict[str, Any] = {
                    "endpoint_code": code,
                    "progression_kind": map_progression_kind(f["Тип точки прогрессирования"]) if code == "PFS" else None,
                    "endpoint_label_raw": f["Тип точки прогрессирования"] if code == "PFS" else None,
                    "status": status, "value": None, "unit": None, "ci_low": None, "ci_high": None, "ci_level": None,
                    "denominator": None, "median_experimental": None, "median_control": None, "median_unit": None,
                    "median_exp_not_reached": None, "median_ctrl_not_reached": None,
                    "quote": quote, "data_kind": "OBSERVED",
                    "source_url": r.cell_uri(self.rel_xlsx, col_letter),
                }
                if code in ("PFS", "OS") and quote:
                    p = parse_time_to_event(quote, status)
                    for k in ("value", "unit", "ci_low", "ci_high", "ci_level", "median_experimental", "median_control",
                              "median_unit", "median_exp_not_reached", "median_ctrl_not_reached"):
                        ep[k] = getattr(p, k)
                    ep["parse_rule"] = "; ".join(p.rules)
                else:
                    ep["parse_rule"] = "числа не извлекались (Этап 1): хранится дословная цитата справочника"
                self.check_endpoint_text(tid, ep)
                endpoints.append(ep)

            # молекулы исследования
            exp_found = {m.canonical_id: pos for pos, m in find_molecules(f["Экспериментальная схема"])}
            ctl_found = {m.canonical_id for _, m in find_molecules(f["Контроль"])}
            linked = {m.canonical_id: (m, note, "лист «Препараты»") for m, note in links.get(tid, [])}
            for _, m in find_molecules(f["Экспериментальная схема"]) + find_molecules(f["Контроль"]):
                if m.canonical_id not in linked:
                    linked[m.canonical_id] = (m, None, "упоминание в схеме (нет в листе «Препараты»)")
                    self.warnings.append(f"{tid}: {m.inn_ru} упомянут в схеме, но не связан с КИ на листе «Препараты»")
            primary, primary_pos = None, None
            for cid, (m, _, _) in linked.items():
                if cid in exp_found and cid not in ctl_found and not m.background:
                    if primary_pos is None or exp_found[cid] < primary_pos:
                        primary, primary_pos = cid, exp_found[cid]
            molecule_rule = ("первый МНН экспериментальной схемы, отсутствующий в контроле (глюкокортикоиды исключены)"
                             if primary else None)
            if primary is None:
                fallback = [(pos, cid) for cid, pos in exp_found.items() if cid in linked and not linked[cid][0].background]
                if fallback:
                    primary = min(fallback)[1]
                    molecule_rule = ("запасное правило: первый МНН экспериментальной схемы; он же упомянут в тексте контроля "
                                     "(многорукавное КИ или общий компонент) — проверить вручную")
                    self.warnings.append(f"{tid}: исследуемая молекула выбрана запасным правилом ({primary})")

            self.q(
                """INSERT INTO trials (id, raw_record_id, canonical_molecule_id, molecule_rule, registry, registry_id, acronym,
                                       nct_ids_json, phase, phase_raw, design_note, disease_area, disease_state, disease_state_raw,
                                       population, experimental_arm, control_arm, cohort_node_id, cohort_status, cohort_rule,
                                       n_enrolled, endpoints_json, safety_json, limitations, comparability_note, source_url,
                                       publication_years, event_date, publication_date, load_date, check_date, data_kind)
                   VALUES (?, ?, ?, ?, 'REFERENCE', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OBSERVED')""",
                (tid, raw_id, primary, molecule_rule, tid, f["Исследование"],
                 json.dumps(sorted(set(re.findall(r"NCT\d{8}", all_text)))), phase, f["Фаза"], design, DISEASE_AREA, state,
                 f["Состояние болезни"], f["Популяция"], f["Экспериментальная схема"], f["Контроль"], node, cohort_status,
                 cohort_rule, int(n) if n is not None else None,
                 json.dumps([{k: v for k, v in ep.items()} for ep in endpoints], ensure_ascii=False),
                 json.dumps({"status": statuses["SAFETY"], "quote": f["Безопасность"], "source_url": endpoints[-1]["source_url"]}, ensure_ascii=False),
                 f["Контекст и ограничения"], comparability, urls[0], f["Публикации"], event_date, publication_date,
                 self.load_date, check_date),
            )
            for ep in endpoints:
                self.q(
                    """INSERT INTO trial_endpoints (trial_id, endpoint_code, progression_kind, endpoint_label_raw, status, value, unit,
                                                    ci_low, ci_high, ci_level, denominator, median_experimental, median_control,
                                                    median_unit, median_exp_not_reached, median_ctrl_not_reached, quote, parse_rule,
                                                    data_kind, source_url)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (tid, ep["endpoint_code"], ep["progression_kind"], ep["endpoint_label_raw"], ep["status"], ep["value"], ep["unit"],
                     ep["ci_low"], ep["ci_high"], ep["ci_level"], ep["denominator"], ep["median_experimental"], ep["median_control"],
                     ep["median_unit"], _b(ep["median_exp_not_reached"]), _b(ep["median_ctrl_not_reached"]), ep["quote"],
                     ep["parse_rule"], ep["data_kind"], ep["source_url"]),
                )
            for cid, (m, note, rule) in linked.items():
                in_exp, in_ctl = cid in exp_found, cid in ctl_found
                role = "BOTH_ARMS" if in_exp and in_ctl else "EXPERIMENTAL" if in_exp else "CONTROL" if in_ctl else "UNSPECIFIED"
                self.q(
                    "INSERT INTO trial_molecules (trial_id, canonical_molecule_id, arm_role, role_note, match_rule) VALUES (?, ?, ?, ?, ?)",
                    (tid, cid, role, note, f"{rule}; роль — по вхождению МНН в тексты схем"),
                )
            self.link_sources("trial", tid, urls)
            if source_note:
                self.warnings.append(f"{tid}: в «Первичных источниках» есть текст без URL: {source_note!r}")

    def check_endpoint_text(self, tid: str, ep: dict) -> None:
        status, quote = ep["status"], (ep["quote"] or "").lower()
        label = f"{tid}/{ep['endpoint_code']}"
        if status == "AVAILABLE" and quote.startswith("не извлечено"):
            raise SeedError(f"{label}: статус AVAILABLE при цитате «Не извлечено»")
        if status == "NOT_EXTRACTED" and not quote.startswith("не извлечено"):
            self.warnings.append(f"{label}: NOT_EXTRACTED, но цитата не начинается с «Не извлечено»")
        if status == "AVAILABLE_WITH_NOT_REACHED":
            if "не достигнут" not in quote:
                self.warnings.append(f"{label}: AVAILABLE_WITH_NOT_REACHED без «не достигнута» в цитате")
            elif ep["median_experimental"] is not None and ep["median_control"] is not None:
                self.warnings.append(
                    f"{label}: AVAILABLE_WITH_NOT_REACHED, но обе медианы извлечены ({ep['median_experimental']} vs "
                    f"{ep['median_control']}); «не достигнута» в цитате, вероятно, относится к значимости — сверить статус"
                )

    # --- регистрация РФ -------------------------------------------------------------

    GRLS_STATUS = {"не сверен": "NOT_VERIFIED"}

    def load_registrations(self, rows: list[SheetRow]) -> None:
        per_molecule: dict[str, list[str]] = {}
        for i, r in enumerate(data_rows(rows), start=1):
            f = r.fields
            reg_id = f"RU-REG-{i:02d}"
            status_raw = f["Статус ГРЛС"]
            if status_raw not in self.GRLS_STATUS:
                raise SeedError(f"{reg_id}: неизвестный статус ГРЛС {status_raw!r}")
            urls, note = split_sources(f["Первичные источники"])
            check = f["Дата проверки"]
            if check is not None:
                raise SeedError(f"{reg_id}: заполнена «Дата проверки» — нужна поддержка в seed")
            raw_id = self.raw_row(r)
            codes = ", ".join(RE_REF_CODES.findall(f["Уровень проверки"] or "")) or None
            self.q(
                """INSERT INTO rf_registrations (id, raw_record_id, inn_or_regimen, product_details, indication_text, verification_level,
                                                 reference_codes, grls_status_raw, grls_status, source_note, check_date, load_date)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)""",
                (reg_id, raw_id, f["МНН или режим"], f["Препарат и реквизиты"], f["Показание в найденном источнике"],
                 f["Уровень проверки"], codes, status_raw, self.GRLS_STATUS[status_raw], note, self.load_date),
            )
            mols = find_molecules(f["МНН или режим"])
            if not mols:
                raise SeedError(f"{reg_id}: не удалось сопоставить «{f['МНН или режим']}» со словарём молекул")
            for _, m in mols:
                self.q(
                    "INSERT INTO rf_registration_molecules (registration_id, canonical_molecule_id, match_rule) VALUES (?, ?, ?)",
                    (reg_id, m.canonical_id, "вхождение МНН в «МНН или режим»"),
                )
                per_molecule.setdefault(m.canonical_id, []).append(reg_id)
            self.link_sources("rf_registration", reg_id, urls)
        for cid, regs in per_molecule.items():
            self.q(
                """INSERT INTO rf_context (canonical_molecule_id, grls_status, guideline_diff, patents_json, five_year_competitors_json,
                                           updated_at, source_note)
                   VALUES (?, 'NOT_VERIFIED', NULL, NULL, NULL, ?, ?)
                   ON CONFLICT(canonical_molecule_id) DO UPDATE SET grls_status = excluded.grls_status,
                       updated_at = excluded.updated_at, source_note = excluded.source_note""",
                (cid, self.load_date,
                 f"Лист «Регистрация РФ» ({', '.join(regs)}): ГРЛС недоступен при проверке, статус РУ не сверен — "
                 "это не утверждение об отсутствии регистрации. Патенты и конкуренты не анализировались (NULL)."),
            )

    # --- эпидемиология РФ ---------------------------------------------------------------

    UNIT_RAW = {"пациенты": "PATIENTS", "ЗНО": "TUMORS", "%": "PERCENT", "% зарегистрированных ЗНО": "PERCENT_OF_TUMORS",
                "на 100 тысяч всего населения": "PER_100K_POPULATION"}
    # показатель → (код, ожидаемая единица, знаменатель, примечание интерпретации)
    INDICATORS = {
        "Пациенты с впервые в жизни установленным диагнозом C61, взятые на учет":
            ("NEW_PATIENTS_REGISTERED", "PATIENTS", None, "Приток пациентов за год; не равен числу зарегистрированных ЗНО (65 200)."),
        "Зарегистрированные ЗНО C61 без посмертно учтенных":
            ("REGISTERED_TUMORS", "TUMORS", None, "Единица — опухоль (ЗНО), не пациент; знаменатель долей стадий."),
        "На учете на конец года":
            ("CONTINGENT_EOY", "PATIENTS", None, "Накопленный контингент; не равен числу получателей системного лечения."),
        "На учете 5 лет и более": ("CONTINGENT_5Y_PLUS", "PATIENTS", None, None),
        "Доля на учете 5 лет и более":
            ("SHARE_CONTINGENT_5Y_PLUS", "PERCENT", "CONTINGENT_EOY", "Доля контингента; НЕ является пятилетней общей выживаемостью (OS)."),
        "Стадия I": ("STAGE_I", "PERCENT_OF_TUMORS", "REGISTERED_TUMORS", None),
        "Стадия II": ("STAGE_II", "PERCENT_OF_TUMORS", "REGISTERED_TUMORS", None),
        "Стадия III": ("STAGE_III", "PERCENT_OF_TUMORS", "REGISTERED_TUMORS", None),
        "Стадия IV": ("STAGE_IV", "PERCENT_OF_TUMORS", "REGISTERED_TUMORS",
                      "IV стадия не тождественна M1: IVA включает N1M0, IVB — M1. Не переносить на контингент."),
        "Стадия не установлена": ("STAGE_UNKNOWN", "PERCENT_OF_TUMORS", "REGISTERED_TUMORS", None),
        "Диагноз подтвержден морфологически": ("MORPHOLOGY_CONFIRMED", "PERCENT", None, "Знаменатель в источнике не указан на листе."),
        "Летальность на первом году с момента установления диагноза": ("ONE_YEAR_MORTALITY", "PERCENT", None, None),
        "Распространенность": ("PREVALENCE_PER_100K", "PER_100K_POPULATION", None, None),
    }

    def load_epidemiology(self, rows: list[SheetRow]) -> None:
        title = next((str(r.cells.get("A2")) for r in rows if r.row == 2), "")
        ym = re.search(r"в (\d{4}) году", title)
        note = next((str(r.cells.get("A4")) for r in rows if r.row == 4), "")
        sm = re.search(r"Источник:\s*(.+?),\s*(\d{4})\.\s*(Таблица \d+)", note)
        if not ym or not sm:
            raise SeedError("лист «РФ 2024»: не удалось извлечь год показателей или год/таблицу источника")
        year, pub_year, table = int(ym.group(1)), sm.group(2), sm.group(3)
        for r in data_rows(rows):
            f = r.fields
            label = f["Показатель"]
            if r.row >= self.RF_LIMITS_FIRST_ROW:   # блок «Ограничения интерпретации» — уже в reference_notes
                continue
            if label not in self.INDICATORS:
                raise SeedError(f"лист «РФ 2024»: неизвестный показатель {label!r}")
            code, unit, denom, interp = self.INDICATORS[label]
            if self.UNIT_RAW.get(f["Единица"]) != unit:
                raise SeedError(f"{code}: единица {f['Единица']!r} не соответствует ожидаемой {unit}")
            value = f["Значение"]
            if not isinstance(value, (int, float)):
                raise SeedError(f"{code}: нечисловое значение {value!r}")
            raw_id = self.raw_row(r, event_date=str(year))
            page = f["Печатная страница"]
            cur = self.q(
                """INSERT INTO rf_epidemiology (raw_record_id, year, territory, icd10, indicator_code, indicator_label, value, unit_raw,
                                                count_unit, denominator_indicator_code, interpretation_note, print_page, source_table,
                                                source_url, publication_date, load_date, data_kind)
                   VALUES (?, ?, 'RU', 'C61', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OBSERVED')""",
                (raw_id, year, code, label, float(value), f["Единица"], unit, denom, interp, int(page) if page is not None else None,
                 f"{sm.group(1)}, {pub_year}, {table}", f["Источник"], pub_year, self.load_date),
            )
            self.link_sources("rf_epidemiology", str(cur.lastrowid), [f["Источник"]])

    # --- правила справочника -------------------------------------------------------------

    def load_rules(self, rows: list[SheetRow]) -> None:
        for r in data_rows(rows):
            raw_id = self.raw_row(r)
            self.q("INSERT INTO reference_rules (topic, rule, consequence, raw_record_id) VALUES (?, ?, ?, ?)",
                   (r.fields["Тема"], r.fields["Правило"], r.fields["Практическое следствие"], raw_id))

    # --- учебный пример ФЭ -----------------------------------------------------------------

    SECTION_FILL = "FF153A56"
    INPUT_FILL = "FFFFF2CC"

    def load_pe_example(self, ws, ws_values, rows: list[SheetRow]) -> None:
        section, headers = None, {}
        for r in rows:
            if r.row < HEADER_ROW:
                continue  # заголовок/оговорка листа — в reference_notes
            first = ws.cell(r.row, 1)
            if first.fill and first.fill.fill_type and first.fill.fgColor.rgb == self.SECTION_FILL:
                section, headers = str(first.value), {}
            row_cells = {c: v for c, v in r.cells.items()}
            if first.value is None and row_cells:  # строка заголовков стратегий
                headers = {re.sub(r"\d+", "", c): v for c, v in row_cells.items()}
            payload = {"sheet": r.sheet, "row": r.row, "cells": row_cells,
                       "cached_values": {c: clean(ws_values[c].value) for c in row_cells}}
            self.raw(SOURCE_XLSX, r.external_id, payload, r.cell_uri(self.rel_xlsx), publication_date=self.reference_version)
            label = clean(first.value)
            note = clean(ws.cell(r.row, 5).value)
            for coord, v in row_cells.items():
                cell = ws[coord]
                col = re.sub(r"\d+", "", coord)
                is_formula = isinstance(v, str) and v.startswith("=")
                is_input = bool(cell.fill and cell.fill.fill_type and cell.fill.fgColor.rgb == self.INPUT_FILL)
                self.q(
                    """INSERT INTO pe_example_cells (cell, row_num, col_letter, section, row_label, column_header, value_num,
                                                     value_text, formula, cached_value_text, is_editable_input, note)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (coord, r.row, col, section, label if col != "A" else None, headers.get(col) if col in ("B", "C") else None,
                     float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None,
                     v if isinstance(v, str) and not is_formula else None,
                     v if is_formula else None,
                     str(ws_values[coord].value) if is_formula and ws_values[coord].value is not None else None,
                     int(is_input), note if col != "E" else None),
                )
                if isinstance(v, str) and RE_URL.match(v):
                    self.link_sources("pe_example", coord, [v])

        # Сценарий допущений бюджета (все числа условные — ESTIMATED)
        def cell_num(c: str) -> float:
            v = ws[c].value
            if not isinstance(v, (int, float)):
                raise SeedError(f"«Пример ФЭ»!{c}: ожидалось число, найдено {v!r}")
            return float(v)

        self.q(
            """INSERT INTO assumptions (scenario_id, cohort_name, base_patients, base_patients_unit, data_kind, test_rate, mutation_rate,
                                        eligibility_rate, start_rate, price_rub, net_price_rub, launch_year, cycle_retention_json,
                                        extra_json, source_note, updated_at)
               VALUES ('PE_EXAMPLE_BUDGET', 'Учебный пример: потенциально подходящие пациенты', ?, 'PATIENTS', 'ESTIMATED',
                       NULL, NULL, NULL, ?, NULL, NULL, NULL, NULL, ?, ?, ?)""",
            (cell_num("B40"), cell_num("B41"),
             json.dumps({"additional_annual_cost_per_patient_rub": cell_num("B43"), "start_rate_meaning": "доля замещения стратегии A стратегией B",
                         "cells": {"base_patients": "B40", "start_rate": "B41", "additional_annual_cost_per_patient_rub": "B43"}}, ensure_ascii=False),
             "Лист «Пример ФЭ», блок «Влияние на бюджет за один год». Все входные числа условные; популяция задаётся после фильтров "
             "показания, линии, биомаркера и доступности, поэтому test/mutation/eligibility не применяются (NULL).",
             self.load_date),
        )


def _b(v: bool | None) -> int | None:
    return None if v is None else int(v)


# ---------------------------------------------------------------------------
# Миграции и сводка
# ---------------------------------------------------------------------------

def apply_migration(conn: sqlite3.Connection, path: Path = MIGRATION) -> str:
    data = path.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    has_table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'").fetchone()
    if has_table:
        row = conn.execute("SELECT sha256 FROM schema_migrations WHERE version = 1").fetchone()
        if row:
            if row[0] != sha:
                raise SeedError(f"схема БД ({row[0][:12]}…) не совпадает с {path.name} ({sha[:12]}…): пересоздайте БД (--reset)")
            return "already"
    conn.executescript(data.decode("utf-8"))
    conn.execute(
        "INSERT INTO schema_migrations (version, name, sha256, applied_at, applied_by) VALUES (1, ?, ?, ?, 'radar-ingest')",
        (path.name, sha, datetime.now(timezone.utc).isoformat(timespec="seconds")),
    )
    conn.commit()
    return "applied"


TABLES = [
    "snapshots", "raw_records", "sources", "entity_sources", "molecules", "cohort_nodes", "trials", "trial_endpoints",
    "trial_molecules", "events", "rf_context", "rf_registrations", "rf_registration_molecules", "rf_epidemiology",
    "endpoint_definitions", "reference_rules", "reference_notes", "pe_example_cells", "assumptions",
]


def invariant_checks(conn: sqlite3.Connection) -> list[tuple[str, bool, str]]:
    """Проверки методологических запретов на загруженных данных."""
    one = lambda sql, *p: conn.execute(sql, p).fetchone()
    checks = []

    def epi(code):
        return one("SELECT value, count_unit FROM rf_epidemiology WHERE year = 2024 AND indicator_code = ?", code)

    np, rt, ce = epi("NEW_PATIENTS_REGISTERED"), epi("REGISTERED_TUMORS"), epi("CONTINGENT_EOY")
    checks.append(("59 405 — пациенты, 65 200 — ЗНО (разные единицы)",
                   bool(np and rt and np == (59405.0, "PATIENTS") and rt == (65200.0, "TUMORS")), f"{np} / {rt}"))
    checks.append(("343 636 — контингент (пациенты), не OS", bool(ce and ce == (343636.0, "PATIENTS")), f"{ce}"))
    share = one("SELECT value, denominator_indicator_code, interpretation_note FROM rf_epidemiology WHERE indicator_code = 'SHARE_CONTINGENT_5Y_PLUS'")
    c5 = epi("CONTINGENT_5Y_PLUS")
    ok = bool(share and c5 and ce and abs(c5[0] / ce[0] * 100 - share[0]) < 0.1 and "НЕ является" in (share[2] or ""))
    checks.append(("доля ≥5 лет = 173 019 / 343 636 и помечена «не OS»", ok, f"{share[0] if share else None}%"))
    stages = one("SELECT SUM(value), COUNT(*) FROM rf_epidemiology WHERE indicator_code LIKE 'STAGE_%' AND denominator_indicator_code = 'REGISTERED_TUMORS'")
    checks.append(("доли стадий считаются от ЗНО и дают 100%", bool(stages and abs(stages[0] - 100) < 0.05 and stages[1] == 5), f"{stages}"))
    iv = one("SELECT interpretation_note FROM rf_epidemiology WHERE indicator_code = 'STAGE_IV'")
    checks.append(("IV стадия помечена: IVA=N1M0 ≠ IVB=M1", bool(iv and "IVA" in iv[0] and "IVB" in iv[0]), ""))
    bad = one("""SELECT COUNT(*) FROM trial_endpoints WHERE status IN ('NOT_EXTRACTED','NOT_APPLICABLE')
                 AND (value IS NOT NULL OR median_experimental IS NOT NULL OR median_control IS NOT NULL)""")[0]
    checks.append(("NOT_EXTRACTED без чисел (нет подстановки 0)", bad == 0, f"нарушений: {bad}"))
    zero = one("SELECT COUNT(*) FROM trial_endpoints WHERE value = 0 OR median_experimental = 0 OR median_control = 0")[0]
    checks.append(("ни одного нулевого значения метрик", zero == 0, f"нулей: {zero}"))
    kinds = one("SELECT COUNT(DISTINCT progression_kind) FROM trial_endpoints WHERE endpoint_code = 'PFS'")[0]
    nokind = one("SELECT COUNT(*) FROM trial_endpoints WHERE endpoint_code = 'PFS' AND progression_kind IS NULL")[0]
    checks.append(("тип прогрессирования (rPFS/MFS/…) задан у каждой PFS", nokind == 0, f"типов: {kinds}"))
    flag = one("SELECT COUNT(*) FROM trials WHERE comparability_note IS NULL OR trim(comparability_note) = ''")[0]
    checks.append(("у каждого КИ есть флаг ограничений сопоставимости", flag == 0, ""))
    dates = one("SELECT COUNT(*) FROM raw_records WHERE load_date IS NULL OR source_url IS NULL")[0]
    checks.append(("у каждой сырой записи load_date и source_url", dates == 0, ""))
    return checks


def print_summary(conn: sqlite3.Connection, seeder: Seeder, db_path: Path) -> bool:
    print(f"\nБД: {db_path}")
    print(f"Срез: {seeder.snapshot_id}  (справочник v{seeder.reference_version}, sha256 {seeder.sha[:16]}…)")
    print(f"load_date: {seeder.load_date}\n")
    print(f"{'Таблица':<28}{'Записей':>8}")
    print("-" * 36)
    for t in TABLES:
        print(f"{t:<28}{conn.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]:>8}")

    print("\nСырые записи по листам:")
    for ext, n in conn.execute(
        "SELECT CASE WHEN source = ? THEN substr(external_id, 1, instr(external_id, '!') - 1) ELSE source END AS s, COUNT(*) "
        "FROM raw_records GROUP BY s ORDER BY s", (SOURCE_XLSX,)):
        print(f"  {ext:<26}{n:>6}")

    print("\nСтатусы конечных точек (35 КИ × 5 точек):")
    statuses = ["AVAILABLE", "AVAILABLE_WITH_NOT_REACHED", "NOT_EXTRACTED", "NO_SIGNIFICANT_DIFFERENCE_WITH_MISSING_ESTIMATE"]
    short = ["AVAIL", "AVAIL_NR", "NOT_EXTR", "NO_SIG_DIFF"]
    print(f"  {'':<9}" + "".join(f"{s:>12}" for s in short))
    for code in ["PFS", "OS", "ORR", "PR_RATE", "SAFETY"]:
        counts = dict(conn.execute("SELECT status, COUNT(*) FROM trial_endpoints WHERE endpoint_code = ? GROUP BY status", (code,)).fetchall())
        print(f"  {code:<9}" + "".join(f"{counts.get(s, 0):>12}" for s in statuses))
    parsed = conn.execute("""SELECT SUM(value IS NOT NULL), SUM(median_experimental IS NOT NULL OR median_control IS NOT NULL)
                             FROM trial_endpoints WHERE endpoint_code IN ('PFS','OS')""").fetchone()
    print(f"  Детерминированно извлечено из 70 PFS/OS: HR — {parsed[0]}, медианы — {parsed[1]}; остальное хранится цитатой")

    print("\nТипы точек прогрессирования:")
    for k, n in conn.execute("SELECT progression_kind, COUNT(*) FROM trial_endpoints WHERE endpoint_code='PFS' GROUP BY 1 ORDER BY 2 DESC"):
        print(f"  {k:<32}{n:>4}")
    print("\nКИ по узлам когорт:")
    for node, st, n in conn.execute("SELECT coalesce(cohort_node_id, '—'), cohort_status, COUNT(*) FROM trials GROUP BY 1, 2 ORDER BY 3 DESC"):
        print(f"  {node:<12}{st:<12}{n:>4}")

    print("\nМетодологические проверки:")
    all_ok = True
    for name, ok, detail in invariant_checks(conn):
        all_ok &= ok
        print(f"  [{'OK ' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))

    if seeder.warnings:
        print(f"\nПредупреждения импорта ({len(seeder.warnings)}) — требуют ручной сверки, данные не изменены:")
        for w in seeder.warnings:
            print(f"  • {w}")
    return all_ok


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Импорт эталонного справочника РПЖ в SQLite")
    ap.add_argument("--xlsx", type=Path, default=DEFAULT_XLSX)
    ap.add_argument("--pathway", type=Path, default=DEFAULT_PATHWAY)
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--reset", action="store_true", help="удалить файл БД и создать заново")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    for p in (args.xlsx, args.pathway, MIGRATION):
        if not p.exists():
            print(f"ошибка: не найден {p}", file=sys.stderr)
            return 2
    args.db.parent.mkdir(parents=True, exist_ok=True)
    if args.reset and args.db.exists():
        args.db.unlink()

    conn = sqlite3.connect(args.db)
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        migration = apply_migration(conn)
        seeder = Seeder(conn, args.xlsx, args.pathway, datetime.now(timezone.utc).isoformat(timespec="seconds"))
        with conn:  # одна транзакция: либо всё, либо ничего
            purged = seeder.purge_previous_reference()
            seeder.run()
            fk = conn.execute("PRAGMA foreign_key_check").fetchall()
            if fk:
                raise SeedError(f"нарушены внешние ключи: {fk[:5]}")
        if not args.quiet:
            print(f"Миграция 001: {'применена' if migration == 'applied' else 'уже применена'}; "
                  f"заменено прежних эталонных срезов: {purged}")
            ok = print_summary(conn, seeder, args.db)
        else:
            ok = all(c[1] for c in invariant_checks(conn))
        return 0 if ok else 1
    except (SeedError, sqlite3.DatabaseError) as e:
        print(f"ошибка импорта: {e}", file=sys.stderr)
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
