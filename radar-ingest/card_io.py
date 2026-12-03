"""Карточка препарата в формате «Изварино Фарма»: импорт из Excel, пересчёт ядром, обогащение радаром, экспорт.

Формат — образец заказчика «Карточка препарата Пример.xlsx» (17 пунктов: механизм,
конкуренты, производство, воронка пациентов, цена, каналы, продажи, жизненный цикл,
заключение). Расчётные пункты 10, 12, 15, 16 пересчитывает ``radar-core card``;
в выгружаемой книге они — живые формулы, текстовые пункты остаются текстом.

    python radar-ingest/card_io.py --import "Карточка препарата Пример.xlsx"          # проверить карточку
    python radar-ingest/card_io.py --import карточка.xlsx --out карточка_радар.xlsx   # + обогатить радаром и выгрузить
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

sys.path.insert(0, str(Path(__file__).resolve().parent))
import core_client  # noqa: E402

INPUT_FILL = PatternFill("solid", fgColor="FFF2CC")
HEAD_FILL = PatternFill("solid", fgColor="DDEBF7")
BOLD = Font(bold=True)
WRAP = Alignment(wrap_text=True, vertical="top")
DEFAULT_MIN_PEAK = 300_000_000.0  # допущение: порог пиковых продаж (уточнить у заказчика)


# ---------------------------------------------------------------------------
# Разбор значений карточки
# ---------------------------------------------------------------------------

def _num(text: Any) -> float | None:
    if isinstance(text, (int, float)):
        return float(text)
    if not isinstance(text, str):
        return None
    m = re.search(r"-?\d[\d\s ]*(?:[.,]\d+)?", text)
    if not m:
        return None
    return float(re.sub(r"[\s ]", "", m.group(0)).replace(",", "."))


def _pct(text: Any) -> float | None:
    v = _num(text)
    if v is None:
        return None
    return v / 100 if (isinstance(text, str) and "%" in text) or v > 1 else v


def _row_value(ws, row: int) -> Any:
    for col in ("C", "D", "E", "F"):
        v = ws[f"{col}{row}"].value
        if v not in (None, ""):
            return v
    return None


def read_card(path: str | Path) -> dict[str, Any]:
    """Карточка заказчика → входы расчёта, тексты пунктов и указанные итоги."""
    wb = load_workbook(path, data_only=True)
    ws = wb.worksheets[0]
    items: dict[str, Any] = {}
    labels: dict[str, str] = {}
    header: list[str] = []
    for row in range(1, ws.max_row + 1):
        label = ws[f"B{row}"].value
        if not isinstance(label, str):
            continue
        m = re.match(r"\s*(\d+[а-яa-z]?)[).]\s*(.*)", label)
        if m:
            key = m.group(1)
            labels[key] = m.group(2).strip()
            items[key] = _row_value(ws, row)
            if key == "17" and items[key] is None:  # заключение — в следующей строке
                items[key] = ws[f"B{row + 1}"].value
        elif row <= 4:
            header.append(label.strip())
    wb.close()
    title = header[1] if len(header) > 1 else Path(path).stem
    inn_m = re.search(r"\(([^)]+)\)", title)
    nos = re.search(r"Нозология:\s*([^|]+)", " ".join(header))
    launch = re.search(r"Старт продаж[^:]*:\s*(\d{4})", " ".join(header))
    patent = re.search(r"Патент до\s*(\d{4})", " ".join(header))
    ranges = [float(x.replace(",", ".")) for x in re.findall(r"\d+(?:[.,]\d+)?", str(items.get("15") or ""))]
    channels = [(n.strip(), float(p.replace(",", ".")) / 100)
                for n, p in re.findall(r"([^:;]+):\s*(\d+(?:[.,]\d+)?)\s*%", str(items.get("14в") or ""))]
    lc = str(items.get("16") or "")
    ramp = re.search(r"[Вв]ывод\s*(\d+)", lc)
    plateau = re.search(r"плато\s*(\d+)", lc)
    decline = re.search(r"снижение\D*(\d+(?:[.,]\d+)?)\s*%", lc)
    card_input = {
        "molecule": (inn_m.group(1) if inn_m else title).strip().lower(),
        "nosology": nos.group(1).strip() if nos else "",
        "launch_year_rf": int(launch.group(1)) if launch else None,
        "patent_expiry_year": int(patent.group(1)) if patent else None,
        "pool_patients": _num(items.get("7")),
        "share": _pct(items.get("9")),
        "packs_per_patient_year": _num(items.get("11")),
        "price_rub": _num(items.get("13")),
        "scenarios": [],
        "channels": channels,
        "ramp_years": int(ramp.group(1)) if ramp else 4,
        "plateau_years": int(plateau.group(1)) if plateau else 5,
        "decline_rate": float(decline.group(1).replace(",", ".")) / 100 if decline else 0.06,
        "horizon_years": None,
        "min_peak_sales_rub": DEFAULT_MIN_PEAK,
        "stated": {
            "our_patients_peak": _num(items.get("10")),
            "packs_peak": _num(items.get("12")),
            "peak_sales_mln_rub": ranges[:3] if len(ranges) >= 3 else None,
        },
    }
    missing = [k for k in ("pool_patients", "share", "packs_per_patient_year", "price_rub") if card_input[k] is None]
    texts = {k: v for k, v in items.items() if k in {"1", "2", "3", "4", "5", "6", "8", "14а", "14б", "17"}}
    return {"title": title, "card_input": card_input, "texts": texts, "labels": labels,
            "missing_inputs": missing, "source_file": str(path)}


# ---------------------------------------------------------------------------
# Обогащение радаром
# ---------------------------------------------------------------------------

def radar_facts(db: Path | str, inn: str, nosology_terms: list[str]) -> dict[str, Any]:
    """Что радар знает о молекуле и её конкурентах (с источниками)."""
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    mol = conn.execute("SELECT * FROM molecules WHERE lower(inn) = lower(?) OR synonyms_json LIKE ?",
                       (inn, f'%"{inn}"%')).fetchone()
    facts: dict[str, Any] = {"molecule_found": bool(mol), "trials": [], "competitors": [], "events": []}
    if mol:
        facts["canonical_id"] = mol["canonical_id"]
        facts["modality"] = mol["modality"]
        facts["dev_codes"] = json.loads(mol["dev_codes_json"])
        facts["trials"] = [dict(r) for r in conn.execute(
            "SELECT registry_id, acronym, title, phase, overall_status, sponsor, n_enrolled, countries_json, source_url, why_stopped "
            "FROM trials WHERE canonical_molecule_id = ? ORDER BY phase DESC, registry_id", (mol["canonical_id"],))]
        facts["events"] = [dict(r) for r in conn.execute(
            "SELECT e.event_type, e.event_date, e.reason, e.source_url FROM events e LEFT JOIN trials t ON t.id = e.trial_id "
            "WHERE e.canonical_molecule_id = ? OR t.canonical_molecule_id = ? ORDER BY e.event_date DESC LIMIT 10",
            (mol["canonical_id"], mol["canonical_id"]))]
    if nosology_terms:
        cond = " OR ".join(["lower(t.population) LIKE ?"] * len(nosology_terms))
        rows = conn.execute(
            f"SELECT m.inn, m.modality, MAX(t.phase) AS phase, COUNT(*) AS n, GROUP_CONCAT(DISTINCT t.sponsor) AS sponsors, MIN(t.source_url) AS url "
            f"FROM trials t JOIN molecules m ON m.canonical_id = t.canonical_molecule_id WHERE ({cond}) "
            f"AND lower(m.inn) <> lower(?) AND t.phase IN ('PHASE2','PHASE2_3','PHASE3','PHASE4') GROUP BY m.canonical_id ORDER BY phase DESC, n DESC LIMIT 12",
            [f"%{t.lower()}%" for t in nosology_terms] + [inn]).fetchall()
        facts["competitors"] = [dict(r) for r in rows]
    conn.close()
    return facts


# ---------------------------------------------------------------------------
# Выгрузка карточки
# ---------------------------------------------------------------------------

def write_card(path: str | Path, card: dict[str, Any], report: dict[str, Any], facts: dict[str, Any] | None = None) -> Path:
    ci, texts = card["card_input"], card.get("texts", {})
    wb = Workbook()
    ws = wb.active
    ws.title = "Карточка препарата"
    for col, w in zip("ABCDE", (2, 46, 30, 30, 22)):
        ws.column_dimensions[col].width = w

    def section(row: int, text: str) -> None:
        ws[f"B{row}"] = text
        ws[f"B{row}"].font = BOLD
        ws[f"B{row}"].fill = HEAD_FILL
        ws.merge_cells(f"B{row}:E{row}")

    def text_row(row: int, label: str, value: Any) -> None:
        ws[f"B{row}"] = label
        ws[f"C{row}"] = value if value not in (None, "") else "нет данных"
        ws.merge_cells(f"C{row}:E{row}")
        ws[f"C{row}"].alignment = WRAP

    ws["B1"] = "КАРТОЧКА ПРЕПАРАТА"
    ws["B1"].font = Font(bold=True, size=14)
    ws["B2"] = card.get("title") or ci["molecule"]
    ws["B2"].font = Font(bold=True, size=12)
    ws["B3"] = f"Нозология: {ci['nosology']}   |   Старт продаж в РФ: {ci.get('launch_year_rf') or 'нет данных'}"
    ws["B4"] = f"Патент до {ci['patent_expiry_year']} г" if ci.get("patent_expiry_year") else "Патент: нет данных"
    for r in (2, 3, 4):
        ws.merge_cells(f"B{r}:E{r}")

    comp_text = texts.get("3")
    if facts and facts.get("competitors"):
        radar_comp = ", ".join(f"{c['inn']} ({c['phase']})" for c in facts["competitors"][:6])
        comp_text = f"{comp_text or ''}\nРадар (КИ II–III фазы в нозологии): {radar_comp}".strip()
    section(5, "1–3. Механизм, эффективность, конкуренты")
    text_row(6, "1) Преимущество МоД", texts.get("1"))
    text_row(7, "2) Преимущество эффективности", texts.get("2"))
    text_row(8, "3) Конкуренты / разработчики", comp_text)
    section(9, "4–6. Особенности производства в России")
    text_row(10, "4) Доступность субстанции", texts.get("4"))
    text_row(11, "5) Особенности формуляции", texts.get("5"))
    text_row(12, "6) Особенности производства", texts.get("6"))

    section(14, "7–12. Воронка пациентов (РФ)")
    rows = [
        (15, "7) Пул пациентов нозологии (молекула), пик", ci["pool_patients"], '0" чел."', True),
        (16, "8) Расчетное конкурентное окружение", texts.get("8"), None, True),
        (17, "9) Доля нашего лиценз. дженерика (пик, базовый)", ci["share"], "0%", True),
        (18, "10) Наши пациенты на пике (базовый)", "=E15*E17", '0" чел."', False),
        (19, "11) Упаковок на пациента в год", ci["packs_per_patient_year"], "0", True),
        (20, "12) Упаковок в год на пике (базовый)", "=E18*E19", '0" уп."', False),
    ]
    for r, label, value, fmt, is_input in rows:
        ws[f"B{r}"] = label
        ws.merge_cells(f"B{r}:C{r}")
        ws[f"E{r}"] = value if value is not None else "нет данных"
        if fmt:
            ws[f"E{r}"].number_format = fmt
        if is_input and r != 16:
            ws[f"E{r}"].fill = INPUT_FILL

    section(21, "13–16. Цена, статусы, каналы, продажи, жизненный цикл")
    ws["B22"], ws["D22"] = "13) Справедливая цена (дженерик), RUB/уп.", ci["price_rub"]
    ws["D22"].number_format = '#,##0" RUB"'
    ws["D22"].fill = INPUT_FILL
    ws["B23"], ws["D23"] = "14а) Орфанный перечень", texts.get("14а") or "нет данных"
    ws["B24"], ws["D24"] = "14б) ЖНВЛП", texts.get("14б") or "нет данных"
    ws["B25"], ws["D25"] = "14в) Каналы закупок", "; ".join(f"{n}: {s:.0%}" for n, s in ci.get("channels", [])) or "нет данных"
    ws["B26"] = "15) Диапазон пиковых продаж, млн RUB"
    ws["D26"] = ("=TEXT(Сценарии!F2/1000000,\"0\")&\" – \"&TEXT(Сценарии!F3/1000000,\"0\")&\" – \"&TEXT(Сценарии!F4/1000000,\"0\")"
                 "&\" (пессим./базовый/оптим.)\"")
    ws["B27"] = "16) Жизненный цикл"
    ws["D27"] = f"Вывод {ci['ramp_years']} г. → плато {ci['plateau_years']} г. → снижение ~{ci['decline_rate']:.0%}/год"
    for r in range(22, 28):
        ws.merge_cells(f"B{r}:C{r}")
        ws.merge_cells(f"D{r}:E{r}")
    section(28, "17. Итоговое заключение")
    rec = {"LICENSE": "включить в работу (лицензия / производство)", "WATCH": "не включать сейчас, наблюдать",
           "DEPRIORITIZE": "не включать в разработку"}.get(report["decision"], report["decision"])
    ws["B29"] = (f"Радар: {rec} — {report['decision_reason']}."
                 + (f"\nЗаключение карточки заказчика: {texts['17']}" if texts.get("17") else ""))
    ws["B29"].alignment = WRAP
    ws.merge_cells("B29:E29")
    ws.row_dimensions[29].height = 60

    # Сценарии: базовый связан с карточкой формулами; пессим./оптим. — свои входы.
    sc = wb.create_sheet("Сценарии")
    sc.append(["Сценарий", "Пул пациентов", "Доля", "Упаковок на пациента", "Цена, ₽", "Пиковые продажи, ₽"])
    by = {s["name"]: s for s in report["scenarios"]}
    for i, name in enumerate(["PESSIMISTIC", "BASE", "OPTIMISTIC"], start=2):
        if name == "BASE":
            sc.append([name, "='Карточка препарата'!E15", "='Карточка препарата'!E17", "='Карточка препарата'!E19",
                       "='Карточка препарата'!D22", f"=B{i}*C{i}*D{i}*E{i}"])
        else:
            s = by.get(name)
            stated = (ci.get("stated") or {}).get("peak_sales_mln_rub")
            if s:
                sc.append([name, s["pool_patients"], s["share"], s["packs_per_year"] / max(s["our_patients"], 1e-9), s["price_rub"], f"=B{i}*C{i}*D{i}*E{i}"])
            elif stated:
                # Входов сценария в карточке нет: показываем указанное значение как ввод (жёлтый), а не выдуманные доли.
                v = stated[0] if name == "PESSIMISTIC" else stated[2]
                sc.append([name, None, None, None, None, v * 1e6])
                sc[f"F{i}"].fill = INPUT_FILL
            else:
                sc.append([name, None, None, None, None, None])
        for col in "BCDE":
            if name != "BASE":
                sc[f"{col}{i}"].fill = INPUT_FILL
        sc[f"C{i}"].number_format = "0%"
        sc[f"F{i}"].number_format = "#,##0"
    sc.append([])
    sc.append(["Пессимистичный и оптимистичный сценарии без входов в исходной карточке перенесены как указанные числа; "
               "заполните доли/пул — продажи пересчитаются формулой."])
    for col, w in zip("ABCDEF", (14, 14, 8, 20, 14, 22)):
        sc.column_dimensions[col].width = w

    # Жизненный цикл — формулы от пиковых продаж базового сценария.
    lc = wb.create_sheet("Жизненный цикл")
    lc.append(["Параметр", "Значение"])
    lc.append(["Лет вывода", ci["ramp_years"]])
    lc.append(["Лет плато", ci["plateau_years"]])
    lc.append(["Снижение в год", ci["decline_rate"]])
    lc.append(["Год старта продаж", ci.get("launch_year_rf")])
    for r in range(2, 6):
        lc[f"B{r}"].fill = INPUT_FILL
    lc["B4"].number_format = "0%"
    lc.append([])
    lc.append(["Год продаж", "Календарный год", "Продажи, ₽"])
    start = lc.max_row + 1
    for i, y in enumerate(report["lifecycle"], start=1):
        r = start + i - 1
        prev = f"C{r - 1}" if i > 1 else "0"
        lc.append([i, f"=IF(ISNUMBER($B$5),$B$5+A{r}-1,\"\")",
                   f"=IF(A{r}<=$B$2,Сценарии!$F$3*A{r}/$B$2,IF(A{r}<=$B$2+$B$3,Сценарии!$F$3,{prev}*(1-$B$4)))"])
        lc[f"C{r}"].number_format = "#,##0"
    lc.append(["Итого за жизненный цикл", None, f"=SUM(C{start}:C{lc.max_row})"])
    lc[f"C{lc.max_row}"].number_format = "#,##0"
    for col, w in zip("ABC", (24, 16, 20)):
        lc.column_dimensions[col].width = w

    ch = wb.create_sheet("Каналы")
    ch.append(["Канал закупок", "Доля", "Пиковые продажи, ₽"])
    for n, s in ci.get("channels", []):
        r = ch.max_row + 1
        ch.append([n, s, f"=B{r}*Сценарии!$F$3"])
        ch[f"B{r}"].fill = INPUT_FILL
        ch[f"B{r}"].number_format = "0%"
        ch[f"C{r}"].number_format = "#,##0"
    ch.append(["Итого", f"=SUM(B2:B{ch.max_row})", f"=SUM(C2:C{ch.max_row})"])
    ch.column_dimensions["A"].width = 26

    chk = wb.create_sheet("Проверки")
    chk.append(["Статус", "Пункт", "Результат проверки (radar-core card)"])
    for c in report["checks"]:
        chk.append([c["status"], c["item"], c["message"]])
    chk.column_dimensions["B"].width = 28
    chk.column_dimensions["C"].width = 110

    if facts is not None:
        rd = wb.create_sheet("Радар")
        rd.append(["Что радар нашёл о молекуле (OBSERVED, со ссылками)"])
        rd["A1"].font = BOLD
        if not facts.get("molecule_found"):
            rd.append(["Молекула не найдена в срезах радара"])
        rd.append(["КИ", "Фаза", "Статус", "Спонсор", "N", "Страны", "Ссылка"])
        for t in facts.get("trials", []):
            rd.append([t["acronym"] or t["registry_id"], t["phase"], t["overall_status"], t["sponsor"], t["n_enrolled"],
                       ", ".join(json.loads(t["countries_json"] or "[]")[:6]), t["source_url"]])
        rd.append([])
        rd.append(["Конкуренты в нозологии (КИ II–III фазы в базе радара)"])
        rd.append(["МНН", "Модальность", "Макс. фаза", "КИ", "Спонсоры", "", "Ссылка"])
        for c in facts.get("competitors", []):
            rd.append([c["inn"], c["modality"], c["phase"], c["n"], (c["sponsors"] or "")[:80], "", c["url"]])
        for col, w in zip("ABCDEFG", (28, 16, 14, 30, 8, 30, 50)):
            rd.column_dimensions[col].width = w

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def process_card(src: str | Path, out: str | Path | None = None, db: Path | str = core_client.DEFAULT_DB,
                 nosology_terms: list[str] | None = None) -> dict[str, Any]:
    """Импорт → пересчёт ядром → обогащение радаром → выгрузка. Возвращает всё для интерфейса."""
    card = read_card(src)
    if card["missing_inputs"]:
        raise ValueError(f"в карточке не найдены входы: {', '.join(card['missing_inputs'])}")
    report = core_client.card(card["card_input"])
    terms = nosology_terms or _nosology_terms(card["card_input"]["nosology"])
    facts = radar_facts(db, card["card_input"]["molecule"], terms) if Path(db).exists() else None
    result = {"card": card, "report": report, "facts": facts}
    if out:
        result["out"] = str(write_card(out, card, report, facts))
    return result


NOSOLOGY_TERMS = {
    "лёгочная артериальная гипертензия": ["pulmonary arterial hypertension", "pulmonary hypertension"],
    "легочная артериальная гипертензия": ["pulmonary arterial hypertension", "pulmonary hypertension"],
    "рак предстательной железы": ["prostate"],
}


def _nosology_terms(nosology: str) -> list[str]:
    key = nosology.strip().lower()
    for k, v in NOSOLOGY_TERMS.items():
        if k in key:
            return v
    return [key] if key else []


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Карточка препарата: проверка, обогащение радаром, выгрузка .xlsx")
    ap.add_argument("--import", dest="src", type=Path, required=True)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--db", type=Path, default=core_client.DEFAULT_DB)
    args = ap.parse_args(argv)
    res = process_card(args.src, args.out, args.db)
    rep = res["report"]
    print(f"{rep['molecule']} — {rep['nosology']}")
    for s in rep["scenarios"]:
        print(f"  {s['name']:<12} пациентов {s['our_patients']:.1f} · упаковок {s['packs_per_year']:.0f} · пик {s['peak_sales_rub'] / 1e6:.1f} млн ₽")
    for c in rep["checks"]:
        print(f"  [{c['status']}] {c['item']}: {c['message']}")
    print(f"  → {rep['decision']}: {rep['decision_reason']}")
    if res.get("facts"):
        f = res["facts"]
        print(f"  радар: КИ молекулы {len(f['trials'])}, конкурентов в нозологии {len(f['competitors'])}")
    if res.get("out"):
        print(res["out"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
