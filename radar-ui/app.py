"""Локальное веб-демо «Радара» (заготовка Этапа 1).

Работает полностью офлайн на ``data/radar.db`` (только чтение), без сторонних
зависимостей. Этап 6 расширит его до выбора периода среза, списка кандидатов,
досье и ползунков пересчёта через ``radar-core simulate``.

Запуск: ``python radar-ui/app.py [--port 8765] [--db data/radar.db]``
Маршруты: ``/`` — интерактивная схема; ``/api/stats``; ``/api/nodes``; ``/api/node/<id>``.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
UI = Path(__file__).resolve().parent
DEFAULT_DB = ROOT / "data" / "radar.db"
PATHWAY = UI / "pathway_interactive.html"


def connect(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def node_payload(conn: sqlite3.Connection, node_id: str) -> dict | None:
    node = conn.execute("SELECT node_id, node_kind, label, sublabel, disease_state FROM cohort_nodes WHERE node_id = ?", (node_id,)).fetchone()
    if node is None:
        return None
    trials = []
    for t in conn.execute(
        "SELECT id, acronym, phase, experimental_arm, control_arm, source_url FROM trials WHERE cohort_node_id = ? ORDER BY id", (node_id,)
    ):
        eps = conn.execute(
            "SELECT endpoint_code, progression_kind, status, value, ci_low, ci_high FROM trial_endpoints "
            "WHERE trial_id = ? AND endpoint_code IN ('PFS', 'OS') ORDER BY endpoint_code DESC", (t["id"],)
        ).fetchall()
        trials.append({**dict(t), "endpoints": [dict(e) for e in eps]})
    return {"node": dict(node), "trials": trials}


class Handler(BaseHTTPRequestHandler):
    def __init__(self, *args, db: Path, **kwargs):
        self.db = db
        super().__init__(*args, **kwargs)

    def send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def json(self, obj, code: int = 200) -> None:
        self.send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self) -> None:  # noqa: N802
        path = unquote(self.path.split("?", 1)[0])
        if path in ("/", "/index.html"):
            if not PATHWAY.exists():
                return self.send(500, "Сначала выполните python radar-ui/build_pathway.py".encode(), "text/plain; charset=utf-8")
            return self.send(200, PATHWAY.read_bytes(), "text/html; charset=utf-8")
        if not self.db.exists():
            return self.json({"error": f"нет БД {self.db}; запустите radar-ingest/seed_prostate.py"}, 503)
        with connect(self.db) as conn:
            if path == "/api/stats":
                tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name <> 'schema_migrations' ORDER BY name")]
                return self.json({t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables})
            if path == "/api/nodes":
                return self.json([dict(r) for r in conn.execute("SELECT node_id, node_kind, label, disease_state FROM cohort_nodes ORDER BY node_id")])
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
