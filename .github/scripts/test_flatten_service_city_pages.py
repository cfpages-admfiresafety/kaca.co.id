import importlib.util
import json
import pathlib
import subprocess
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SOURCE_ENGINE = HERE.parent / "canonical" / "scripts" / "flatten_service_city_pages.py"
ENGINE = HERE / "flatten_service_city_pages.py" if (HERE / "flatten_service_city_pages.py").is_file() else SOURCE_ENGINE
spec = importlib.util.spec_from_file_location("flatten_service_city_pages", ENGINE)
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)


class FlattenServiceCityPagesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = pathlib.Path(self.tmp.name)
        self.root = self.base / "repo"
        self.root.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rel, text="<html></html>"):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def git(self, *args):
        result = subprocess.run(
            ["git", "-c", "core.autocrlf=false", *args],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def init_repo(self):
        self.git("init", "-q")
        self.git("config", "user.name", "test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "baseline")

    def test_parse_csv_trims_and_deduplicates(self):
        self.assertEqual(audit.parse_csv(" a, b ,,a "), ["a", "b"])

    def test_rows_match_only_exact_service_city_slugs(self):
        tracked = {
            "curtain-wall-bandung/index.html",
            "kaca-tempered-jakarta-barat/index.html",
            "kanopi-kaca-spider-bandung/index.html",
            "curtain-wall/index.html",
            "berita/index.html",
            "artikel/apa-itu-kaca-film.html",
            "index.html",
            "curtain-wall-bandung/extra.html",
        }
        rows = audit.build_rows(
            self.root,
            tracked,
            ["curtain-wall", "kaca-tempered", "kanopi-kaca", "kanopi-kaca-spider"],
            ["bandung", "jakarta-barat"],
        )
        by_slug = {row["slug"]: row for row in rows}
        self.assertEqual(by_slug["curtain-wall-bandung"]["status"], "blocked")
        self.assertIn("extra tracked files", by_slug["curtain-wall-bandung"]["reason"])
        self.assertEqual(by_slug["kaca-tempered-jakarta-barat"]["status"], "planned")
        self.assertEqual(by_slug["kanopi-kaca-spider-bandung"]["status"], "planned")
        self.assertEqual(by_slug["kanopi-kaca-spider-bandung"]["service"], "kanopi-kaca-spider")
        self.assertEqual(by_slug["kanopi-kaca-jakarta-barat"]["status"], "blocked")
        self.assertEqual(len(rows), 8)

    def test_target_collision_blocks(self):
        self.write("kaca-tempered-bandung/index.html")
        self.write("kaca-tempered-bandung.html")
        rows = audit.build_rows(self.root, {"kaca-tempered-bandung/index.html", "kaca-tempered-bandung.html"}, ["kaca-tempered"], ["bandung"])
        self.assertEqual(rows[0]["status"], "blocked")
        self.assertIn("both exist", rows[0]["reason"])

    def test_redirect_block_upsert_is_idempotent(self):
        block = audit.redirect_block([{"slug": "kaca-tempered-bandung"}])
        first = audit.upsert_redirects("# keep me\n", block)
        second = audit.upsert_redirects(first, block)
        self.assertEqual(first, second)
        self.assertIn("# keep me", first)
        self.assertEqual(first.count("/kaca-tempered-bandung/ /kaca-tempered-bandung 301"), 1)

    def test_apply_and_verify_allow_only_expected_paths(self):
        self.write("kaca-tempered-bandung/index.html", "<title>Bandung</title>")
        self.write("kaca-tempered-jakarta/index.html", "<title>Jakarta</title>")
        self.write("artikel/keep.html", "<title>Keep</title>")
        self.init_repo()
        tracked = audit.discover_tracked_files(self.root)
        rows = audit.build_rows(self.root, tracked, ["kaca-tempered"], ["bandung", "jakarta"])
        block = audit.redirect_block(rows)
        self.assertTrue(audit.apply_plan(self.root, rows, self.root / "_redirects", block))

        manifest_path = self.base / "manifest.json"
        audit.write_manifest(manifest_path, rows, "reports/flatten.md", "_redirects")
        self.assertTrue((self.root / "kaca-tempered-bandung.html").is_file())
        self.assertFalse((self.root / "kaca-tempered-bandung/index.html").exists())
        self.assertTrue(audit.verify(self.root, manifest_path))

        self.write("artikel/unexpected.html", "<title>Unexpected</title>")
        self.assertFalse(audit.verify(self.root, manifest_path))

    def test_already_moved_rows_are_idempotent(self):
        self.write("kaca-tempered-bandung.html", "<title>Bandung</title>")
        self.init_repo()
        tracked = audit.discover_tracked_files(self.root)
        rows = audit.build_rows(self.root, tracked, ["kaca-tempered"], ["bandung"])
        self.assertEqual(rows[0]["status"], "already_moved")
        report = audit.build_report(rows, "applied", 1)
        self.assertIn("- Already moved: 1", report)
        self.assertIn("| already_moved |", report)

    def test_manifest_contains_exact_allowed_paths(self):
        rows = [{
            "slug": "kaca-tempered-bandung",
            "source": "kaca-tempered-bandung/index.html",
            "target": "kaca-tempered-bandung.html",
            "status": "planned",
        }]
        manifest_path = self.base / "manifest.json"
        audit.write_manifest(manifest_path, rows, "reports/flatten.md", "_redirects")
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(
            set(data["allowed_paths"]),
            {"kaca-tempered-bandung/index.html", "kaca-tempered-bandung.html", "reports/flatten.md", "_redirects"},
        )


    def test_duplicate_redirect_blocks_are_collapsed(self):
        block = audit.redirect_block([{"slug": "kaca-tempered-bandung"}])
        existing = f"# before\n{block}# middle\n{block}# after\n"
        result = audit.upsert_redirects(existing, block)
        self.assertEqual(result.count(audit.REDIRECT_START), 1)
        self.assertEqual(result.count("/kaca-tempered-bandung/ /kaca-tempered-bandung 301"), 1)
        self.assertIn("# before", result)
        self.assertIn("# after", result)

    def test_redirect_block_targets_clean_urls_without_loops(self):
        block = audit.redirect_block([{"slug": "kaca-tempered-bandung"}])
        self.assertIn("/kaca-tempered-bandung/ /kaca-tempered-bandung 301", block)
        self.assertNotIn(" /kaca-tempered-bandung.html 301", block)
        self.assertNotIn("/kaca-tempered-bandung /kaca-tempered-bandung 301", block)

    def test_invalid_slugs_are_rejected(self):
        with self.assertRaises(ValueError):
            audit.build_rows(self.root, set(), [".."], ["bandung"])
        with self.assertRaises(ValueError):
            audit.build_rows(self.root, set(), ["kaca-tempered"], ["../escape"])

    def test_main_rejects_html_redirect_target(self):
        self.write("kaca-tempered-bandung.html", "<title>Keep me</title>")
        self.init_repo()
        code = audit.main([
            "--root", str(self.root),
            "--services", "kaca-tempered",
            "--cities", "bandung",
            "--expected-count", "1",
            "--redirects-path", "kaca-tempered-bandung.html",
            "--report", "reports/flatten.md",
            "--manifest", str(self.base / "manifest.json"),
            "--apply",
        ])
        self.assertEqual(code, 2)
        self.assertIn("Keep me", (self.root / "kaca-tempered-bandung.html").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
