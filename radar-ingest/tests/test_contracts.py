"""Контракты обмена: фикстуры ↔ JSON Schema (сгенерированы из Rust) ↔ radar_db ↔ radar-core validate.

Запуск: ``python -m unittest discover -s radar-ingest/tests``
Нужен пакет ``jsonschema`` (``pip install -e radar-ingest[dev]``).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import radar_db  # noqa: E402

try:
    import jsonschema
except ImportError:  # pragma: no cover
    jsonschema = None

ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = ROOT / "contracts"
FIXTURES = CONTRACTS / "fixtures"
SCHEMAS = {
    "staged_": "staged_record.schema.json",
    "release_": "release_report.schema.json",
    "simulate_": "simulate_report.schema.json",
    "hook_": "hook_payload.schema.json",
    "scoring_input": "scoring_input.schema.json",
    "score_report": "score_report.schema.json",
}


def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def validator(schema_name: str):
    schema = load(CONTRACTS / "schema" / schema_name)
    cls = jsonschema.validators.validator_for(schema)
    cls.check_schema(schema)
    return cls(schema, format_checker=cls.FORMAT_CHECKER)


def core_binary() -> Path | None:
    exe = "radar-core.exe" if os.name == "nt" else "radar-core"
    for profile in ("debug", "release"):
        p = ROOT / "radar-core" / "target" / profile / exe
        if p.exists():
            return p
    return None


@unittest.skipIf(jsonschema is None, "нужен jsonschema: pip install -e radar-ingest[dev]")
class FixturesMatchSchemas(unittest.TestCase):
    def test_every_valid_fixture_matches_its_schema(self):
        seen = 0
        for prefix, schema_name in SCHEMAS.items():
            v = validator(schema_name)
            for f in sorted(FIXTURES.glob(f"{prefix}*.json")):
                with self.subTest(fixture=f.name):
                    errors = sorted(v.iter_errors(load(f)), key=lambda e: list(e.path))
                    self.assertEqual([], [f"{list(e.path)}: {e.message}" for e in errors])
                    seen += 1
        self.assertGreaterEqual(seen, 10)

    def test_staged_fixtures_pass_python_checks(self):
        for f in sorted(FIXTURES.glob("staged_*.json")):
            with self.subTest(fixture=f.name):
                radar_db.check_staged_record(load(f))

    def test_invalid_fixtures_are_rejected_by_schema_or_checks(self):
        v = validator("staged_record.schema.json")
        files = sorted(FIXTURES.glob("invalid_staged_*.json"))
        self.assertTrue(files)
        for f in files:
            with self.subTest(fixture=f.name):
                rec = load(f)
                schema_ok = v.is_valid(rec)
                try:
                    radar_db.check_staged_record(rec)
                    checks_ok = True
                except radar_db.ContractError:
                    checks_ok = False
                self.assertFalse(schema_ok and checks_ok, "невалидная фикстура принята")

    def test_unknown_field_rejected_by_schema(self):
        rec = load(FIXTURES / "staged_trial_ctgov.json")
        rec["trial"]["n_patients"] = 10
        self.assertFalse(validator("staged_record.schema.json").is_valid(rec))


class RadarDbWriteContract(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "radar.db"
        self.conn = radar_db.connect(self.db)
        radar_db.apply_migrations(self.conn)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def fill(self):
        snap = "weekly-2026-11-30"
        with self.conn:
            radar_db.create_snapshot(self.conn, snap, kind="WEEKLY", therapeutic_areas=["oncology/prostate"],
                                     window_start="2026-10-31", window_end="2026-11-30",
                                     snapshot_dir="data/snapshots/2026-11-30/")
            radar_db.record_fetch(self.conn, snapshot_id=snap, source="chictr", status="BLOCKED",
                                  started_at=radar_db.utc_now_iso(), error="CAPTCHA; обход не выполняется")
            for f in sorted(FIXTURES.glob("staged_*.json")):
                rec = load(f)
                raw_id = radar_db.insert_raw_record(
                    self.conn, snapshot_id=snap, source=rec["source"], external_id=rec["external_id"],
                    payload={"synthetic": True, "fixture": f.name}, source_url=rec["source_url"],
                    event_date=rec["event_date"], publication_date=rec["publication_date"], load_date=rec["load_date"],
                )
                radar_db.stage_record(self.conn, raw_id, rec)
            radar_db.finish_snapshot(self.conn, snap, "PARTIAL", note="chictr заблокирован")

    def test_migrations_idempotent_and_fingerprinted(self):
        self.assertEqual(radar_db.apply_migrations(self.conn), [])
        self.assertEqual(set(radar_db.applied_migrations(self.conn)), {v for v, _ in radar_db.MIGRATIONS})
        self.assertEqual(len(radar_db.schema_fingerprint()), 64)

    def test_checksum_drift_is_detected(self):
        self.conn.execute("UPDATE schema_migrations SET sha256 = ? WHERE version = 2", ("0" * 64,))
        with self.assertRaises(radar_db.SchemaError):
            radar_db.apply_migrations(self.conn)

    def test_staging_roundtrip(self):
        self.fill()
        counts = radar_db.table_counts(self.conn)
        n = len(list(FIXTURES.glob("staged_*.json")))
        self.assertEqual((counts["raw_records"], counts["staged_records"], counts["source_fetches"]), (n, n, 1))
        self.assertEqual(self.conn.execute("SELECT DISTINCT status FROM staged_records").fetchall(), [("PENDING",)])

    def test_writer_rejects_contract_violations(self):
        rec = load(FIXTURES / "staged_trial_ctgov.json")
        with self.conn:
            radar_db.create_snapshot(self.conn, "s", kind="MANUAL", therapeutic_areas=[])
            raw_id = radar_db.insert_raw_record(self.conn, snapshot_id="s", source="ctgov", external_id="NCT99990001",
                                                payload={}, source_url=rec["source_url"])
        for mutate in (
            lambda r: r["trial"]["endpoints"][0].update(value=0, unit="HR"),     # 0 вместо «не извлечено»
            lambda r: r.update(publication_date="2026-13"),                       # некорректная дата
            lambda r: r["extractor"].update(kind="LLM"),                          # LLM без модели
            lambda r: r.update(external_id="NCT00000000"),                        # не та сырая запись
        ):
            bad = json.loads(json.dumps(rec))
            mutate(bad)
            with self.subTest(bad=bad.get("external_id")), self.assertRaises(radar_db.ContractError):
                radar_db.stage_record(self.conn, raw_id, bad)
        with self.assertRaises(radar_db.ContractError):
            radar_db.record_fetch(self.conn, snapshot_id="s", source="jrct", status="DOWN", started_at="2026-11-30")

    @unittest.skipIf(core_binary() is None, "radar-core не собран: cargo build --manifest-path radar-core/Cargo.toml")
    def test_radar_core_accepts_what_python_wrote(self):
        self.fill()
        self.conn.commit()
        out = subprocess.run([str(core_binary()), "--db", str(self.db), "validate", "--json"],
                             capture_output=True, text=True, encoding="utf-8")
        rep = json.loads(out.stdout)
        errors = [i for i in rep["issues"] if i["severity"] == "ERROR"]
        self.assertEqual(errors, [])
        self.assertEqual(rep["schema_sha256"], radar_db.schema_fingerprint())
        self.assertEqual(dict(rep["checked"])["staged_contract"], len(list(FIXTURES.glob("staged_*.json"))))


if __name__ == "__main__":
    unittest.main()
