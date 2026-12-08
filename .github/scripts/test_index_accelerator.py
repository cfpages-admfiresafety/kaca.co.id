import importlib.util
import json
import pathlib
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

HERE = pathlib.Path(__file__).resolve().parent
SOURCE_ENGINE = HERE.parent / "canonical" / "scripts" / "index_accelerator.py"
ENGINE = HERE / "index_accelerator.py" if (HERE / "index_accelerator.py").is_file() else SOURCE_ENGINE
spec = importlib.util.spec_from_file_location("index_accelerator", ENGINE)
acc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(acc)


class HelperTest(unittest.TestCase):
    def test_chunked(self):
        self.assertEqual(acc.chunked([1, 2, 3, 4, 5], 2), [[1, 2], [3, 4], [5]])
        self.assertEqual(acc.chunked([], 2), [])

    def test_gen_key_shape(self):
        k = acc.gen_key()
        self.assertEqual(len(k), 32)
        self.assertRegex(k, r"^[0-9a-f]{32}$")

    def test_indexnow_payload(self):
        p = acc.build_indexnow_payload("kaca.co.id", "abc", "https://kaca.co.id/abc.txt", ["/a", "/b"])
        self.assertEqual(p["host"], "kaca.co.id")
        self.assertEqual(p["urlList"], ["/a", "/b"])
        self.assertEqual(p["keyLocation"], "https://kaca.co.id/abc.txt")


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_load_worthy_filters_and_dedupes(self):
        f = self.root / "worthy.json"
        f.write_text(json.dumps({"site": "https://kaca.co.id", "urls": [
            {"url": "/a", "verdict": "WORTHY"},
            {"url": "/a", "verdict": "WORTHY"},
            {"url": "/b", "verdict": "NOT-INDEXABLE"},
            "/c",
        ]}), encoding="utf-8")
        site, urls = acc.load_worthy(f)
        self.assertEqual(site, "https://kaca.co.id")
        self.assertEqual(urls, ["/a", "/c"])

    def test_verify_ledger(self):
        good = {"schema": acc.LEDGER_SCHEMA, "urls": {"/a": {"first_seen": "2026-12-08T00:00:00Z", "attempts": 1}}}
        self.assertTrue(acc.verify_ledger(good)["ok"])
        bad = {"schema": "wrong", "urls": "x"}
        self.assertFalse(acc.verify_ledger(bad)["ok"])
        self.assertTrue(acc.verify_ledger({"schema": acc.LEDGER_SCHEMA, "urls": {"/a": {"attempts": 1}}})["errors"])

    def test_recent_submit(self):
        ref = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)
        recent = ref - timedelta(minutes=2)
        old = ref - timedelta(minutes=30)
        entry = {"submitted": {"indexnow": recent.strftime("%Y-%m-%dT%H:%M:%SZ")}}
        self.assertTrue(acc.recent_submit(entry, "indexnow", ref))
        entry["submitted"]["indexnow"] = old.strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertFalse(acc.recent_submit(entry, "indexnow", ref))

    def test_plan_counts_batches(self):
        res = acc.plan([f"/u{i}" for i in range(3)], "https://kaca.co.id", "submit")
        self.assertEqual(res["urls"], 3)
        self.assertEqual(res["batches"], 1)
        self.assertEqual(res["host"], "kaca.co.id")


class CommandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.worthy = self.root / "worthy.json"
        self.worthy.write_text(json.dumps({"site": "https://kaca.co.id", "urls": [{"url": "/a", "verdict": "WORTHY"}, {"url": "/b", "verdict": "WORTHY"}]}), encoding="utf-8")
        self.ledger = self.root / "data" / "index-ledger.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_genkey_writes_file(self):
        out = self.root / "k.txt"
        rc = acc.main(["genkey", "--key", "deadbeefdeadbeef", "--key-out", str(out)])
        self.assertEqual(rc, 0)
        self.assertEqual(out.read_text(encoding="utf-8").strip(), "deadbeefdeadbeef")

    def test_apply_dry_run_no_ledger(self):
        rc = acc.main(["apply", "--worthy", str(self.worthy), "--dry-run", "--ledger", str(self.ledger)])
        self.assertEqual(rc, 0)
        self.assertFalse(self.ledger.exists())

    def test_apply_expected_mismatch(self):
        rc = acc.main(["apply", "--worthy", str(self.worthy), "--expected-changes", "5", "--indexnow-key", "k", "--ledger", str(self.ledger)])
        self.assertEqual(rc, 1)
        self.assertFalse(self.ledger.exists())

    def test_apply_missing_key(self):
        rc = acc.main(["apply", "--worthy", str(self.worthy), "--ledger", str(self.ledger)])
        self.assertEqual(rc, 1)

    def test_apply_writes_ledger_with_stub_transport(self):
        calls = []
        payloads = []

        def fake_post(url, payload, headers, timeout=20, retries=3):
            calls.append(url)
            payloads.append(payload)
            return {"status": 200, "ok": True}

        original = acc.http_post
        acc.http_post = fake_post
        try:
            rc = acc.main(["apply", "--worthy", str(self.worthy), "--site", "https://kaca.co.id", "--indexnow-key", "k", "--engines", "indexnow", "--ledger", str(self.ledger)])
        finally:
            acc.http_post = original
        self.assertEqual(rc, 0)
        self.assertTrue(self.ledger.is_file())
        data = json.loads(self.ledger.read_text(encoding="utf-8"))
        self.assertEqual(data["schema"], acc.LEDGER_SCHEMA)
        self.assertIn("/a", data["urls"])
        self.assertIn("indexnow", data["urls"]["/a"]["submitted"])
        self.assertGreaterEqual(len(calls), 1)
        self.assertTrue(all(u.startswith("https://kaca.co.id/") for u in payloads[0]["urlList"]))
        self.assertEqual(payloads[0]["keyLocation"], "https://kaca.co.id/k.txt")

    def test_apply_fails_when_nothing_submitted(self):
        def reject(url, payload, headers, timeout=20, retries=3):
            return {"status": 422, "ok": False}

        original = acc.http_post
        acc.http_post = reject
        try:
            rc = acc.main(["apply", "--worthy", str(self.worthy), "--site", "https://kaca.co.id", "--indexnow-key", "k", "--engines", "indexnow", "--ledger", str(self.ledger)])
        finally:
            acc.http_post = original
        self.assertEqual(rc, 1)

    def test_resolve_key_from_file(self):
        kf = self.root / "kf.txt"
        kf.write_text("filekey\n", encoding="utf-8")
        args = acc.parse_args(["apply", "--indexnow-key-file", str(kf)])
        self.assertEqual(acc.resolve_key(args), "filekey")


if __name__ == "__main__":
    unittest.main(verbosity=2)