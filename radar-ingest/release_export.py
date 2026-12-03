"""Выгрузки выпуска: ``.md`` (выпуск и досье), ``.json`` и редактируемая модель ``.xlsx``.

Модель Excel — **живые формулы**, а не значения: ячейки ввода (жёлтые) на листе
«Допущения», помесячная матрица когорт × циклов на листе «Когорты», итоги по годам,
два контура (бюджет плательщика и выручка компании), LTV, CER/ICER и пороги
чувствительности. ``reconcile()`` пересчитывает книгу в LibreOffice (headless) и
сверяет итоги с ``radar-core simulate`` до 1 ₽.

    python radar-ingest/release_export.py --scenario PARP_MCRPC_BASE        # модель + сверка
    python radar-ingest/cli.py export --from 2026-11-02 --to 2026-12-02      # выпуск + досье + модели
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

sys.path.insert(0, str(Path(__file__).resolve().parent))
import core_client  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
EXPORTS = core_client.radar_db.DATA_DIR / "exports"
INPUT_FILL = PatternFill("solid", fgColor="FFF2CC")
HEAD_FONT = Font(bold=True)
RU_DECISION = {"DEVELOP": "Собственная разработка", "LICENSE": "Лицензирование", "MANUFACTURE": "Производство",
               "WATCH": "Наблюдать", "WAIT": "Ждать", "DEPRIORITIZE": "Снизить приоритет"}
RU_EVENT = {"NEW_PROTOCOL": "новый протокол", "RECRUITMENT_START": "старт набора", "FIRST_IN_HUMAN_DATA": "первые данные у людей",
            "PHASE2_TARGET_POPULATION_START": "КИ в целевой когорте", "INTERIM_RESULTS": "промежуточные результаты",
            "FINAL_RESULTS": "итоговые результаты", "TRIAL_TERMINATED": "КИ прекращено", "TRIAL_SUSPENDED": "КИ приостановлено",
            "TRIAL_WITHDRAWN": "КИ отозвано", "APPROVAL": "одобрение", "NEW_INDICATION": "новое показание",
            "STATUS_CHANGE": "обновление записи"}


# ---------------------------------------------------------------------------
# Модель Excel
# ---------------------------------------------------------------------------

def _scenario(conn: sqlite3.Connection, scenario_id: str) -> dict[str, Any]:
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM assumptions WHERE scenario_id = ? LIMIT 1", (scenario_id,)).fetchone()
    if row is None:
        raise SystemExit(f"сценарий {scenario_id} не найден")
    s = dict(row)
    s["extra"] = json.loads(s.get("extra_json") or "{}")
    s["retention"] = json.loads(s["cycle_retention_json"]) if s.get("cycle_retention_json") else None
    return s


def build_model(conn: sqlite3.Connection, scenario_id: str, path: Path) -> Path:
    s = _scenario(conn, scenario_id)
    ex = s["extra"]
    horizon = int(ex.get("horizon_years") or 10)
    plan_start = int(ex.get("plan_start_year") or s["launch_year"])
    max_cycles = len(s["retention"]) if s["retention"] else int(ex.get("max_cycles") or 36)
    months = horizon * 12

    wb = Workbook()
    a = wb.active
    a.title = "Допущения"
    a.column_dimensions["A"].width = 52
    a.column_dimensions["B"].width = 18
    a.column_dimensions["C"].width = 90
    a.append(["Сценарий", scenario_id, s["cohort_name"]])
    a.append(["Жёлтые ячейки — ввод. Остальные листы считаются формулами. Пустая доля = шаг воронки не применяется (1, не 0).", None, None])
    inputs = [
        ("base_patients", "База когорты, пациентов (не ЗНО)", s["base_patients"], f"{s['data_kind']}"),
        ("test_rate", "Доля протестированных", s["test_rate"], "ESTIMATED"),
        ("mutation_rate", "Доля с нужным вариантом среди протестированных", s["mutation_rate"], "ESTIMATED"),
        ("eligibility_rate", "Доля подходящих (стадия, линия, критерии)", s["eligibility_rate"], "ESTIMATED"),
        ("start_rate", "Доступ к терапии (доля начинающих лечение)", s["start_rate"], "ESTIMATED"),
        ("share", "Доля назначений продукта компании", ex.get("share"), "ESTIMATED"),
        ("price_rub", "Цена за цикл (месяц) для плательщика, ₽", s["price_rub"], "ESTIMATED"),
        ("net_price_rub", "Чистая цена компании за цикл, ₽ (пусто = цена плательщика)", s["net_price_rub"], "ESTIMATED"),
        ("oms_tariff", "Тариф ОМС/ВМП за цикл, ₽ (контур плательщика)", ex.get("oms_tariff_per_cycle_rub") or 0, "ESTIMATED"),
        ("launch_year", "Год запуска", s["launch_year"], "ESTIMATED"),
        ("plan_start", "Первый год окна планирования", plan_start, "ESTIMATED"),
        ("horizon", "Горизонт, лет (структура листов рассчитана на это значение)", horizon, "ESTIMATED"),
        ("growth", "Ежегодный прирост базы", ex.get("base_growth_rate") or 0, "ESTIMATED"),
        ("median", "Медиана длительности терапии, мес. (если нет таблицы удержания)", ex.get("median_duration_months"), "ESTIMATED"),
        ("wtp", "Порог готовности платить (3 × ВВП на душу), ₽", ex.get("wtp_threshold_rub"), "ESTIMATED"),
        ("min_revenue", "Минимальная выручка компании за окно для «зелёной» рекомендации, ₽", ex.get("min_revenue_rub"), "ESTIMATED"),
        ("viable", "Рекомендация при достаточной выручке", ex.get("viable_decision") or "LICENSE", "ESTIMATED"),
    ]
    ref: dict[str, str] = {}
    a.append(["Параметр", "Значение", "Статус / источник"])
    for c in a[3]:
        c.font = HEAD_FONT
    for key, label, value, kind in inputs:
        a.append([label, value, kind])
        r = a.max_row
        ref[key] = f"Допущения!$B${r}"
        a[f"B{r}"].fill = INPUT_FILL
    a.append([])
    a.append(["Источник допущений", None, s["source_note"]])
    a[f"C{a.max_row}"].alignment = Alignment(wrap_text=True, vertical="top")
    # Эффективные доли воронки: пусто → 1.
    eff = {k: f"IF(ISNUMBER({ref[k]}),{ref[k]},1)" for k in ("test_rate", "mutation_rate", "eligibility_rate", "start_rate")}
    net = f"IF(ISNUMBER({ref['net_price_rub']}),{ref['net_price_rub']},{ref['price_rub']})"

    # Удержание по циклам.
    u = wb.create_sheet("Удержание")
    u.append(["Цикл k (месяц терапии)"] + list(range(max_cycles)))
    u.append(["Доля продолжающих"] + [None] * max_cycles)
    for k in range(max_cycles):
        cell = u.cell(row=2, column=k + 2)
        if s["retention"]:
            cell.value = s["retention"][k]
            cell.fill = INPUT_FILL
        else:
            cell.value = f"=0.5^({get_column_letter(k + 2)}$1/{ref['median']})"
    ret_first, ret_last = "Удержание!$B$2", f"Удержание!${get_column_letter(max_cycles + 1)}$2"

    # Когорты: строка — месяц старта, столбец — цикл.
    k_sheet = wb.create_sheet("Когорты")
    k_sheet.append(["Месяц старта (от начала окна)", "Год", "Старты в месяц"] + [f"k={k}" for k in range(max_cycles)])
    for m in range(months):
        r = m + 2
        k_sheet.cell(row=r, column=1, value=m)
        k_sheet.cell(row=r, column=2, value=f"={ref['plan_start']}+INT(A{r}/12)")
        k_sheet.cell(row=r, column=3, value=(
            f"=IF(B{r}>={ref['launch_year']},{ref['base_patients']}*(1+{ref['growth']})^(B{r}-{ref['plan_start']})"
            f"*{eff['test_rate']}*{eff['mutation_rate']}*{eff['eligibility_rate']}*{eff['start_rate']}*{ref['share']}/12,0)"))
        for k in range(max_cycles):
            col = get_column_letter(k + 4)
            k_sheet.cell(row=r, column=k + 4, value=f"=$C{r}*Удержание!{get_column_letter(k + 2)}$2")
    first_col, last_col = "D", get_column_letter(max_cycles + 3)
    mat = f"Когорты!${first_col}$2:${last_col}${months + 1}"

    # Итоги по годам.
    y = wb.create_sheet("Итоги")
    y.append(["Год", "Новые старты", "Пациенто-месяцы (циклы)", "Бюджет плательщика РФ, ₽", "Выручка компании, ₽"])
    for c in y[1]:
        c.font = HEAD_FONT
    for yi in range(horizon):
        r = yi + 2
        y.cell(row=r, column=1, value=f"={ref['plan_start']}+{yi}")
        y.cell(row=r, column=2, value=f"=SUM(Когорты!$C${yi * 12 + 2}:$C${yi * 12 + 13})")
        y.cell(row=r, column=3, value=(f"=SUMPRODUCT({mat}*(INT((ROW({mat})-2+COLUMN({mat})-4)/12)={yi}))"))
        y.cell(row=r, column=4, value=f"=C{r}*({ref['price_rub']}+{ref['oms_tariff']})")
        y.cell(row=r, column=5, value=f"=C{r}*{net}")
    tr = horizon + 2
    y.cell(row=tr, column=1, value="Итого за окно")
    y.cell(row=tr, column=2, value=f"=SUM(B2:B{tr - 1})")
    y.cell(row=tr, column=3, value=f"=SUM(C2:C{tr - 1})")
    y.cell(row=tr, column=4, value=f"=SUM(D2:D{tr - 1})")
    y.cell(row=tr, column=5, value=f"=SUM(E2:E{tr - 1})")
    for c in y[tr]:
        c.font = HEAD_FONT
    rows = [
        ("LTV на начавшего терапию, ₽", f"=SUM({ret_first}:{ret_last})*{net}"),
        ("Рекомендация", f"=IF(E{tr}>={ref['min_revenue']},{ref['viable']},IF(E{tr}>=0.25*{ref['min_revenue']},\"WATCH\",\"DEPRIORITIZE\"))"),
        ("Порог цены (смена рекомендации), ₽", f"=IF(E{tr}>0,{ref['price_rub']}*{ref['min_revenue']}/E{tr},\"не определён\")"),
        ("Порог доли назначений", f"=IF(E{tr}>0,IF({ref['share']}*{ref['min_revenue']}/E{tr}<=1,{ref['share']}*{ref['min_revenue']}/E{tr},\"не достигается\"),\"не определён\")"),
        ("Контуры не складываются", "Бюджет плательщика (D) и выручка компании (E) — разные величины"),
    ]
    for label, formula in rows:
        y.append([label, None, None, None, formula])
    for col, w in zip("ABCDE", (34, 14, 24, 26, 26)):
        y.column_dimensions[col].width = w

    # CER / ICER (если в сценарии есть сравнение стратегий).
    pe = ex.get("pe") or {}
    f = wb.create_sheet("CER_ICER")
    f.append(["Показатель", "Новая схема", "Сравнение"])
    f.append(["Затраты на пациента за горизонт, ₽", pe.get("cost_new_rub"), pe.get("cost_cmp_rub")])
    f.append(["Эффект на пациента (" + (pe.get("effect_unit") or "ед.") + ")", pe.get("effect_new"), pe.get("effect_cmp")])
    for c in ("B2", "C2", "B3", "C3"):
        f[c].fill = INPUT_FILL
    f.append(["CER, ₽ за единицу эффекта", '=IF(AND(ISNUMBER(B2),ISNUMBER(B3),B3>0),B2/B3,"нет данных")', None])
    f.append(["ICER, ₽ за дополнительную единицу",
              '=IF(COUNT(B2:C3)<4,"нет данных",IF(B3-C3=0,"эффекты равны: ICER не определён",IF(AND(B3>C3,B2<=C2),"новая схема доминирует",IF(AND(B3<C3,B2>=C2),"новая схема доминируема",(B2-C2)/(B3-C3)))))', None])
    f.append(["Порог готовности платить, ₽", f"={ref['wtp']}", None])
    f.append(["ICER ниже порога?", '=IF(ISNUMBER(B5),IF(B5<=B6,"да","нет"),"—")', None])
    f.column_dimensions["A"].width = 40
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def _soffice() -> str | None:
    for cand in (os.getenv("SOFFICE"), shutil.which("soffice"), shutil.which("libreoffice"),
                 r"C:\Program Files\LibreOffice\program\soffice.exe", "/usr/bin/soffice",
                 "/Applications/LibreOffice.app/Contents/MacOS/soffice"):
        if cand and Path(cand).exists():
            return cand
    return None


def recalculated_values(path: Path) -> dict[str, Any]:
    """Пересчитывает книгу в LibreOffice и возвращает итоги листа «Итоги»."""
    exe = _soffice()
    if not exe:
        raise RuntimeError("LibreOffice не найден: установите его или задайте SOFFICE")
    with tempfile.TemporaryDirectory() as tmp:
        profile = Path(tmp) / "profile"
        subprocess.run([exe, f"-env:UserInstallation=file:///{profile.as_posix().lstrip('/')}", "--headless",
                        "--convert-to", "xlsx", "--outdir", tmp, str(path)],
                       check=True, capture_output=True, timeout=180)
        wb = load_workbook(Path(tmp) / path.name, data_only=True)
        y = wb["Итоги"]
        out: dict[str, Any] = {"years": []}
        r = 2
        while isinstance(y.cell(row=r, column=1).value, (int, float)):
            out["years"].append({"year": int(y.cell(row=r, column=1).value),
                                 "patient_months": y.cell(row=r, column=3).value,
                                 "payer_budget_rub": y.cell(row=r, column=4).value,
                                 "company_revenue_rub": y.cell(row=r, column=5).value})
            r += 1
        out["payer_budget_rub"] = y.cell(row=r, column=4).value
        out["company_revenue_rub"] = y.cell(row=r, column=5).value
        out["company_ltv_rub"] = y.cell(row=r + 1, column=5).value
        out["decision"] = y.cell(row=r + 2, column=5).value
        wb.close()
        return out


def reconcile(path: Path, sim: dict[str, Any], tolerance_rub: float = 1.0) -> list[str]:
    """Сверка Excel ↔ radar-core simulate. Пустой список — совпадает до 1 ₽."""
    xl = recalculated_values(path)
    out = []
    for key in ("payer_budget_rub", "company_revenue_rub", "company_ltv_rub"):
        a, b = xl.get(key), sim["totals"][key]
        if not isinstance(a, (int, float)) or abs(a - b) > tolerance_rub:
            out.append(f"{key}: Excel {a!r} ≠ Rust {b:.2f}")
    for yx, yr in zip(xl["years"], sim["years"]):
        for key in ("payer_budget_rub", "company_revenue_rub"):
            if abs((yx[key] or 0) - yr[key]) > tolerance_rub:
                out.append(f"{yr['year']} {key}: Excel {yx[key]!r} ≠ Rust {yr[key]:.2f}")
    if xl.get("decision") != sim["decision"]:
        out.append(f"рекомендация: Excel {xl.get('decision')!r} ≠ Rust {sim['decision']}")
    return out


# ---------------------------------------------------------------------------
# Markdown: выпуск и досье
# ---------------------------------------------------------------------------

def _md_release(r: dict[str, Any]) -> str:
    lines = [f"# Выпуск радара: {r['window']['from']} … {r['window']['to']}", "",
             f"Сформирован {r['generated_at']} · формула `{r['scoring_version']}` · срезы: {', '.join(r['snapshot_ids'])}", "",
             "| # | Молекула | Модальность | Балл | Полнота данных | Ранг | Рекомендация | Главное событие окна |",
             "|---|---|---|---:|---:|---|---|---|"]
    for c in r["candidates"]:
        b = c.get("score_breakdown") or {}
        ev = c["events"][0] if c["events"] else None
        lines.append(f"| {c['rank']} | {c['inn']} | {c['modality']} | {c['score']:.1f} | {b.get('data_confidence', 0):.0f} % | "
                     f"{(b.get('tier') or '').replace('TIER_', '')} | {RU_DECISION.get(c['decision'], c['decision'])} | "
                     f"{RU_EVENT.get(ev['event_type'], ev['event_type']) + ': ' + ev['reason'][:80] if ev else '—'} |")
    lines += ["", "## Покрытие и ограничения", ""] + [f"- {w}" for w in r["warnings"]]
    lines += ["", "Балл — PotentialScore по критериям с данными; пропуски не заменяются нулём, их вес показан как «полнота данных». "
              "Клинические показатели разных КИ не ранжируются напрямую."]
    return "\n".join(lines) + "\n"


def _md_dossier(c: dict[str, Any], sim: dict[str, Any] | None) -> str:
    b = c.get("score_breakdown") or {}
    crits = [x for blk in b.get("blocks", []) for x in blk["criteria"]]
    missing = [x for x in crits if x["score"] is None]
    L = [f"# Досье: {c['inn']}" + (f" ({c['inn_ru']})" if c.get("inn_ru") else ""), "",
         f"Коды разработки: {', '.join(c.get('dev_codes') or []) or '—'} · модальность: {c['modality']}", "",
         "## Рекомендация", "",
         f"- **Действие:** {RU_DECISION.get(c['decision'], c['decision'])} (ранг {b.get('tier', '—')}, балл {c['score']:.1f}, полнота данных {b.get('data_confidence', 0):.0f} %)",
         f"- **Главное основание:** {b.get('decision_reason', '—')}",
         "- **Основной риск:** " + ("; ".join(t["explanation"] for t in b.get("gate", {}).get("triggers", [])) or "стоп-факторов нет"),
         "- **Условие пересмотра:** появятся данные по критериям: " + ", ".join(x["label"] for x in missing[:6]), "",
         "## 1. Когорта пациентов", ""]
    for t in c["trials"][:8]:
        L.append(f"- {t['registry_id']} ({t['phase']}): узел `{t.get('cohort_node_id') or '—'}`, сопоставление {t['cohort_status']} — {t['source_url']}")
    L += ["", "## 2–3. Препарат, схема и клинические доказательства", "", c["comparability_note"], ""]
    for e in c["events"][:10]:
        L.append(f"- {RU_EVENT.get(e['event_type'], e['event_type'])}: {e['reason']} — событие {e.get('event_date') or '—'}, "
                 f"публикация {e.get('publication_date') or '—'}, загрузка {e['load_date'][:10]}; {e['source_url']}")
    L += ["", "## 4. Годовая потребность в РФ", ""]
    if sim:
        L += [f"Сценарий `{sim['scenario_id']}`: {sim['cohort_name']}.", "",
              "| Год | Старты | Пациенто-месяцы | Бюджет плательщика, ₽ | Выручка компании, ₽ |", "|---|---:|---:|---:|---:|"]
        L += [f"| {y['year']} | {y['starts']:.1f} | {y['patient_months']:.1f} | {y['payer_budget_rub']:,.0f} | {y['company_revenue_rub']:,.0f} |".replace(",", " ")
              for y in sim["years"]]
        L += ["", f"Итого: бюджет плательщика {sim['totals']['payer_budget_rub'] / 1e6:.1f} млн ₽; выручка компании "
                  f"{sim['totals']['company_revenue_rub'] / 1e6:.1f} млн ₽ (контуры не складываются); LTV {sim['totals']['company_ltv_rub']:,.0f} ₽.".replace(",", " "),
              "", "Пороги: " + "; ".join(f"{s['parameter']} {s['threshold']:.2f}" if s["threshold"] is not None else f"{s['parameter']} не меняется"
                                          for s in sim["sensitivity"]), "",
              f"Допущения: {sim['inputs']['assumptions_source']}"]
    else:
        L.append("Сценарий экономики не задан — расчёт не выполнялся (не подменяется нулём).")
    L += ["", "## 5. Раскладка оценки", "", "| Критерий | Данные | Балл | Причина |", "|---|---|---:|---|"]
    for x in crits:
        L.append(f"| {x['label']} | {x['status']} | {x['score'] if x['score'] is not None else 'нет данных'} | {x['reason'].replace('|', '/')} |")
    return "\n".join(L) + "\n"


def write_release(report: dict[str, Any], db: Path | str = core_client.DEFAULT_DB, n_dossiers: int = 3) -> list[Path]:
    stamp = f"{report['window']['from']}_{report['window']['to']}"
    out_dir = EXPORTS / f"release_{stamp}"
    out_dir.mkdir(parents=True, exist_ok=True)
    files = []
    p = out_dir / "release.json"
    p.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    files.append(p)
    p = out_dir / "release.md"
    p.write_text(_md_release(report), encoding="utf-8")
    files.append(p)
    conn = sqlite3.connect(str(db))
    # Досье: 1) кандидаты с расчётом экономики (трек «производство/лицензия»),
    # 2) лучшие новые молекулы, которых нет в эталоне (трек «новые молекулы»).
    def scenario_of(c: dict[str, Any]):
        return conn.execute("SELECT 1 FROM assumptions WHERE json_extract(extra_json, '$.canonical_molecule_id') = ?",
                            (c["canonical_molecule_id"],)).fetchone()

    def is_new(c: dict[str, Any]) -> bool:
        row = conn.execute("SELECT dictionary_source FROM molecules WHERE canonical_id = ?", (c["canonical_molecule_id"],)).fetchone()
        # «Новая» = нет в эталоне и есть код разработки (признак молекулы в разработке, а не старого МНН).
        return bool(row) and row[0].startswith("radar-core process") and c["modality"] != "UNSPECIFIED" and bool(c.get("dev_codes"))

    chosen = [c for c in report["candidates"] if scenario_of(c)][:1]
    chosen += [c for c in report["candidates"] if is_new(c) and c not in chosen][: max(0, n_dossiers - len(chosen))]
    for c in chosen:
        sc = conn.execute("SELECT scenario_id FROM assumptions WHERE json_extract(extra_json, '$.canonical_molecule_id') = ? "
                          "ORDER BY CASE WHEN scenario_id LIKE '%BASE%' THEN 0 ELSE 1 END LIMIT 1", (c["canonical_molecule_id"],)).fetchone()
        sim = core_client.simulate(sc[0], db=db) if sc else None
        p = out_dir / f"dossier_{c['canonical_molecule_id']}.md"
        p.write_text(_md_dossier(c, sim), encoding="utf-8")
        files.append(p)
        if sc:
            files.append(build_model(conn, sc[0], out_dir / f"model_{sc[0]}.xlsx"))
    conn.close()
    return files


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Модель Excel с живыми формулами и сверка с radar-core simulate")
    ap.add_argument("--db", type=Path, default=core_client.DEFAULT_DB)
    ap.add_argument("--scenario", default="PARP_MCRPC_BASE")
    ap.add_argument("--out", type=Path)
    ap.add_argument("--no-reconcile", action="store_true")
    args = ap.parse_args(argv)
    conn = sqlite3.connect(str(args.db))
    out = args.out or EXPORTS / f"model_{args.scenario}_{date.today().isoformat()}.xlsx"
    build_model(conn, args.scenario, out)
    conn.close()
    print(out)
    if args.no_reconcile:
        return 0
    sim = core_client.simulate(args.scenario, db=args.db)
    problems = reconcile(out, sim)
    if problems:
        print("РАСХОЖДЕНИЯ Excel ↔ Rust:\n  " + "\n  ".join(problems))
        return 1
    print(f"сверка Excel ↔ radar-core simulate: совпадает до 1 ₽ (выручка {sim['totals']['company_revenue_rub']:,.0f} ₽)".replace(",", " "))
    return 0


if __name__ == "__main__":
    sys.exit(main())
