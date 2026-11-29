"""Единая точка входа ``radar-ingest`` для cron / CI / ручного запуска.

Этап 1: ``seed`` — импорт эталонного справочника РПЖ.
Этап 2: ``run-weekly --days 30`` — сбор срезов реестров и вызов хуков.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import seed_prostate  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="radar-ingest", description="Сбор данных «Радара перспективных лекарственных молекул»")
    sub = ap.add_subparsers(dest="command", required=True)

    seed = sub.add_parser("seed", help="импорт эталонного справочника РПЖ (все 7 листов) в SQLite")
    seed.add_argument("--db", type=Path, default=seed_prostate.DEFAULT_DB)
    seed.add_argument("--xlsx", type=Path, default=seed_prostate.DEFAULT_XLSX)
    seed.add_argument("--pathway", type=Path, default=seed_prostate.DEFAULT_PATHWAY)
    seed.add_argument("--reset", action="store_true")

    weekly = sub.add_parser("run-weekly", help="еженедельный сбор срезов реестров (Этап 2)")
    weekly.add_argument("--days", type=int, default=30, help="ретроспективное окно, дней")
    weekly.add_argument("--no-llm", action="store_true", help="не вызывать LLM-экстрактор")

    args = ap.parse_args(argv)
    if args.command == "seed":
        forwarded = ["--db", str(args.db), "--xlsx", str(args.xlsx), "--pathway", str(args.pathway)]
        return seed_prostate.main(forwarded + (["--reset"] if args.reset else []))
    if args.command == "run-weekly":
        print("run-weekly: адаптеры ClinicalTrials.gov / openFDA / jRCT / ChiCTR / CDE появятся на Этапе 2", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
