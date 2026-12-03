import argparse
import importlib.util
import json
import pathlib
import subprocess
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SOURCE_ENGINE = HERE.parent / "canonical" / "scripts" / "rewrite_html_title_text.py"
ENGINE = HERE / "rewrite_html_title_text.py" if (HERE / "rewrite_html_title_text.py").is_file() else SOURCE_ENGINE
spec = importlib.util.spec_from_file_location("rewrite_html_title_text", ENGINE)
rewrite = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rewrite)


def args(mode, **overrides):
    values = {
        "mode": mode,
        "scope": "all",
        "services": "",
        "cities": "",
        "from_suffix": "",
        "to_suffix": "",
        "report": "reports/rewrite.md",
    }
    values.update(overrides)
    return argparse.Namespace(**values)


class RewriteHtmlTitleTextTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = pathlib.Path(self.tmp.name)
        self.root = self.base / "repo"
        self.root.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rel, title, bom=False, crlf=False):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        text = f"<html>\r\n<head>\r\n<title>{title}</title>\r\n</head>\r\n<body>keep</body>\r\n</html>\r\n"
        if not crlf:
            text = text.replace("\r\n", "\n")
        data = text.encode("utf-8")
        if bom:
            data = b"\xef\xbb\xbf" + data
        path.write_bytes(data)
        return path

    def plan(self, mode, rels, **overrides):
        return rewrite.build_rows(self.root, set(rels), args(mode, **overrides))

    def test_replace_suffix_is_exact_and_trailing(self):
        self.write("artikel/a.html", "Panduan Kaca - Oxygen Sandbox")
        self.write("artikel/b.html", "Oxygen Sandbox - Panduan Kaca")
        rows = self.plan(
            "replace_suffix",
            {"artikel/a.html", "artikel/b.html"},
            from_suffix="- Oxygen Sandbox",
            to_suffix="- Kaca.co.id",
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["new_title"], "Panduan Kaca - Kaca.co.id")

    def test_dedupe_brand_only_collapses_repeated_suffix(self):
        self.write("a.html", "Kaca Tempered - Kaca.co.id - Kaca.co.id")
        self.write("b.html", "Kaca Tempered - Kaca.co.id")
        rows = self.plan("dedupe_brand", {"a.html", "b.html"})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["new_title"], "Kaca Tempered - Kaca.co.id")

    def test_service_city_rewrite_preserves_display_words_and_removes_pipe(self):
        self.write(
            "curtain-wall-banjar.html",
            "Curtain Wall di Banjar #1 | Kontraktor Pemasangan - Kaca.co.id - Kaca.co.id",
        )
        self.write("index.html", "Kontraktor Kaca #1 Indonesia - Kaca.co.id")
        rows = self.plan(
            "service_city_pipe",
            {"curtain-wall-banjar.html", "index.html"},
            scope="service_city",
            services="curtain-wall",
            cities="banjar",
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            rows[0]["new_title"],
            "Kontraktor Pemasangan Curtain Wall di Banjar #1 - Kaca.co.id",
        )

    def test_enforce_brand_appends_and_dedupes(self):
        self.write("a.html", "2 Jenis Kaca Anti Pecah")
        self.write("b.html", "Kaca Tempered - Kaca.co.id - Kaca.co.id")
        self.write("c.html", "Kaca Film - Kaca.co.id")
        rows = self.plan("enforce_brand", {"a.html", "b.html", "c.html"})
        by_path = {row["path"]: row["new_title"] for row in rows}
        self.assertEqual(by_path["a.html"], "2 Jenis Kaca Anti Pecah - Kaca.co.id")
        self.assertEqual(by_path["b.html"], "Kaca Tempered - Kaca.co.id")
        self.assertNotIn("c.html", by_path)

    def test_apply_preserves_bom_crlf_and_outside_bytes(self):
        path = self.write(
            "a.html",
            "Panduan Kaca - Oxygen Sandbox",
            bom=True,
            crlf=True,
        )
        before = path.read_bytes()
        rows = self.plan(
            "replace_suffix",
            {"a.html"},
            from_suffix="- Oxygen Sandbox",
            to_suffix="- Kaca.co.id",
        )
        self.assertTrue(rewrite.rewrite_file(self.root, rows[0]))
        after = path.read_bytes()
        self.assertTrue(after.startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"\r\n", after)
        self.assertIn(b"<body>keep</body>", after)
        self.assertIn(b"Panduan Kaca - Kaca.co.id", after)
        self.assertNotEqual(before, after)

    def test_verify_rejects_unexpected_changed_path(self):
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        subprocess.run(["git", "config", "user.name", "test"], cwd=self.root, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=self.root, check=True)
        self.write("a.html", "Kaca - Oxygen Sandbox")
        subprocess.run(["git", "add", "-A"], cwd=self.root, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "baseline"], cwd=self.root, check=True)
        rows = self.plan(
            "replace_suffix",
            {"a.html"},
            from_suffix="- Oxygen Sandbox",
            to_suffix="- Kaca.co.id",
        )
        self.assertTrue(rewrite.rewrite_file(self.root, rows[0]))
        manifest = self.base / "manifest.json"
        rewrite.write_manifest(manifest, rows, "reports/rewrite.md")
        self.assertTrue(rewrite.verify(self.root, manifest))
        self.assertEqual(
            rewrite.main(["--root", str(self.root), "--verify", "--manifest", str(manifest)]),
            0,
        )
        self.write("unexpected.html", "unexpected")
        self.assertFalse(rewrite.verify(self.root, manifest))
        self.assertEqual(
            rewrite.main(["--root", str(self.root), "--verify", "--manifest", str(manifest)]),
            1,
        )


    def test_report_escapes_pipe_in_old_title(self):
        rows = [{
            "path": "curtain-wall-banjar.html",
            "old_title": "Curtain Wall di Banjar #1 | Kontraktor Pemasangan - Kaca.co.id",
            "new_title": "Kontraktor Pemasangan Curtain Wall di Banjar #1 - Kaca.co.id",
        }]
        report = rewrite.build_report(rows, "service_city_pipe", False)
        self.assertIn("#1 \\| Kontraktor Pemasangan", report)

    def test_main_enforces_count_and_dry_run_leaves_html_unchanged(self):
        path = self.write("a.html", "Kaca - Oxygen Sandbox")
        before = path.read_bytes()
        base = [
            "--root", str(self.root),
            "--mode", "replace_suffix",
            "--from-suffix", "- Oxygen Sandbox",
            "--to-suffix", "- Kaca.co.id",
            "--report", "reports/rewrite.md",
            "--manifest", str(self.base / "manifest.json"),
            "--allow-untracked",
        ]
        self.assertEqual(rewrite.main(base + ["--expected-changes", "2"]), 3)
        self.assertEqual(rewrite.main(base + ["--expected-changes", "1"]), 0)
        self.assertEqual(path.read_bytes(), before)

    def test_manifest_normalizes_dot_prefixed_report_path(self):
        self.write("a.html", "Kaca - Oxygen Sandbox")
        manifest = self.base / "manifest.json"
        code = rewrite.main([
            "--root", str(self.root),
            "--mode", "replace_suffix",
            "--from-suffix", "- Oxygen Sandbox",
            "--to-suffix", "- Kaca.co.id",
            "--expected-changes", "1",
            "--report", "./reports/rewrite.md",
            "--manifest", str(manifest),
            "--allow-untracked",
        ])
        self.assertEqual(code, 0)
        self.assertIn("reports/rewrite.md", json.loads(manifest.read_text(encoding="utf-8"))["changed_paths"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
