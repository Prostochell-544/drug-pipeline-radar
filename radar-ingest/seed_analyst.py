"""Сценарии экономики (``assumptions``) и экспертные данные досье (``analyst_inputs``).

Всё, что здесь записано, — **допущения** (``ESTIMATED``) с текстом источника и
причины. Их можно править прямо в этом файле или импортом Excel-таблицы
допущений; ``radar-core simulate`` и ``release`` пересчитываются сразу.

Привязка к молекуле — по МНН (``canonical_id`` может меняться при пересборке).

    python radar-ingest/seed_analyst.py [--db data/radar.db]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import radar_db  # noqa: E402

# Сценарный порог готовности платить: 3 × ВВП РФ на душу населения.
# ВВП 2024 в текущих ценах ≈ 201 трлн ₽ (Росстат, первая оценка), население ≈ 146 млн →
# ≈ 1,38 млн ₽ на душу → порог ≈ 4,1 млн ₽. Допущение сценария: сверить с Росстатом.
WTP_RUB = 4_100_000.0
ROSSTAT_NOTE = "порог 3 × ВВП на душу ≈ 4,1 млн ₽ (ВВП 2024 ≈ 201 трлн ₽ / 146 млн чел., Росстат; сверить)"

KAPRIN_NEW_PATIENTS_2024 = 59_405  # впервые взятые на учёт с C61, 2024 (сборник Каприна, табл. 51) — ПАЦИЕНТЫ, не ЗНО

SCENARIOS: list[dict] = [
    {
        # Учебный пример презентации кейса — эталон автосверки (720 упаковок, 28,8 млн ₽ в установившемся году).
        "scenario_id": "CASE_EXAMPLE",
        "cohort_name": "Учебный пример презентации: 1000 подходящих пациентов",
        "base_patients": 1000, "data_kind": "ESTIMATED",
        "test_rate": None, "mutation_rate": None, "eligibility_rate": None, "start_rate": 0.6,
        "price_rub": 40_000, "net_price_rub": None, "launch_year": 2027,
        "cycle_retention_json": [1, 1, 1, 1, 1, 1],
        "extra": {"share": 0.2, "plan_start_year": 2027, "horizon_years": 3, "packs_per_cycle": 1,
                  "wtp_threshold_rub": WTP_RUB, "min_revenue_rub": 50_000_000, "viable_decision": "MANUFACTURE"},
        "source_note": "Слайд «Как оценить потребность и выручку»: все значения условные. 60 % доступ, 20 % назначений, "
                       "6 месяцев по 1 упаковке, 40 000 ₽ за упаковку.",
    },
]

# Олапариб-дженерик при мКРРПЖ с мутациями BRCA1/2 (когорта A PROfound): производственный сценарий
# «Изварино Фарма» (полный цикл малой молекулы, PARP-ингибиторы уже в профиле компании).
_PARP_BASE = {
    "cohort_name": "мКРРПЖ, BRCA1/2+, после АРПИ (олапариб, когорта PROfound A)",
    "base_patients": KAPRIN_NEW_PATIENTS_2024, "data_kind": "OBSERVED",
    "launch_year": 2027,
    "extra_common": {"plan_start_year": 2026, "horizon_years": 10, "base_growth_rate": 0.02,
                     "median_duration_months": 7.4, "max_cycles": 36, "packs_per_cycle": 1,
                     "wtp_threshold_rub": WTP_RUB, "min_revenue_rub": 300_000_000, "viable_decision": "MANUFACTURE",
                     "canonical_inn": "olaparib"},
    "note": ("База: 59 405 впервые взятых на учёт с C61 в 2024 г. (Каприн, табл. 51; OBSERVED, пациенты, не ЗНО). "
             "Все доли и цены — ESTIMATED: доля, доходящих до мКРРПЖ и лечения за год (eligibility); доля "
             "протестированных на BRCA/HRR (test); доля BRCA1/2+ среди протестированных (mutation, ≈12 % по литературе); "
             "доступ к терапии (start); доля дженерика компании (share). Длительность терапии — экспоненциальное "
             "удержание с медианой 7,4 мес. (медиана rPFS олапариба в когорте A PROfound как приближение длительности). "
             "Цена за месяц — допущение до выгрузки «Курсор». " + ROSSTAT_NOTE),
}
for sid, test, mut, elig, start, share, price, net in [
    ("PARP_MCRPC_LOW", 0.35, 0.10, 0.12, 0.5, 0.20, 90_000, 60_000),
    ("PARP_MCRPC_BASE", 0.50, 0.12, 0.15, 0.6, 0.30, 120_000, 85_000),
    ("PARP_MCRPC_HIGH", 0.70, 0.12, 0.18, 0.7, 0.40, 140_000, 100_000),
]:
    SCENARIOS.append({
        "scenario_id": sid, "cohort_name": _PARP_BASE["cohort_name"],
        "base_patients": _PARP_BASE["base_patients"], "data_kind": _PARP_BASE["data_kind"],
        "test_rate": test, "mutation_rate": mut, "eligibility_rate": elig, "start_rate": start,
        "price_rub": price, "net_price_rub": net, "launch_year": _PARP_BASE["launch_year"],
        "cycle_retention_json": None,
        "extra": {**_PARP_BASE["extra_common"], "share": share},
        "source_note": f"Сценарий {sid.rsplit('_', 1)[1]}. " + _PARP_BASE["note"],
    })

# Экспертные оценки подкритериев: (МНН, критерий, балл 0–5, статус, причина, ссылка).
# Только то, что подтверждено источником; без источника — не заполняем (останется «нет данных»).
ANALYST_INPUTS: list[tuple[str, str, int, str, str, str | None]] = [
    ("olaparib", "DIFFERENTIATION", 3, "ESTIMATED",
     "в когорте BRCA/HRR после АРПИ — таргетная опция с внутри-КИ преимуществом rPFS (PROfound); "
     "конкуренты класса: талазопариб, нирапариб (в комбинациях)", "https://pubmed.ncbi.nlm.nih.gov/32343890/"),
    ("saruparib", "DIFFERENTIATION", 4, "ESTIMATED",
     "селективный ингибитор PARP1 (AZD5305): механизм отличается от PARP1/2-ингибиторов первого поколения; "
     "III фаза EvoPAR-Prostate01: сарупариб против плацебо на фоне АРПИ при мГЧРПЖ", "https://clinicaltrials.gov/study/NCT06120491"),
]

AUTHOR = "команда радара (seed_analyst.py)"


def _mol_id(conn, inn: str) -> str | None:
    row = conn.execute("SELECT canonical_id FROM molecules WHERE lower(inn) = lower(?)", (inn,)).fetchone()
    return row[0] if row else None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", type=Path, default=radar_db.DEFAULT_DB)
    args = ap.parse_args(argv)
    conn = radar_db.connect(args.db)
    radar_db.apply_migrations(conn)
    now = radar_db.utc_now_iso()
    n_s = n_a = 0
    with conn:
        for s in SCENARIOS:
            extra = dict(s["extra"])
            inn = extra.pop("canonical_inn", None)
            if inn:
                mol = _mol_id(conn, inn)
                if mol:
                    extra["canonical_molecule_id"] = mol
            conn.execute(
                "INSERT OR REPLACE INTO assumptions (scenario_id, cohort_name, base_patients, base_patients_unit, data_kind, "
                "test_rate, mutation_rate, eligibility_rate, start_rate, price_rub, net_price_rub, launch_year, "
                "cycle_retention_json, extra_json, source_note, updated_at) VALUES (?, ?, ?, 'PATIENTS', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (s["scenario_id"], s["cohort_name"], s["base_patients"], s["data_kind"], s["test_rate"], s["mutation_rate"],
                 s["eligibility_rate"], s["start_rate"], s["price_rub"], s["net_price_rub"], s["launch_year"],
                 json.dumps(s["cycle_retention_json"]) if s["cycle_retention_json"] else None,
                 json.dumps(extra, ensure_ascii=False), s["source_note"], now),
            )
            n_s += 1
        for inn, code, score, status, reason, url in ANALYST_INPUTS:
            mol = _mol_id(conn, inn)
            if not mol:
                print(f"seed_analyst: молекула «{inn}» не найдена — оценка {code} пропущена", file=sys.stderr)
                continue
            conn.execute(
                "INSERT OR REPLACE INTO analyst_inputs (canonical_molecule_id, criterion_code, score, status, reason, source_url, author, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (mol, code, score, status, reason, url, AUTHOR, now))
            n_a += 1
    conn.close()
    print(f"seed_analyst: сценариев {n_s}, экспертных оценок {n_a}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
