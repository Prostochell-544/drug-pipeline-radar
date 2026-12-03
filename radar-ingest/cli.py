"""Единая точка входа ``radar-ingest`` для cron / CI / ручного запуска.

    python radar-ingest/cli.py seed --reset
    python radar-ingest/cli.py run-weekly --days 30 [--to 2026-12-02] [--areas ...] [--sources ...] [--no-llm] [--offline]
    python radar-ingest/cli.py grls-import --file выгрузка.xlsx
    python radar-ingest/cli.py export --from 2026-11-02 --to 2026-12-02

Коды возврата ``run-weekly``: 0 — срез COMPLETE, 3 — PARTIAL (часть источников
FAILED/BLOCKED), 1 — FAILED.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import seed_prostate  # noqa: E402

DEFAULT_AREAS = ["oncology/prostate", "oncology", "cardiology", "endocrinology"]
DEFAULT_SOURCES = ["ctgov", "openfda", "pubmed", "jrct", "chictr", "cde", "grls"]
AREA_PUBMED = {
    "oncology/prostate": "prostate cancer",
    "oncology": "neoplasms[mh]",
    "cardiology": "cardiovascular diseases[mh]",
    "endocrinology": "diabetes mellitus[mh] OR obesity[mh]",
}


def _snapshot_id(conn, end: date) -> str:
    base = f"weekly-{end.isoformat()}"
    n, sid = 1, base
    while conn.execute("SELECT 1 FROM snapshots WHERE id = ?", (sid,)).fetchone():
        n += 1
        sid = f"{base}-{n}"
    return sid


def _run_weekly(args: argparse.Namespace) -> int:
    import radar_db
    from adapters import (CdeAdapter, ChiCTRAdapter, ClinicalTrialsAdapter, GrlsAdapter,
                          JrctAdapter, OpenFDAAdapter, PubMedAdapter)

    end = date.fromisoformat(args.to) if args.to else date.today()
    start = end - timedelta(days=args.days)
    areas = args.areas
    sources = args.sources

    conn = radar_db.connect(args.db)
    radar_db.apply_migrations(conn)
    sid = _snapshot_id(conn, end)
    with conn:
        radar_db.create_snapshot(conn, sid, kind="WEEKLY", window_start=start.isoformat(),
                                 window_end=end.isoformat(), therapeutic_areas=areas,
                                 snapshot_dir=f"data/snapshots/{sid}",
                                 note=f"run-weekly --days {args.days}; источники: {','.join(sources)}")
    print(f"срез {sid}: окно {start}..{end}, области {', '.join(areas)}", file=sys.stderr)

    common = dict(db_path=args.db, snapshot_id=sid, snapshot_kind="WEEKLY", offline=False,
                  therapeutic_areas=areas)
    plan = []
    if "ctgov" in sources:
        for area in areas:
            plan.append((ClinicalTrialsAdapter, lambda a, area=area: a.search_window(area, start, end, max_pages=args.max_pages)))
    if "openfda" in sources:
        plan.append((OpenFDAAdapter, lambda a: a.fetch_approvals(start, end)))
    if "pubmed" in sources:
        for area in areas:
            plan.append((PubMedAdapter, lambda a, area=area: a.search_window(AREA_PUBMED.get(area, area), start, end)))
    for name, cls in (("jrct", JrctAdapter), ("chictr", ChiCTRAdapter), ("cde", CdeAdapter), ("grls", GrlsAdapter)):
        if name in sources:
            plan.append((cls, lambda a: a.fetch()))

    if args.offline:
        with conn:
            for cls, _ in plan:
                radar_db.record_fetch(conn, snapshot_id=sid, source=cls.source_name, status="SKIPPED_OFFLINE",
                                      started_at=radar_db.utc_now_iso(), finished_at=radar_db.utc_now_iso(),
                                      error="офлайн-режим: сеть не используется, обработка по сохранённым срезам")
    else:
        for cls, call in plan:
            try:
                adapter = cls(**common)
                with adapter:
                    call(adapter)
            except Exception as exc:  # noqa: BLE001 — ошибка одного источника не останавливает остальные
                print(f"{cls.source_name}: {exc}", file=sys.stderr)

    rows = conn.execute(
        "SELECT source, status, COALESCE(n_records, 0), error FROM source_fetches WHERE snapshot_id = ? ORDER BY id",
        (sid,),
    ).fetchall()
    for source, status, n, error in rows:
        tail = f" — {error}" if error else ""
        print(f"  {source:8} {status:16} {n:5}{tail}", file=sys.stderr)
    statuses = {s for _, s, _, _ in rows}
    hard_fail = statuses & {"FAILED", "BLOCKED"}
    got_data = statuses & {"OK", "EMPTY", "SKIPPED_OFFLINE"}
    final = "FAILED" if not got_data else "PARTIAL" if hard_fail else "COMPLETE"
    with conn:
        radar_db.finish_snapshot(conn, sid, final, None)
    staged = conn.execute("SELECT COUNT(*) FROM staged_records WHERE snapshot_id = ?", (sid,)).fetchone()[0]
    write_snapshot_meta(conn, sid)
    conn.close()
    print(f"срез {sid}: {final}, записей в буфере: {staged}", file=sys.stderr)

    if not args.no_llm and os.getenv("LLM_BASE_URL"):
        try:
            import llm_extractor
            n = llm_extractor.run_on_snapshot(args.db, sid)
            print(f"LLM-экстрактор: обработано {n} публикаций", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001
            print(f"LLM-экстрактор пропущен: {exc}", file=sys.stderr)

    sources = [{"source": src, "status": st, "n_records": n, "error": err} for src, st, n, err in rows]
    summary = _after_ingest(args, sid, start, end, final, sources)
    if summary is not None:
        print(json.dumps(summary, ensure_ascii=False, indent=1))
    return {"COMPLETE": 0, "PARTIAL": 3}.get(final, 1)


def write_snapshot_meta(conn, sid: str) -> Path:
    """``data/snapshots/<sid>/snapshot.json``: окно, области, статусы источников — для restore без сети."""
    import radar_db

    snap = conn.execute("SELECT id, created_at, kind, window_start, window_end, therapeutic_areas, status, note FROM snapshots WHERE id = ?",
                        (sid,)).fetchone()
    fetches = conn.execute("SELECT source, status, started_at, finished_at, query, http_status, n_records, snapshot_path, error "
                           "FROM source_fetches WHERE snapshot_id = ? ORDER BY id", (sid,)).fetchall()
    keys = ["source", "status", "started_at", "finished_at", "query", "http_status", "n_records", "snapshot_path", "error"]
    doc = {"id": snap[0], "created_at": snap[1], "kind": snap[2], "window_start": snap[3], "window_end": snap[4],
           "therapeutic_areas": json.loads(snap[5]), "status": snap[6], "note": snap[7],
           "fetches": [dict(zip(keys, f)) for f in fetches]}
    path = radar_db.DATA_DIR / "snapshots" / sid / "snapshot.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def _restore(args: argparse.Namespace) -> int:
    """Восстанавливает срезы из ``data/snapshots/<id>/`` в БД без сети (закрытый контур, проверка жюри).

    Источник — побайтные ответы API в папке среза: страницы CT.gov и openFDA (JSON),
    XML PubMed. Разбор тот же, что при сборе; затем ``radar-core process`` и допущения.
    """
    import core_client
    import radar_db
    from adapters import ctgov, fda, pubmed

    conn = radar_db.connect(args.db)
    radar_db.apply_migrations(conn)
    base = radar_db.DATA_DIR / "snapshots"
    n_total = 0
    for meta_path in sorted(base.glob("*/snapshot.json")):
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        sid = meta["id"]
        if conn.execute("SELECT 1 FROM snapshots WHERE id = ?", (sid,)).fetchone():
            print(f"{sid}: уже в БД — пропуск", file=sys.stderr)
            continue
        window = (meta["window_start"], meta["window_end"])
        n_before = n_total
        with conn:
            conn.execute("INSERT INTO snapshots (id, created_at, kind, window_start, window_end, therapeutic_areas, status, snapshot_dir, note) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         (sid, meta["created_at"], meta["kind"], meta["window_start"], meta["window_end"],
                          json.dumps(meta["therapeutic_areas"], ensure_ascii=False), meta["status"], f"data/snapshots/{sid}",
                          (meta.get("note") or "") + " · восстановлено из файлов среза"))
            for f in meta["fetches"]:
                radar_db.record_fetch(conn, snapshot_id=sid, source=f["source"], status=f["status"], started_at=f["started_at"],
                                      finished_at=f["finished_at"], query=f["query"], http_status=f["http_status"],
                                      n_records=f["n_records"], snapshot_path=f["snapshot_path"], error=f["error"])
            load = meta["created_at"]
            seen: set[tuple[str, str]] = set()

            def put(source: str, rec: dict, payload: dict) -> None:
                nonlocal n_total
                key = (source, rec["external_id"])
                if key in seen:
                    return
                seen.add(key)
                raw = radar_db.insert_raw_record(conn, snapshot_id=sid, source=source, external_id=rec["external_id"],
                                                 payload=payload, source_url=rec["source_url"], event_date=rec["event_date"],
                                                 publication_date=rec["publication_date"], load_date=load)
                radar_db.stage_record(conn, raw, rec)
                n_total += 1

            for page in sorted((base / sid / "ctgov").glob("search-*.json")):
                for study in json.loads(page.read_text(encoding="utf-8")).get("studies", []):
                    rec = ctgov.to_staged(study, window=window, load_date=load)
                    put("ctgov", rec, study)
            for page in sorted((base / sid / "openfda").glob("page-*.json")):
                for app in json.loads(page.read_text(encoding="utf-8")).get("results", []):
                    for sub in app.get("submissions", []) or []:
                        d = fda.fda_date(sub.get("submission_status_date"))
                        action, rule = fda.classify(sub)
                        if d and action and window[0] <= d <= window[1]:
                            put("openfda", fda.to_staged(app, sub, action, rule, load_date=load), app)
            for page in sorted((base / sid / "pubmed").glob("page-*.xml")):
                for art in pubmed.parse_articles(page.read_bytes()):
                    put("pubmed", pubmed.to_staged(art, load_date=load), art)
        print(f"{sid}: восстановлено записей {n_total - n_before}", file=sys.stderr)
    conn.close()
    report = core_client.process(None, db=args.db)
    print(f"process: {report['processed']} записей, молекул новых {report['molecules_created']}, событий {report['events_created']}", file=sys.stderr)
    import seed_analyst
    seed_analyst.main(["--db", str(args.db)])
    return 0


def _after_ingest(args: argparse.Namespace, sid: str, start: date, end: date, final: str = "COMPLETE",
                  sources: list | None = None) -> dict | None:
    """process → release → выгрузки → хуки. Ошибка любого шага — предупреждение."""
    import core_client

    summary: dict = {"snapshot_id": sid, "window": {"from": start.isoformat(), "to": end.isoformat()}}
    try:
        summary["process"] = core_client.process(sid, db=args.db)
    except Exception as exc:  # noqa: BLE001
        print(f"radar-core process: {exc}", file=sys.stderr)
        return summary
    try:
        report = core_client.release(start.isoformat(), end.isoformat(), args.top, db=args.db)
    except Exception as exc:  # noqa: BLE001
        print(f"radar-core release: {exc}", file=sys.stderr)
        return summary
    summary["candidates"] = [
        {"rank": c["rank"], "inn": c["inn"], "score": c["score"], "decision": c["decision"]}
        for c in report["candidates"]
    ]
    try:
        import release_export
        files = release_export.write_release(report, args.db)
        summary["files"] = [str(f) for f in files]
    except Exception as exc:  # noqa: BLE001
        print(f"выгрузка выпуска: {exc}", file=sys.stderr)
        files = []
    try:
        import hooks
        llm_mode = "off" if args.no_llm or not os.getenv("LLM_BASE_URL") else "local"
        summary["hooks"] = [r.__dict__ for r in hooks.run_hooks(report, files, snapshot_id=sid, run_status=final,
                                                                 sources=sources, llm_mode=llm_mode)]
    except Exception as exc:  # noqa: BLE001
        print(f"хуки: {exc}", file=sys.stderr)
    return summary


def _rebuild(args: argparse.Namespace) -> int:
    """Пересобирает буфер из сохранённых сырых записей (без сети) и заново запускает process.

    Нужен для закрытого контура (срезы привезены файлами) и после изменения правил
    нормализации: сырьё не меняется, меняется только его разбор.
    """
    import json as _json

    import core_client
    import radar_db
    from adapters import ctgov, fda, pubmed

    conn = radar_db.connect(args.db)
    radar_db.apply_migrations(conn)
    windows = {sid: (ws, we) for sid, ws, we in conn.execute("SELECT id, window_start, window_end FROM snapshots")}
    rows = conn.execute(
        "SELECT r.id, r.snapshot_id, r.source, r.external_id, r.raw_payload, r.load_date FROM raw_records r "
        "WHERE r.source IN ('ctgov', 'openfda', 'pubmed') ORDER BY r.id").fetchall()
    n = 0
    with conn:
        conn.executescript("""
            DELETE FROM events;
            DELETE FROM molecule_links;
            DELETE FROM trial_endpoints WHERE trial_id IN (SELECT id FROM trials WHERE registry <> 'REFERENCE');
            DELETE FROM trial_molecules WHERE trial_id IN (SELECT id FROM trials WHERE registry <> 'REFERENCE');
            DELETE FROM trials WHERE registry <> 'REFERENCE';
        """)
        for raw_id, sid, source, ext, payload, load_date in rows:
            obj = _json.loads(payload)
            try:
                if source == "ctgov":
                    rec = ctgov.to_staged(obj, window=windows.get(sid, (None, None)), load_date=load_date)
                elif source == "pubmed":
                    rec = pubmed.to_staged(obj, load_date=load_date)
                else:
                    stype_num = ext.split(":", 1)[1]
                    sub = next(x for x in obj.get("submissions", [])
                               if f"{x.get('submission_type')}-{x.get('submission_number')}" == stype_num)
                    action, rule = fda.classify(sub)
                    if action is None:
                        continue
                    rec = fda.to_staged(obj, sub, action, rule, load_date=load_date)
                radar_db.check_staged_record(rec)
            except Exception as exc:  # noqa: BLE001
                print(f"{source} {ext}: {exc}", file=sys.stderr)
                continue
            conn.execute(
                "UPDATE staged_records SET normalized_json = ?, status = 'PENDING', processed_at = NULL, reject_reason = NULL "
                "WHERE raw_record_id = ? AND extractor_kind = 'DETERMINISTIC'",
                (radar_db.canonical_json(rec), raw_id))
            n += 1
    # Молекулы, созданные прошлым разбором, пересоздаются заново; экспертные данные заново
    # привязываются по МНН из seed_analyst.py.
    with conn:
        conn.execute("DELETE FROM analyst_inputs WHERE canonical_molecule_id IN (SELECT canonical_id FROM molecules WHERE dictionary_source LIKE 'radar-core process%')")
        conn.execute("DELETE FROM rf_context WHERE canonical_molecule_id IN (SELECT canonical_id FROM molecules WHERE dictionary_source LIKE 'radar-core process%')")
        conn.execute("DELETE FROM molecules WHERE dictionary_source LIKE 'radar-core process%'")
    conn.close()
    print(f"пересобрано записей буфера: {n}", file=sys.stderr)
    report = core_client.process(None, db=args.db)
    print(f"process: {report['processed']} записей, молекул новых {report['molecules_created']}, событий {report['events_created']}", file=sys.stderr)
    import seed_analyst
    seed_analyst.main(["--db", str(args.db)])
    return 0


def search_molecule(term: str, db: Path, *, years: int = 15) -> dict:
    """Точечный поиск молекулы во всех источниках (срез manual-<молекула>-<дата>) + process."""
    import core_client
    import radar_db
    from adapters import ClinicalTrialsAdapter, OpenFDAAdapter, PubMedAdapter

    slug = "".join(ch for ch in term.lower() if ch.isalnum())[:30]
    conn = radar_db.connect(db)
    radar_db.apply_migrations(conn)
    sid = f"manual-{slug}-{date.today().isoformat()}"
    n = 1
    while conn.execute("SELECT 1 FROM snapshots WHERE id = ?", (sid,)).fetchone():
        n += 1
        sid = f"manual-{slug}-{date.today().isoformat()}-{n}"
    end = date.today()
    start = date(end.year - years, end.month, 1)
    with conn:
        radar_db.create_snapshot(conn, sid, kind="MANUAL", window_start=start.isoformat(), window_end=end.isoformat(),
                                 therapeutic_areas=[], snapshot_dir=f"data/snapshots/{sid}", note=f"точечный поиск молекулы «{term}»")
    common = dict(db_path=db, snapshot_id=sid, snapshot_kind="MANUAL")
    steps = [
        (ClinicalTrialsAdapter, lambda a: a.search_studies(term, page_size=100, max_pages=2)),
        (PubMedAdapter, lambda a: a.search_window(term, start, end, retmax=50)),
        (OpenFDAAdapter, lambda a: a.fetch_by_name(term)),
    ]
    for cls, call in steps:
        try:
            with cls(**common) as a:
                call(a)
        except Exception as exc:  # noqa: BLE001
            print(f"{cls.source_name}: {exc}", file=sys.stderr)
    rows = conn.execute("SELECT source, status, COALESCE(n_records, 0), error FROM source_fetches WHERE snapshot_id = ?", (sid,)).fetchall()
    final = "PARTIAL" if any(r[1] in ("FAILED", "BLOCKED") for r in rows) else "COMPLETE"
    with conn:
        radar_db.finish_snapshot(conn, sid, final, None)
    write_snapshot_meta(conn, sid)
    conn.close()
    report = core_client.process(sid, db=db)
    return {"snapshot_id": sid, "status": final, "sources": [dict(zip(("source", "status", "n", "error"), r)) for r in rows],
            "process": report}


def _search(args: argparse.Namespace) -> int:
    res = search_molecule(args.term, args.db, years=args.years)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0


def _grls_import(args: argparse.Namespace) -> int:
    import radar_db
    from adapters import GrlsAdapter

    conn = radar_db.connect(args.db)
    radar_db.apply_migrations(conn)
    sid = f"manual-grls-{date.today().isoformat()}"
    exists = conn.execute("SELECT 1 FROM snapshots WHERE id = ?", (sid,)).fetchone()
    conn.close()
    with GrlsAdapter(db_path=args.db, snapshot_id=sid if not exists else None, snapshot_kind="MANUAL") as a:
        n = a.import_file(args.file)
    print(f"ГРЛС: импортировано строк: {n}", file=sys.stderr)
    return 0 if n else 1


def _export(args: argparse.Namespace) -> int:
    import core_client
    import release_export

    report = core_client.release(args.date_from, args.date_to, args.top, db=args.db)
    for f in release_export.write_release(report, args.db):
        print(f)
    return 0


def main(argv: list[str] | None = None) -> int:
    import radar_db

    ap = argparse.ArgumentParser(prog="radar-ingest",
                                 description="Сбор данных «Радара перспективных лекарственных молекул»")
    ap.add_argument("--db", type=Path, default=radar_db.DEFAULT_DB)
    sub = ap.add_subparsers(dest="command", required=True)

    seed = sub.add_parser("seed", help="импорт эталонного справочника РПЖ (все 7 листов) в SQLite")
    seed.add_argument("--xlsx", type=Path, default=seed_prostate.DEFAULT_XLSX)
    seed.add_argument("--pathway", type=Path, default=seed_prostate.DEFAULT_PATHWAY)
    seed.add_argument("--reset", action="store_true")

    weekly = sub.add_parser("run-weekly", help="еженедельный сбор: реестры → буфер → process → release → выгрузки → хуки")
    weekly.add_argument("--days", type=int, default=30, help="ретроспективное окно, дней")
    weekly.add_argument("--to", help="конец окна YYYY-MM-DD (по умолчанию сегодня)")
    weekly.add_argument("--areas", nargs="+", default=DEFAULT_AREAS)
    weekly.add_argument("--sources", nargs="+", default=DEFAULT_SOURCES)
    weekly.add_argument("--max-pages", type=int, default=3, help="страниц CT.gov по 100 КИ на область")
    weekly.add_argument("--top", type=int, default=5)
    weekly.add_argument("--no-llm", action="store_true", help="не вызывать LLM-экстрактор")
    weekly.add_argument("--offline", action="store_true", help="не ходить в сеть")

    grls = sub.add_parser("grls-import", help="импорт ручной выгрузки ГРЛС (.xlsx/.csv)")
    grls.add_argument("--file", type=Path, required=True)

    srch = sub.add_parser("search", help="точечный поиск молекулы: CT.gov + PubMed + FDA → срез manual-… → process")
    srch.add_argument("--term", required=True)
    srch.add_argument("--years", type=int, default=15)
    sub.add_parser("restore", help="восстановить срезы из data/snapshots/<id>/ в БД без сети")
    sub.add_parser("rebuild", help="пересобрать буфер и канонические таблицы из сохранённых срезов (без сети)")

    exp = sub.add_parser("export", help="выпуск за окно → .md, .json и .xlsx в data/exports/")
    exp.add_argument("--from", dest="date_from", required=True)
    exp.add_argument("--to", dest="date_to", required=True)
    exp.add_argument("--top", type=int, default=5)

    args = ap.parse_args(argv)
    if args.command == "seed":
        forwarded = ["--db", str(args.db), "--xlsx", str(args.xlsx), "--pathway", str(args.pathway)]
        return seed_prostate.main(forwarded + (["--reset"] if args.reset else []))
    if args.command == "run-weekly":
        return _run_weekly(args)
    if args.command == "grls-import":
        return _grls_import(args)
    if args.command == "export":
        return _export(args)
    if args.command == "rebuild":
        return _rebuild(args)
    if args.command == "restore":
        return _restore(args)
    if args.command == "search":
        return _search(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
