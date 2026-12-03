"""Сбор → буфер → ядро → выгрузки, без сети.

* разбор сохранённых реальных ответов CT.gov / openFDA / PubMed в ``StagedRecord``
  проходит проверки контракта (Python) и ``radar-core validate`` (Rust);
* HTTP-слой: повторы на 429/5xx, офлайн-режим не ходит в сеть, ключ API не
  попадает в манифест (``httpx.MockTransport``);
* хуки: payload проходит JSON Schema, вебхук отправляет его, FileDrop кладёт файл атомарно;
* LLM: число, которого нет в цитате, отклоняется;
* Excel: модель с живыми формулами совпадает с ``radar-core simulate`` до 1 ₽
  (пересчёт в LibreOffice; без него тест пропускается).
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "radar-ingest"))

import radar_db  # noqa: E402
from adapters import ctgov, fda, normalize, pubmed  # noqa: E402
from adapters.base import BaseAdapter, redact_url  # noqa: E402

DATA = HERE / "data"


def core_bin() -> Path | None:
    for profile in ("release", "debug"):
        for name in ("radar-core.exe", "radar-core"):
            p = ROOT / "radar-core" / "target" / profile / name
            if p.exists():
                return p
    return None


class ParsingTests(unittest.TestCase):
    def test_ctgov_study_to_staged(self):
        study = json.loads((DATA / "ctgov_NCT06120491.json").read_text(encoding="utf-8"))
        rec = ctgov.to_staged(study, window=("2026-11-02", "2026-12-02"), load_date="2026-12-02T10:00:00+00:00")
        radar_db.check_staged_record(rec)
        t = rec["trial"]
        self.assertEqual(t["phase"], "PHASE3")  # раньше «Phase 3» не совпадало с «PHASE3» и давало UNKNOWN
        self.assertEqual(t["disease_area"], "oncology/prostate")
        self.assertEqual(t["cohort_hint"]["status"], "HYPOTHESIS")
        names = {i["name_raw"]: i["arm_role"] for i in rec["interventions"]}
        self.assertEqual(names.get("Saruparib"), "EXPERIMENTAL")
        self.assertEqual(names.get("Placebo"), "CONTROL")
        self.assertIn("China", t["countries"])
        for e in t["endpoints"]:
            self.assertEqual(e["status"], "NOT_EXTRACTED")
            self.assertIsNone(e["value"])  # отсутствие данных — null, не 0

    def test_phase_mapping(self):
        self.assertEqual(ctgov.map_phase(["PHASE1", "PHASE2"]), "PHASE1_2")
        self.assertEqual(ctgov.map_phase(["PHASE2", "PHASE3"]), "PHASE2_3")
        self.assertEqual(ctgov.map_phase(["NA"]), "NOT_APPLICABLE")
        self.assertEqual(ctgov.map_phase(["EARLY_PHASE1"]), "EARLY_PHASE1")
        self.assertEqual(ctgov.map_phase([]), "UNKNOWN")

    def test_openfda_application_to_staged(self):
        app = json.loads((DATA / "openfda_app.json").read_text(encoding="utf-8"))
        subs = [s for s in app["submissions"] if fda.classify(s)[0]]
        self.assertTrue(subs)
        action, rule = fda.classify(subs[0])
        rec = fda.to_staged(app, subs[0], action, rule, load_date="2026-12-02")
        radar_db.check_staged_record(rec)
        self.assertEqual(rec["regulatory"]["authority"], "FDA")
        self.assertRegex(rec["event_date"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertIn("ApplNo=", rec["source_url"])

    def test_openfda_classification_rules(self):
        self.assertEqual(fda.classify({"submission_type": "ORIG", "submission_status": "AP"})[0], "APPROVAL")
        self.assertEqual(fda.classify({"submission_type": "SUPPL", "submission_status": "AP", "submission_class_code": "EFFICACY"})[0], "NEW_INDICATION")
        self.assertIsNone(fda.classify({"submission_type": "SUPPL", "submission_status": "AP", "submission_class_code": "LABELING"})[0])

    def test_pubmed_article_links_registry(self):
        art = json.loads((DATA / "pubmed_article.json").read_text(encoding="utf-8"))
        rec = pubmed.to_staged(art, load_date="2026-12-02")
        radar_db.check_staged_record(rec)
        self.assertTrue(any(x.startswith("NCT") for x in rec["publication"]["linked_registry_ids"]))

    def test_dev_codes_and_isotopes(self):
        self.assertEqual(normalize.dev_codes("BAY 1841788 (darolutamide)", "JNJ-78278343"), ["BAY-1841788", "JNJ-78278343"])
        self.assertEqual(normalize.dev_codes("Lutetium Lu 177 vipivotide tetraxetan"), [])
        self.assertEqual(normalize.modality_hint("nicotinamide adenine dinucleotide")[0], None)
        self.assertEqual(normalize.modality_hint("Tirzepatide")[0], "PEPTIDE")

    @unittest.skipUnless(core_bin(), "radar-core не собран")
    def test_staged_records_pass_rust_validate(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            db = tmp / "t.db"
            conn = radar_db.connect(db)
            radar_db.apply_migrations(conn)
            with conn:
                radar_db.create_snapshot(conn, "weekly-test", kind="WEEKLY", window_start="2026-11-02",
                                         window_end="2026-12-02", therapeutic_areas=["oncology/prostate"])
                study = json.loads((DATA / "ctgov_NCT06120491.json").read_text(encoding="utf-8"))
                rec = ctgov.to_staged(study, window=("2026-11-02", "2026-12-02"))
                raw = radar_db.insert_raw_record(conn, snapshot_id="weekly-test", source="ctgov", external_id=rec["external_id"],
                                                 payload=study, source_url=rec["source_url"], event_date=rec["event_date"],
                                                 publication_date=rec["publication_date"])
                radar_db.stage_record(conn, raw, rec)
            conn.close()
            out = subprocess.run([str(core_bin()), "--db", str(db), "validate", "--json"], capture_output=True)
            self.assertEqual(out.returncode, 0, out.stdout.decode("utf-8", "replace")[-2000:])
            out = subprocess.run([str(core_bin()), "--db", str(db), "process", "--json"], capture_output=True)
            self.assertEqual(out.returncode, 0, out.stderr.decode("utf-8", "replace"))
            report = json.loads(out.stdout)
            self.assertEqual(report["processed"], 1)
            c = sqlite3.connect(db)
            mol = c.execute("SELECT canonical_molecule_id, control_arm FROM trials WHERE id = 'CTGOV:NCT06120491'").fetchone()
            self.assertEqual(mol[0], "mol_saruparib")
            self.assertIn("Placebo", mol[1])
            self.assertIsNone(c.execute("SELECT 1 FROM molecules WHERE canonical_id = 'mol_placebo'").fetchone())
            c.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class HttpTests(unittest.TestCase):
    def _adapter(self, handler, tmp: Path) -> BaseAdapter:
        class A(BaseAdapter):
            source_name = "ctgov"
        a = A(data_dir=tmp / "snap", db_path=tmp / "t.db", min_interval=0, max_retries=2)
        a._client = httpx.Client(transport=httpx.MockTransport(handler))
        return a

    def test_retry_on_429_then_success(self):
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(429, headers={"Retry-After": "0"}) if len(calls) == 1 else httpx.Response(200, json={"ok": True})

        tmp = Path(tempfile.mkdtemp())
        try:
            a = self._adapter(handler, tmp)
            self.assertEqual(a._request("GET", "https://example.test/x").json(), {"ok": True})
            self.assertEqual(len(calls), 2)
            a.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_offline_never_touches_network(self):
        a = ctgov.ClinicalTrialsAdapter(offline=True, data_dir=Path(tempfile.mkdtemp()))
        with self.assertRaises(Exception):
            a._request("GET", "https://clinicaltrials.gov/api/v2/studies")

    def test_api_key_not_in_manifest_url(self):
        self.assertNotIn("SECRET", redact_url("https://api.fda.gov/drug/drugsfda.json", {"api_key": "SECRET", "limit": 5}))


class HookTests(unittest.TestCase):
    REPORT = json.loads((ROOT / "contracts" / "fixtures" / "release_report.json").read_text(encoding="utf-8"))

    def test_payload_matches_schema(self):
        import hooks
        payload = hooks.build_payload(self.REPORT, [], snapshot_id="weekly-test", run_status="PARTIAL",
                                      sources=[{"source": "jrct", "status": "NOT_IMPLEMENTED", "n_records": 0, "error": "нет API"}])
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema не установлен")
        schema = json.loads((ROOT / "contracts" / "schema" / "hook_payload.schema.json").read_text(encoding="utf-8"))
        jsonschema.validate(payload, schema)

    def test_webhook_and_filedrop(self):
        import hooks
        sent = []
        orig = httpx.post
        httpx.post = lambda url, **kw: (sent.append(kw["json"]), httpx.Response(200, request=httpx.Request("POST", url)))[1]
        try:
            r = hooks.WebhookHook(url="https://hooks.example.test/x").send({"a": 1})
        finally:
            httpx.post = orig
        self.assertTrue(r.ok)
        self.assertEqual(sent, [{"a": 1}])
        tmp = Path(tempfile.mkdtemp())
        try:
            f = tmp / "release.md"
            f.write_text("x", encoding="utf-8")
            r = hooks.FileDropHook(tmp / "drop").send_files(f)
            self.assertTrue(r.ok)
            self.assertTrue((tmp / "drop" / "release.md").exists())
            self.assertFalse(list((tmp / "drop").glob("*.tmp")))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class LlmGuardTests(unittest.TestCase):
    def test_number_must_appear_in_quote(self):
        import llm_extractor as le
        text = "Median rPFS was 7.4 months with olaparib versus 3.6 months (HR 0.34)."
        good = {"cohort_nodes": [], "adverse_events": [], "guideline_differences": [], "competitors": [], "source_notes": [],
                "endpoints": [{"endpoint_code": "PFS", "status": "AVAILABLE", "value": 0.34, "unit": "HR", "ci_low": None, "ci_high": None,
                               "median_experimental": 7.4, "median_control": 3.6, "denominator": None,
                               "quote": "Median rPFS was 7.4 months with olaparib versus 3.6 months (HR 0.34)"}]}
        le.validate_extraction(good, source_text=text)
        bad = json.loads(json.dumps(good))
        bad["endpoints"][0]["value"] = 0.43  # подменённое число
        with self.assertRaises(le.LLMExtractionError):
            le.validate_extraction(bad, source_text=text)

    def test_no_llm_makes_no_calls(self):
        import llm_extractor as le
        self.assertIsNone(le.LLMExtractor(le.LLMConfig(base_url="http://127.0.0.1:9")).extract("text", no_llm=True))


@unittest.skipUnless(core_bin(), "radar-core не собран")
class ExcelReconcileTests(unittest.TestCase):
    def test_case_example_matches_rust(self):
        import core_client
        import release_export
        if not release_export._soffice():
            self.skipTest("LibreOffice не установлен")
        tmp = Path(tempfile.mkdtemp())
        try:
            db = tmp / "t.db"
            conn = radar_db.connect(db)
            radar_db.apply_migrations(conn)
            conn.close()
            import seed_analyst
            seed_analyst.main(["--db", str(db)])
            conn = sqlite3.connect(db)
            path = release_export.build_model(conn, "CASE_EXAMPLE", tmp / "m.xlsx")
            conn.close()
            sim = core_client.simulate("CASE_EXAMPLE", db=db)
            self.assertAlmostEqual(sim["years"][1]["company_revenue_rub"], 28_800_000, places=3)  # пример презентации
            self.assertEqual(release_export.reconcile(path, sim), [])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(core_bin(), "radar-core не собран")
class CardTests(unittest.TestCase):
    """Тестовый набор заказчика: «Карточка препарата Пример.xlsx» (ралинепаг)."""

    EXAMPLE = ROOT / "data" / "reference" / "customer" / "Карточка препарата Пример.xlsx"

    def test_read_and_recompute_customer_card(self):
        import card_io
        import core_client
        card = card_io.read_card(self.EXAMPLE)
        ci = card["card_input"]
        self.assertEqual(ci["molecule"], "ralinepag")
        self.assertEqual((ci["pool_patients"], ci["share"], ci["packs_per_patient_year"], ci["price_rub"]), (120, 0.30, 13, 350_000))
        self.assertEqual(ci["stated"]["peak_sales_mln_rub"], [84, 164, 252])
        self.assertEqual((ci["ramp_years"], ci["plateau_years"], ci["decline_rate"]), (4, 5, 0.06))
        self.assertAlmostEqual(sum(s for _, s in ci["channels"]), 1.0)
        rep = core_client.card(ci)
        status = {c["item"]: c["status"] for c in rep["checks"]}
        self.assertEqual(status["10) наши пациенты"], "OK")
        self.assertEqual(status["12) упаковок в год"], "OK")
        self.assertEqual(status["15) пиковые продажи, базовый"], "OK")
        self.assertEqual(status["15) диапазон"], "NOT_REPRODUCIBLE")
        self.assertEqual(rep["decision"], "WATCH")

    def test_exported_card_has_live_formulas(self):
        import card_io
        import core_client
        from openpyxl import load_workbook
        card = card_io.read_card(self.EXAMPLE)
        rep = core_client.card(card["card_input"])
        tmp = Path(tempfile.mkdtemp())
        try:
            out = card_io.write_card(tmp / "card.xlsx", card, rep, None)
            ws = load_workbook(out)["Карточка препарата"]
            self.assertEqual(ws["E18"].value, "=E15*E17")
            self.assertEqual(ws["E20"].value, "=E18*E19")
            self.assertTrue(str(ws["D26"].value).startswith("=TEXT("))
            # Повторный импорт выгруженной карточки даёт те же входы (формат сохраняется).
            again = card_io.read_card(out)["card_input"]
            self.assertEqual(again["pool_patients"], 120)
            self.assertEqual(again["price_rub"], 350_000)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
