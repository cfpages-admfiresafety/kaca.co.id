import importlib.util
import json
import pathlib
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SOURCE_ENGINE = HERE.parent / "canonical" / "scripts" / "index_status_reconcile.py"
ENGINE = HERE / "index_status_reconcile.py" if (HERE / "index_status_reconcile.py").is_file() else SOURCE_ENGINE
spec = importlib.util.spec_from_file_location("index_status_reconcile", ENGINE)
rec = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rec)


class NormalizeTest(unittest.TestCase):
    def test_indexed(self):
        bucket, route, *_ = rec.normalize_state("Submitted and indexed")
        self.assertEqual(bucket, "INDEXED")

    def test_crawled_not_indexed(self):
        bucket, route, owner, sev, _ = rec.normalize_state("Crawled - currently not indexed")
        self.assertEqual(bucket, "CRAWLED_NOT_INDEXED")
        self.assertEqual(sev, "high")

    def test_noindex(self):
        self.assertEqual(rec.normalize_state("Excluded by 'noindex' tag")[0], "EXCLUDED")

    def test_duplicate_canonical(self):
        self.assertEqual(rec.normalize_state("Duplicate, Google chose different canonical than user")[0], "DUPLICATE_CANONICAL")

    def test_unknown_falls_back(self):
        self.assertEqual(rec.normalize_state("something new")[0], "OTHER")


class ReconcileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_reconcile_queue_and_drift(self):
        ledger = {"schema": rec.LEDGER_SCHEMA, "urls": {"/a": {"first_seen": "2026-12-01T00:00:00Z", "coverage": {"bucket": "UNKNOWN"}}}}
        coverage = {"site": "https://kaca.co.id", "checked": "2026-12-08", "urls": {
            "/a": {"state": "Submitted and indexed"},
            "https://kaca.co.id/b": {"state": "Crawled - currently not indexed"},
            "/c": {"state": "Excluded by 'noindex' tag"},
        }}
        queue, drift, summary = rec.reconcile(coverage, ledger)
        self.assertEqual(summary["checked"], 3)
        self.assertEqual(summary["indexed"], 1)
        buckets = {q["url"]: q["bucket"] for q in queue}
        self.assertEqual(buckets["/b"], "CRAWLED_NOT_INDEXED")
        self.assertEqual(buckets["/c"], "EXCLUDED")
        self.assertIn("/b", ledger["urls"])
        self.assertEqual(ledger["urls"]["/b"]["coverage"]["bucket"], "CRAWLED_NOT_INDEXED")
        self.assertEqual(drift[0]["from"], "UNKNOWN")

    def test_ledger_key_normalizes_absolute(self):
        self.assertEqual(rec.ledger_key("https://kaca.co.id/berita/"), "/berita/")
        self.assertEqual(rec.ledger_key("/berita/"), "/berita/")
        self.assertEqual(rec.ledger_key("berita"), "/berita")

    def test_report_and_main(self):
        cov = self.root / "coverage.json"
        cov.write_text(json.dumps({"site": "https://kaca.co.id", "urls": {"/a": {"state": "Soft 404"}}}), encoding="utf-8")
        ledger = self.root / "data" / "index-ledger.json"
        queue_out = self.root / "remediation.json"
        report = self.root / "reports" / "index-status.md"
        rc = rec.main(["reconcile", "--coverage", str(cov), "--ledger", str(ledger), "--queue-out", str(queue_out), "--report", str(report), "--site", "https://kaca.co.id"])
        self.assertEqual(rc, 0)
        self.assertTrue(ledger.is_file())
        items = json.loads(queue_out.read_text(encoding="utf-8"))["items"]
        self.assertEqual(items[0]["bucket"], "SOFT_404")
        self.assertIn("# Index Status Reconcile", report.read_text(encoding="utf-8"))

    def test_verify(self):
        self.assertEqual(rec.main(["verify"]), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)