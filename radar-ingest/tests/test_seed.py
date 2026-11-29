"""Проверки импорта эталона: ``python -m unittest discover -s radar-ingest/tests``."""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import seed_prostate as sp  # noqa: E402


class ParsingRules(unittest.TestCase):
    def test_single_hr_with_ci_level(self):
        p = sp.parse_time_to_event("33,0 против 14,8 мес; HR 0,47 (95% ДИ 0,39–0,55), 2017", "AVAILABLE")
        self.assertEqual((p.value, p.ci_low, p.ci_high, p.ci_level), (0.47, 0.39, 0.55, 95.0))
        self.assertEqual((p.median_experimental, p.median_control), (33.0, 14.8))

    def test_ci_level_not_invented(self):
        p = sp.parse_time_to_event("53,3 против 36,5 мес; HR 0,66 (0,56–0,78)", "AVAILABLE")
        self.assertEqual(p.value, 0.66)
        self.assertIsNone(p.ci_level)

    def test_ambiguous_hr_left_as_quote(self):
        p = sp.parse_time_to_event("ITT: HR 0,63 (95% ДИ 0,49–0,80). BRCA1/2: HR 0,52 (0,37–0,72)", "AVAILABLE")
        self.assertIsNone(p.value)
        p = sp.parse_time_to_event("HR 0,42 (0,30–0,61) комбинация и 0,63 (0,46–0,87) монотерапия", "AVAILABLE")
        self.assertIsNone(p.value)

    def test_not_reached_median_is_flag_not_zero(self):
        p = sp.parse_time_to_event("Медиана не достигнута против 25,0 мес; HR 0,54 (95% ДИ 0,41–0,71)", "AVAILABLE_WITH_NOT_REACHED")
        self.assertIsNone(p.median_experimental)
        self.assertTrue(p.median_exp_not_reached)
        self.assertEqual(p.median_control, 25.0)

    def test_not_extracted_never_parsed(self):
        p = sp.parse_time_to_event("HR 0,5 (95% ДИ 0,4–0,6)", "NOT_EXTRACTED")
        self.assertIsNone(p.value)
        self.assertIsNone(p.median_experimental)

    def test_percent_landmarks_are_not_medians(self):
        p = sp.parse_time_to_event("24-месячная rPFS 68,2% против 47,5%; HR 0,48 (95% ДИ 0,39–0,60)", "AVAILABLE")
        self.assertIsNone(p.median_experimental)
        self.assertEqual(p.value, 0.48)

    def test_progression_kinds_are_distinct(self):
        self.assertEqual(sp.map_progression_kind("rPFS"), "RPFS")
        self.assertEqual(sp.map_progression_kind("MFS — до метастазов или смерти"), "MFS")
        self.assertEqual(sp.map_progression_kind("Клиническая PFS, не rPFS"), "CLINICAL_PFS")
        with self.assertRaises(sp.SeedError):
            sp.map_progression_kind("какая-то новая точка")

    def test_unknown_values_fail_loudly(self):
        with self.assertRaises(sp.SeedError):
            sp.parse_phase("V")
        with self.assertRaises(sp.SeedError):
            sp.map_disease_state("неизвестное состояние")


class SeedDatabase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = Path(cls.tmp.name) / "radar.db"
        assert sp.main(["--db", str(cls.db), "--quiet"]) == 0
        # повторный запуск идемпотентен
        assert sp.main(["--db", str(cls.db), "--quiet"]) == 0
        cls.conn = sqlite3.connect(cls.db)

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        cls.tmp.cleanup()

    def count(self, table: str) -> int:
        return self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def test_counts_after_rerun(self):
        self.assertEqual(self.count("snapshots"), 1)
        self.assertEqual(self.count("trials"), 35)
        self.assertEqual(self.count("trial_endpoints"), 175)
        self.assertEqual(self.count("molecules"), 28)
        self.assertEqual(self.count("rf_registrations"), 17)
        self.assertEqual(self.count("rf_epidemiology"), 13)
        self.assertEqual(self.count("endpoint_definitions"), 20)
        self.assertEqual(self.count("reference_rules"), 11)

    def test_every_sheet_row_preserved(self):
        sheets = {r[0] for r in self.conn.execute(
            "SELECT DISTINCT substr(external_id, 1, instr(external_id, '!') - 1) FROM raw_records WHERE source = 'reference_xlsx'")}
        self.assertEqual(sheets, set(sp.EXPECTED_SHEETS))

    def test_invariants(self):
        for name, ok, detail in sp.invariant_checks(self.conn):
            self.assertTrue(ok, f"{name}: {detail}")


if __name__ == "__main__":
    unittest.main()
