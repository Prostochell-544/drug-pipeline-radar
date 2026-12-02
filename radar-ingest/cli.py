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


def _run_weekly(args: argparse.Namespace) -> int:
    import radar_db
    from adapters import (
        ChiCTRAdapter,
        ClinicalTrialsAdapter,
        GrlsAdapter,
        JrctAdapter,
        OpenFDAAdapter,
        PubMedAdapter,
    )

    started = radar_db.utc_now_iso()
    plan = [
        (
            ClinicalTrialsAdapter,
            lambda a: a.search_studies("prostate cancer", page_size=100, max_pages=2),
        ),
        (
            OpenFDAAdapter,
            lambda a: a.fetch_events(
                'patient.drug.medicinalproduct:"abiraterone"', limit=50
            ),
        ),
        (
            PubMedAdapter,
            lambda a: a.search(
                "prostate cancer AND abiraterone",
                retmax=20,
                reldate_days=args.days,
            ),
        ),
        (JrctAdapter, lambda a: a.fetch()),
        (ChiCTRAdapter, lambda a: a.fetch()),
        (GrlsAdapter, lambda a: a.fetch()),
    ]

    for adapter_cls, fetch_call in plan:
        try:
            adapter = adapter_cls(offline=args.offline, snapshot_kind="WEEKLY")
            with adapter:
                fetch_call(adapter)
        except Exception as exc:  # noqa: BLE001 — SourceUnavailableError, AdapterError, и пр.
            print(f"{adapter_cls.source_name}: {exc}", file=sys.stderr)

    # Агрегация статусов по source_fetches после всех прогонов.
    # Каждый адаптер создаёт собственный WEEKLY-снапшот (см. BaseAdapter),
    # поэтому фильтруем по времени старта, а не по одному snapshot_id.
    conn = radar_db.connect()
    try:
        rows = conn.execute(
            "SELECT sf.source, sf.status, sf.n_records, sf.error "
            "FROM source_fetches sf "
            "JOIN snapshots s ON s.id = sf.snapshot_id "
            "WHERE s.kind = 'WEEKLY' AND s.created_at >= ? "
            "ORDER BY sf.started_at DESC",
            (started,),
        ).fetchall()
    finally:
        conn.close()

    seen: dict[str, tuple[str, int | None, str | None]] = {}
    for source, status, n, error in rows:
        seen.setdefault(source, (status, n, error))

    for source, (status, n, error) in seen.items():
        suffix = f" ({n})" if n is not None else ""
        tail = f" — {error}" if error else ""
        print(f"{source}: {status}{suffix}{tail}", file=sys.stderr)

    if not seen:
        return 1
    failed = sum(1 for s, _, _ in seen.values() if s == "FAILED")
    ok_or_empty = sum(1 for s, _, _ in seen.values() if s in ("OK", "EMPTY"))
    if failed == 0:
        return 0
    return 0 if ok_or_empty > 0 else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="radar-ingest",
        description="Сбор данных «Радара перспективных лекарственных молекул»",
    )
    sub = ap.add_subparsers(dest="command", required=True)

    seed = sub.add_parser(
        "seed", help="импорт эталонного справочника РПЖ (все 7 листов) в SQLite"
    )
    seed.add_argument("--db", type=Path, default=seed_prostate.DEFAULT_DB)
    seed.add_argument("--xlsx", type=Path, default=seed_prostate.DEFAULT_XLSX)
    seed.add_argument("--pathway", type=Path, default=seed_prostate.DEFAULT_PATHWAY)
    seed.add_argument("--reset", action="store_true")

    weekly = sub.add_parser(
        "run-weekly", help="еженедельный сбор срезов реестров (Этап 2)"
    )
    weekly.add_argument(
        "--days", type=int, default=30, help="ретроспективное окно, дней"
    )
    weekly.add_argument(
        "--no-llm", action="store_true", help="не вызывать LLM-экстрактор"
    )
    weekly.add_argument(
        "--offline",
        action="store_true",
        help="не ходить в сеть: читать только ранее сохранённые снимки",
    )

    args = ap.parse_args(argv)

    if args.command == "seed":
        forwarded = [
            "--db", str(args.db),
            "--xlsx", str(args.xlsx),
            "--pathway", str(args.pathway),
        ]
        return seed_prostate.main(forwarded + (["--reset"] if args.reset else []))

    if args.command == "run-weekly":
        return _run_weekly(args)

    return 2


if __name__ == "__main__":
    sys.exit(main())