"""Локальное веб-демо «Радара перспективных лекарственных молекул».

Работает полностью офлайн: БД ``data/radar.db`` открывается только на чтение,
расчёты выполняет ``radar-core`` (подпроцесс с ``--json``), никаких CDN и
внешних шрифтов. Стандартная библиотека Python, без зависимостей.

Запуск: ``python radar-ui/app.py [--port 8765] [--db data/radar.db]``

Страницы: ``/`` — радар (выпуск, досье, экономика); ``/pathway`` — схема маршрута РПЖ.
API: ``/api/windows``, ``/api/release``, ``/api/molecule/<id>``, ``/api/scenarios``,
``/api/simulate``, ``/api/node/<id>``, ``/api/stats``.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import threading
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parents[1]
UI = Path(__file__).resolve().parent
PATHWAY = UI / "pathway_interactive.html"
STATIC = UI / "static"

sys.path.insert(0, str(ROOT / "radar-ingest"))
sys.path.insert(0, str(UI))
import core_client  # noqa: E402

DEFAULT_DB = core_client.DEFAULT_DB

_cache: dict[tuple, object] = {}
_lock = threading.Lock()
EXAMPLE_CARD = ROOT / "data" / "reference" / "customer" / "Карточка препарата Пример.xlsx"


class Jobs:
    """Фоновые задачи (сбор данных, поиск молекулы): одна за раз, журнал виден в интерфейсе."""

    def __init__(self) -> None:
        self.current: dict | None = None
        self.lock = threading.Lock()

    def start(self, name: str, fn) -> dict:
        import contextlib
        import io

        with self.lock:
            if self.current and self.current["status"] == "running":
                return {"error": f"уже выполняется: {self.current['name']}"}
            job = {"name": name, "status": "running", "log": "", "result": None}
            self.current = job

        def run() -> None:
            buf = io.StringIO()
            try:
                with contextlib.redirect_stderr(buf), contextlib.redirect_stdout(buf):
                    job["result"] = fn()
                job["status"] = "done"
            except Exception as exc:  # noqa: BLE001
                job["status"] = "failed"
                buf.write(chr(10) + f"Ошибка: {exc}")
            job["log"] = buf.getvalue()[-6000:]
            _cache.clear()

        threading.Thread(target=run, daemon=True).start()
        return job


JOBS = Jobs()


def connect(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def rows(conn: sqlite3.Connection, sql: str, args: tuple = ()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, args)]


def node_payload(conn: sqlite3.Connection, node_id: str) -> dict | None:
    node = conn.execute("SELECT node_id, node_kind, label, sublabel, disease_state FROM cohort_nodes WHERE node_id = ?", (node_id,)).fetchone()
    if node is None:
        return None
    trials = []
    for t in conn.execute(
        "SELECT id, acronym, phase, experimental_arm, control_arm, source_url FROM trials WHERE cohort_node_id = ? AND registry = 'REFERENCE' ORDER BY id",
        (node_id,),
    ):
        eps = conn.execute(
            "SELECT endpoint_code, progression_kind, status, value, ci_low, ci_high FROM trial_endpoints "
            "WHERE trial_id = ? AND endpoint_code IN ('PFS', 'OS') ORDER BY endpoint_code DESC", (t["id"],)
        ).fetchall()
        trials.append({**dict(t), "endpoints": [dict(e) for e in eps]})
    radar = rows(conn, """
        SELECT t.id, t.registry_id, t.phase, t.overall_status, t.cohort_status, t.cohort_rule, t.source_url,
               m.canonical_id, m.inn, m.modality
        FROM trials t LEFT JOIN molecules m ON m.canonical_id = t.canonical_molecule_id
        WHERE t.cohort_node_id = ? AND t.registry <> 'REFERENCE' ORDER BY t.phase DESC, t.id LIMIT 40""", (node_id,))
    return {"node": dict(node), "trials": trials, "radar_trials": radar}


def molecule_payload(conn: sqlite3.Connection, mol: str) -> dict | None:
    m = conn.execute("SELECT * FROM molecules WHERE canonical_id = ?", (mol,)).fetchone()
    if m is None:
        return None
    trials = rows(conn, """
        SELECT t.id, t.registry, t.registry_id, t.acronym, t.title, t.phase, t.overall_status, t.why_stopped, t.sponsor,
               t.disease_area, t.disease_state, t.population, t.experimental_arm, t.control_arm, t.cohort_node_id,
               t.cohort_status, t.cohort_rule, t.n_enrolled, t.countries_json, t.event_date, t.publication_date,
               t.load_date, t.source_url, t.comparability_note, c.label AS cohort_label
        FROM trials t LEFT JOIN cohort_nodes c ON c.node_id = t.cohort_node_id
        WHERE t.canonical_molecule_id = ? OR t.id IN (SELECT trial_id FROM trial_molecules WHERE canonical_molecule_id = ?)
        ORDER BY CASE t.phase WHEN 'PHASE3' THEN 0 WHEN 'PHASE2_3' THEN 1 WHEN 'PHASE2' THEN 2 WHEN 'PHASE1_2' THEN 3 ELSE 4 END, t.id""",
        (mol, mol))
    for t in trials:
        t["countries"] = json.loads(t.pop("countries_json") or "[]")
        t["endpoints"] = rows(conn, """
            SELECT endpoint_code, progression_kind, endpoint_label_raw, status, value, unit, ci_low, ci_high,
                   median_experimental, median_control, median_unit, quote, parse_rule, data_kind, source_url
            FROM trial_endpoints WHERE trial_id = ? ORDER BY endpoint_code""", (t["id"],))
        t["role"] = conn.execute("SELECT arm_role FROM trial_molecules WHERE trial_id = ? AND canonical_molecule_id = ?", (t["id"], mol)).fetchone()
        t["role"] = t["role"][0] if t["role"] else ("EXPERIMENTAL" if t["registry"] == "REFERENCE" else None)
    links = rows(conn, """
        SELECT l.name_raw, l.match_rule, l.match_key, l.created_new, s.source, s.external_id, r.source_url
        FROM molecule_links l JOIN staged_records s ON s.id = l.staged_record_id JOIN raw_records r ON r.id = s.raw_record_id
        WHERE l.canonical_molecule_id = ? ORDER BY l.match_rule, s.source LIMIT 60""", (mol,))
    rf = conn.execute("SELECT * FROM rf_context WHERE canonical_molecule_id = ?", (mol,)).fetchone()
    regs = rows(conn, """
        SELECT r.id, r.inn_or_regimen, r.product_details, r.indication_text, r.grls_status, r.grls_status_raw, r.source_note, r.check_date
        FROM rf_registrations r JOIN rf_registration_molecules x ON x.registration_id = r.id WHERE x.canonical_molecule_id = ?""", (mol,))
    analyst = rows(conn, "SELECT * FROM analyst_inputs WHERE canonical_molecule_id = ?", (mol,))
    scenarios = rows(conn, """SELECT scenario_id, cohort_name FROM assumptions
        WHERE json_extract(extra_json, '$.canonical_molecule_id') = ? ORDER BY scenario_id""", (mol,))
    epi = rows(conn, """SELECT year, indicator_code, indicator_label, value, count_unit, source_table, source_url
        FROM rf_epidemiology ORDER BY year DESC, indicator_code""") if any(t["disease_area"] == "oncology/prostate" for t in trials) else []
    md = dict(m)
    md["dev_codes"] = json.loads(md.pop("dev_codes_json") or "[]")
    md["synonyms"] = json.loads(md.pop("synonyms_json") or "[]")
    md["in_reference"] = not (md["dictionary_source"] or "").startswith("radar-core process")
    return {
        "molecule": md, "trials": trials, "dedup_log": links, "rf_context": dict(rf) if rf else None,
        "rf_registrations": regs, "analyst_inputs": analyst, "scenarios": scenarios, "epidemiology": epi,
    }


def cached(key: tuple, fn):
    with _lock:
        if key in _cache:
            return _cache[key]
    value = fn()
    with _lock:
        _cache[key] = value
    return value


class Handler(BaseHTTPRequestHandler):
    def __init__(self, *args, db: Path, **kwargs):
        self.db = db
        super().__init__(*args, **kwargs)

    def send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def json(self, obj, code: int = 200) -> None:
        self.send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def annotate(self, report: dict) -> dict:
        """Поля только для интерфейса (не часть контракта): область ведущего КИ и «есть в эталоне»."""
        with connect(self.db) as conn:
            for c in report["candidates"]:
                mol = c["canonical_molecule_id"]
                row = conn.execute("""SELECT disease_area FROM trials WHERE canonical_molecule_id = ?
                    ORDER BY CASE phase WHEN 'PHASE3' THEN 0 WHEN 'PHASE2_3' THEN 1 WHEN 'PHASE2' THEN 2 ELSE 3 END LIMIT 1""", (mol,)).fetchone()
                src = conn.execute("SELECT dictionary_source FROM molecules WHERE canonical_id = ?", (mol,)).fetchone()
                c["ui"] = {"area": row[0] if row else "", "in_reference": bool(src) and not src[0].startswith("radar-core process")}
        return report

    def do_POST(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        path = unquote(url.path)
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        import card_io

        try:
            if path == "/api/card/import":
                name = unquote(self.headers.get("X-Filename") or "card.xlsx")
                if name == "__example__":
                    src = EXAMPLE_CARD
                else:
                    imports = core_client.radar_db.DATA_DIR / "imports"
                    imports.mkdir(parents=True, exist_ok=True)
                    src = imports / Path(name).name
                    src.write_bytes(body)
                out = core_client.radar_db.DATA_DIR / "exports" / f"card_{Path(src).stem}_radar.xlsx"
                res = card_io.process_card(src, out, self.db)
                return self.json(res)
            if path == "/api/search":
                term = json.loads(body or b"{}").get("term", "").strip()
                if len(term) < 3:
                    return self.json({"error": "введите МНН или код разработки (≥ 3 символов)"}, 400)
                import cli
                job = JOBS.start(f"поиск «{term}»", lambda: cli.search_molecule(term, self.db))
                return self.json({k: v for k, v in job.items() if k != "result"} if "error" not in job else job)
            if path == "/api/update":
                opts = json.loads(body or b"{}")
                import cli
                argv = ["--db", str(self.db), "run-weekly", "--days", str(int(opts.get("days", 30))), "--no-llm"]
                job = JOBS.start("еженедельный сбор", lambda: cli.main(argv))
                return self.json({k: v for k, v in job.items() if k != "result"} if "error" not in job else job)
        except Exception as exc:  # noqa: BLE001
            return self.json({"error": str(exc)}, 500)
        self.json({"error": "не найдено"}, 404)

    def do_GET(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        path = unquote(url.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if path in ("/", "/index.html"):
            return self.send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path.startswith("/static/"):
            f = (STATIC / path.removeprefix("/static/")).resolve()
            if STATIC.resolve() in f.parents and f.is_file():
                ctype = {"js": "text/javascript", "css": "text/css"}.get(f.suffix.lstrip("."), "application/octet-stream")
                return self.send(200, f.read_bytes(), f"{ctype}; charset=utf-8")
            return self.json({"error": "нет файла"}, 404)
        if path == "/pathway":
            if not PATHWAY.exists():
                return self.send(500, "Сначала выполните python radar-ui/build_pathway.py".encode(), "text/plain; charset=utf-8")
            return self.send(200, PATHWAY.read_bytes(), "text/html; charset=utf-8")
        if path == "/api/job":
            return self.json(JOBS.current or {})
        if path == "/api/file":
            f = Path(q.get("path", "")).resolve()
            allowed = core_client.radar_db.DATA_DIR.resolve()
            if allowed in f.parents and f.is_file():
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{__import__('urllib.parse').parse.quote(f.name)}")
                data = f.read_bytes()
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            return self.json({"error": "файл вне папки данных"}, 403)
        if not self.db.exists():
            return self.json({"error": f"нет БД {self.db}; запустите radar-ingest/cli.py seed --reset"}, 503)
        try:
            if path == "/api/release":
                key = ("release", q.get("from"), q.get("to"), q.get("top", "10"), self.db.stat().st_mtime)
                return self.json(cached(key, lambda: self.annotate(core_client.release(q["from"], q["to"], int(q.get("top", "10")), db=self.db))))
            if path == "/api/simulate":
                num = lambda k, t=float: t(q[k]) if q.get(k) not in (None, "") else None  # noqa: E731
                return self.json(core_client.simulate(q.get("scenario", "CASE_EXAMPLE"), price=num("price"), share=num("share"),
                                                      launch_year=num("launch_year", int), db=self.db))
        except core_client.CoreError as exc:
            return self.json({"error": str(exc)}, 500)
        with connect(self.db) as conn:
            if path == "/api/windows":
                snaps = rows(conn, """SELECT s.id, s.kind, s.window_start, s.window_end, s.status, s.created_at, s.note,
                    (SELECT COUNT(*) FROM raw_records r WHERE r.snapshot_id = s.id) AS n_raw
                    FROM snapshots s ORDER BY s.created_at""")
                fetches = rows(conn, "SELECT snapshot_id, source, status, n_records, error FROM source_fetches ORDER BY id")
                return self.json({"snapshots": snaps, "fetches": fetches})
            if path == "/api/scenarios":
                return self.json(rows(conn, "SELECT scenario_id, cohort_name, data_kind, source_note, extra_json FROM assumptions WHERE price_rub IS NOT NULL ORDER BY scenario_id"))
            if path.startswith("/api/molecule/"):
                p = molecule_payload(conn, path.removeprefix("/api/molecule/"))
                return self.json(p) if p else self.json({"error": "молекула не найдена"}, 404)
            if path == "/api/stats":
                tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name <> 'schema_migrations' ORDER BY name")]
                return self.json({t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables})
            if path == "/api/nodes":
                return self.json(rows(conn, "SELECT node_id, node_kind, label, disease_state FROM cohort_nodes ORDER BY node_id"))
            if path.startswith("/api/node/"):
                payload = node_payload(conn, path.removeprefix("/api/node/"))
                return self.json(payload) if payload else self.json({"error": "узел не найден"}, 404)
        self.json({"error": "не найдено"}, 404)

    def log_message(self, fmt, *args):  # тише в консоли
        pass


def main() -> None:
    ap = argparse.ArgumentParser(description="Локальное демо «Радара»")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), partial(Handler, db=args.db))
    print(f"Радар: http://{args.host}:{args.port}/  (БД {args.db}, только чтение)")
    server.serve_forever()


if __name__ == "__main__":
    main()
