"""Общий слой записи в SQLite для ``radar-ingest`` (контракт с ``radar-core``).

Все Python-модули пишут в БД только через этот файл:

* миграции ``migrations/NNN_*.sql`` применяются по порядку с проверкой SHA-256
  (тот же список, что ``MIGRATIONS`` в ``radar-core/src/db.rs``);
* сборщик пишет ``snapshots``, ``raw_records``, ``source_fetches`` и
  ``staged_records`` (статус ``PENDING``); канонические таблицы (``molecules``,
  ``trials``, ``events`` …) заполняет ``radar-core process``;
* формат ``staged_records.normalized_json`` — ``contracts/staged_record.schema.json``;
  здесь только быстрые структурные проверки, полная проверка — ``radar-core validate``.

Пример::

    conn = radar_db.connect(path)
    radar_db.apply_migrations(conn)
    with conn:
        radar_db.create_snapshot(conn, "weekly-2026-11-30", kind="WEEKLY", window_start="2026-10-31",
                                 window_end="2026-11-30", therapeutic_areas=["oncology/prostate"])
        raw_id = radar_db.insert_raw_record(conn, snapshot_id="weekly-2026-11-30", source="ctgov",
                                            external_id="NCT01234567", payload=study_json,
                                            source_url="https://clinicaltrials.gov/study/NCT01234567",
                                            event_date="2026-11", publication_date="2026-11-20")
        radar_db.stage_record(conn, raw_id, normalized)
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = ROOT / "migrations"
# Рабочие данные (БД, срезы, выгрузки). В десктоп-приложении — папка пользователя
# (RADAR_DATA_DIR), код и справочники при этом остаются в каталоге программы.
DATA_DIR = Path(os.environ.get("RADAR_DATA_DIR") or ROOT / "data")
DEFAULT_DB = DATA_DIR / "radar.db"

# (версия, файл). Новая миграция — новая строка здесь и в radar-core/src/db.rs.
MIGRATIONS: list[tuple[int, str]] = [
    (1, "001_init.sql"),
    (2, "002_staging.sql"),
    (3, "003_process.sql"),
]

CONTRACT_VERSION = 1

TABLES = [
    "snapshots", "raw_records", "sources", "entity_sources", "molecules", "cohort_nodes", "trials", "trial_endpoints",
    "trial_molecules", "events", "rf_context", "rf_registrations", "rf_registration_molecules", "rf_epidemiology",
    "endpoint_definitions", "reference_rules", "reference_notes", "pe_example_cells", "assumptions",
    "source_fetches", "staged_records", "molecule_links",
]

SNAPSHOT_KINDS = {"REFERENCE", "WEEKLY", "MANUAL"}
SNAPSHOT_STATUSES = {"IN_PROGRESS", "COMPLETE", "FAILED", "PARTIAL"}
FETCH_STATUSES = {"OK", "EMPTY", "FAILED", "BLOCKED", "SKIPPED_OFFLINE", "NOT_IMPLEMENTED"}
RECORD_KINDS = {
    "TRIAL": "trial",
    "REGULATORY_ACTION": "regulatory",
    "PUBLICATION": "publication",
    "RF_REGISTRATION": "rf_registration",
}
EXTRACTOR_KINDS = {"DETERMINISTIC", "LLM", "MANUAL"}

_PARTIAL_DATE = re.compile(r"^\d{4}(-(0[1-9]|1[0-2])(-(0[1-9]|[12]\d|3[01]))?)?$")
_LOAD_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2})?)?$")


class SchemaError(RuntimeError):
    """БД не соответствует миграциям этого репозитория."""


class ContractError(ValueError):
    """Запись нарушает контракт данных (см. contracts/README.md)."""


# --- время и хеши ------------------------------------------------------------------


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_json(obj: Any) -> str:
    """Детерминированная сериализация: одинаковый объект → одинаковый текст и хеш."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def is_partial_date(value: str | None) -> bool:
    """'YYYY', 'YYYY-MM' или календарно корректная 'YYYY-MM-DD'."""
    if value is None:
        return True
    if not isinstance(value, str) or not _PARTIAL_DATE.match(value):
        return False
    if len(value) == 10:
        try:
            date.fromisoformat(value)
        except ValueError:
            return False
    return True


def is_load_date(value: str) -> bool:
    if not isinstance(value, str) or not _LOAD_DATE.match(value):
        return False
    try:
        date.fromisoformat(value[:10])
    except ValueError:
        return False
    return True


# --- подключение и миграции -------------------------------------------------------------


def connect(path: Path | str = DEFAULT_DB, *, readonly: bool = False) -> sqlite3.Connection:
    path = Path(path)
    if readonly:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def migration_files() -> list[tuple[int, str, bytes]]:
    out = []
    for version, name in MIGRATIONS:
        p = MIGRATIONS_DIR / name
        if not p.exists():
            raise SchemaError(f"нет файла миграции {p}")
        out.append((version, name, p.read_bytes()))
    return out


def schema_fingerprint() -> str:
    """SHA-256 от строк '<version>:<sha256 файла>\\n' — то же, что radar_core::db::schema_fingerprint."""
    joined = "".join(f"{v}:{sha256_hex(data)}\n" for v, _, data in migration_files())
    return sha256_hex(joined.encode("utf-8"))


def applied_migrations(conn: sqlite3.Connection) -> dict[int, str]:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'").fetchone():
        return {}
    return dict(conn.execute("SELECT version, sha256 FROM schema_migrations").fetchall())


def apply_migrations(conn: sqlite3.Connection, applied_by: str = "radar-ingest") -> list[int]:
    """Применяет недостающие миграции; возвращает список применённых версий."""
    files = migration_files()
    applied = applied_migrations(conn)
    known = {v for v, _, _ in files}
    unknown = sorted(set(applied) - known)
    if unknown:
        raise SchemaError(f"в БД применены миграции новее этого кода: {unknown}; обновите репозиторий")
    done = []
    for version, name, data in files:
        sha = sha256_hex(data)
        if version in applied:
            if applied[version] != sha:
                raise SchemaError(
                    f"{name}: SHA-256 в БД ({applied[version][:12]}…) ≠ файла ({sha[:12]}…). "
                    "Применённые миграции не редактируются; пересоздайте БД (seed --reset) или добавьте новую миграцию"
                )
            continue
        # executescript сам завершает открытую транзакцию; миграция и запись версии — одной пачкой
        conn.executescript(
            "BEGIN;\n" + data.decode("utf-8") + "\n"
            "INSERT INTO schema_migrations (version, name, sha256, applied_at, applied_by) VALUES "
            f"({version}, '{name}', '{sha}', '{utc_now_iso()}', '{applied_by}');\nCOMMIT;"
        )
        done.append(version)
    return done


# --- запись: срезы, сырые записи, журнал источников, буфер ------------------------------


def create_snapshot(
    conn: sqlite3.Connection,
    snapshot_id: str,
    *,
    kind: str,
    therapeutic_areas: Iterable[str],
    window_start: str | None = None,
    window_end: str | None = None,
    snapshot_dir: str | None = None,
    note: str | None = None,
) -> None:
    if kind not in SNAPSHOT_KINDS:
        raise ContractError(f"kind={kind!r}: ожидается одно из {sorted(SNAPSHOT_KINDS)}")
    conn.execute(
        "INSERT INTO snapshots (id, created_at, kind, window_start, window_end, therapeutic_areas, status, snapshot_dir, note) "
        "VALUES (?, ?, ?, ?, ?, ?, 'IN_PROGRESS', ?, ?)",
        (snapshot_id, utc_now_iso(), kind, window_start, window_end, json.dumps(list(therapeutic_areas), ensure_ascii=False),
         snapshot_dir, note),
    )


def finish_snapshot(conn: sqlite3.Connection, snapshot_id: str, status: str, note: str | None = None) -> None:
    if status not in SNAPSHOT_STATUSES - {"IN_PROGRESS"}:
        raise ContractError(f"status={status!r}: ожидается COMPLETE, PARTIAL или FAILED")
    cur = conn.execute("UPDATE snapshots SET status = ?, note = coalesce(?, note) WHERE id = ?", (status, note, snapshot_id))
    if cur.rowcount != 1:
        raise ContractError(f"срез {snapshot_id!r} не найден")


def insert_raw_record(
    conn: sqlite3.Connection,
    *,
    snapshot_id: str,
    source: str,
    external_id: str,
    payload: Any,
    source_url: str,
    load_date: str | None = None,
    event_date: str | None = None,
    publication_date: str | None = None,
) -> int:
    """Сохраняет одну запись источника без изменений. Не-JSON ответ (HTML, XML) передавайте как
    ``{"content_type": "text/html", "text": "..."}``. Возвращает ``raw_records.id``."""
    load_date = load_date or utc_now_iso()
    for name, value in (("event_date", event_date), ("publication_date", publication_date)):
        if not is_partial_date(value):
            raise ContractError(f"{name}={value!r}: ожидается YYYY, YYYY-MM или YYYY-MM-DD (или None)")
    if not is_load_date(load_date):
        raise ContractError(f"load_date={load_date!r}: ожидается ISO-дата или дата-время")
    if not source_url or not source_url.strip():
        raise ContractError("source_url обязателен")
    text = canonical_json(payload)
    cur = conn.execute(
        "INSERT INTO raw_records (snapshot_id, source, external_id, raw_payload, payload_sha256, event_date, "
        "publication_date, load_date, source_url) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (snapshot_id, source, external_id, text, sha256_hex(text.encode("utf-8")), event_date, publication_date,
         load_date, source_url),
    )
    return int(cur.lastrowid)


def record_fetch(
    conn: sqlite3.Connection,
    *,
    snapshot_id: str,
    source: str,
    status: str,
    started_at: str,
    finished_at: str | None = None,
    query: str | None = None,
    http_status: int | None = None,
    n_records: int | None = None,
    snapshot_path: str | None = None,
    error: str | None = None,
) -> int:
    """Журнал обращения к источнику. Недоступность (FAILED/BLOCKED) фиксируется с текстом ошибки."""
    if status not in FETCH_STATUSES:
        raise ContractError(f"status={status!r}: ожидается одно из {sorted(FETCH_STATUSES)}")
    cur = conn.execute(
        "INSERT INTO source_fetches (snapshot_id, source, status, started_at, finished_at, query, http_status, n_records, "
        "snapshot_path, error) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (snapshot_id, source, status, started_at, finished_at or utc_now_iso(), query, http_status, n_records,
         snapshot_path, error),
    )
    return int(cur.lastrowid)


def check_staged_record(record: dict[str, Any]) -> None:
    """Быстрые структурные проверки нормализованной записи (полная — JSON Schema и radar-core validate)."""
    if not isinstance(record, dict):
        raise ContractError("нормализованная запись должна быть JSON-объектом")
    if record.get("contract_version") != CONTRACT_VERSION:
        raise ContractError(f"contract_version={record.get('contract_version')!r}, поддерживается {CONTRACT_VERSION}")
    kind = record.get("record_kind")
    if kind not in RECORD_KINDS:
        raise ContractError(f"record_kind={kind!r}: ожидается одно из {sorted(RECORD_KINDS)}")
    for k, field in RECORD_KINDS.items():
        present = record.get(field) is not None
        if present != (k == kind):
            raise ContractError(f"для record_kind={kind} должен быть заполнен только блок {RECORD_KINDS[kind]!r}")
    for name in ("event_date", "publication_date"):
        if not is_partial_date(record.get(name)):
            raise ContractError(f"{name}={record.get(name)!r}: ожидается YYYY, YYYY-MM или YYYY-MM-DD")
    if not is_load_date(record.get("load_date", "")):
        raise ContractError("load_date обязателен (ISO-дата или дата-время)")
    if not str(record.get("source_url", "")).startswith(("http://", "https://")):
        raise ContractError("source_url обязателен и должен быть http(s)-ссылкой на первоисточник")
    ex = record.get("extractor") or {}
    if ex.get("kind") not in EXTRACTOR_KINDS or not ex.get("name"):
        raise ContractError("extractor.kind и extractor.name обязательны")
    if (ex.get("kind") == "LLM") != bool(ex.get("model")):
        raise ContractError("extractor.model указывается тогда и только тогда, когда extractor.kind = LLM")
    endpoints = (record.get("trial") or {}).get("endpoints") or []
    for ep in endpoints:
        status = ep.get("status")
        numbers = [ep.get(k) for k in ("value", "ci_low", "ci_high", "median_experimental", "median_control", "denominator")]
        if status in ("NOT_EXTRACTED", "NOT_APPLICABLE") and any(v is not None for v in numbers):
            raise ContractError(f"{ep.get('endpoint_code')}: статус {status} не допускает чисел (отсутствие ≠ 0)")
        if ex.get("kind") == "LLM" and status in ("AVAILABLE", "AVAILABLE_WITH_NOT_REACHED") and not ep.get("quote"):
            raise ContractError(f"{ep.get('endpoint_code')}: значение от LLM без дословной цитаты не принимается")


def stage_record(conn: sqlite3.Connection, raw_record_id: int, record: dict[str, Any]) -> int:
    """Кладёт нормализованную запись в буфер ``staged_records`` (PENDING) для ``radar-core process``."""
    check_staged_record(record)
    row = conn.execute("SELECT snapshot_id, source, external_id FROM raw_records WHERE id = ?", (raw_record_id,)).fetchone()
    if row is None:
        raise ContractError(f"raw_record_id={raw_record_id} не найден")
    snapshot_id, source, external_id = row
    if (record["source"], record["external_id"]) != (source, external_id):
        raise ContractError(
            f"source/external_id записи ({record['source']}/{record['external_id']}) ≠ сырой записи ({source}/{external_id})"
        )
    ex = record["extractor"]
    cur = conn.execute(
        "INSERT INTO staged_records (raw_record_id, snapshot_id, source, external_id, record_kind, contract_version, "
        "extractor_kind, extractor_name, extractor_model, normalized_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (raw_record_id, snapshot_id, source, external_id, record["record_kind"], record["contract_version"], ex["kind"],
         ex["name"], ex.get("model"), canonical_json(record), utc_now_iso()),
    )
    return int(cur.lastrowid)


def table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in TABLES}
