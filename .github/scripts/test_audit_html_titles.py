import importlib.util
import pathlib
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SOURCE_ENGINE = HERE.parent / "canonical" / "scripts" / "audit_html_titles.py"
ENGINE = HERE / "audit_html_titles.py" if (HERE / "audit_html_titles.py").is_file() else SOURCE_ENGINE
spec = importlib.util.spec_from_file_location("audit_html_titles", ENGINE)
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)


class HtmlTitleAuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rel, text, bom=False, crlf=False):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        data = text.replace("\n", "\r\n" if crlf else "\n").encode("utf-8")
        if bom:
            data = b"\xef\xbb\xbf" + data
        path.write_bytes(data)
        return path

    def row(self, rel, brand="Kaca.co.id", minimum=15, maximum=60):
        return audit.scan_file(self.root / rel, self.root, brand, minimum, maximum)

    def test_normalize_title_collapses_entities_and_whitespace(self):
        parser = audit.TitleParser()
        parser.feed("<title>  Kaca &amp;   Film\nTempered  </title>")
        parser.close()
        self.assertEqual(parser.titles, ["Kaca & Film Tempered"])

    def test_bom_crlf_and_head_are_handled(self):
        self.write(
            "index.html",
            "<html>\r\n<head>\r\n<title>Kaca Tempered Bandung - Kaca.co.id</title>\r\n</head>\r\n</html>\r\n",
            bom=True,
            crlf=True,
        )
        row = self.row("index.html")
        self.assertEqual(row["title"], "Kaca Tempered Bandung - Kaca.co.id")
        self.assertEqual(row["status"], "PASS")
        self.assertNotIn("title_outside_head", row["issues"])

    def test_missing_and_empty_titles_are_flagged(self):
        self.write("missing.html", "<html><head></head><body>no title</body></html>")
        self.write("empty.html", "<html><head><title>   </title></head></html>")
        missing = self.row("missing.html")
        empty = self.row("empty.html")
        self.assertIn("missing_title", missing["issues"])
        self.assertIn("empty_title", empty["issues"])
        self.assertEqual(missing["line"], 0)

    def test_multiple_titles_and_outside_head_are_flagged(self):
        self.write("multi.html", "<html><title>First title here</title><head><title>Second title here</title></head></html>")
        row = self.row("multi.html")
        self.assertEqual(row["count"], 2)
        self.assertEqual(row["title"], "First title here")
        self.assertIn("multiple_titles", row["issues"])
        self.assertIn("title_outside_head", row["issues"])

    def test_unclosed_title_is_recovered(self):
        self.write("broken.html", "<html><head><title>Kaca Tempered Bandung - Kaca.co.id</head></html>")
        row = self.row("broken.html")
        self.assertEqual(row["title"], "Kaca Tempered Bandung - Kaca.co.id")
        self.assertIn("title_recovered", row["issues"])
        self.assertNotIn("missing_title", row["issues"])

    def test_length_brand_placeholder_and_repeat_flags(self):
        self.write("short.html", "<title>Home</title>")
        self.write("long.html", f"<title>{'A' * 61} - Kaca.co.id</title>")
        self.write("wrong.html", "<title>Panduan Kaca Film Lengkap untuk Rumah</title>")
        self.write("repeat.html", "<title>Kaca Film Terbaik - Kaca.co.id - Kaca.co.id</title>")
        self.write("staging.html", "<title>Oxygen Sandbox Kaca Film - Kaca.co.id</title>")
        self.assertIn("too_short", self.row("short.html")["issues"])
        self.assertIn("too_long", self.row("long.html")["issues"])
        self.assertIn("missing_brand", self.row("wrong.html")["issues"])
        self.assertIn("repeated_brand", self.row("repeat.html")["issues"])
        self.assertIn("placeholder_title", self.row("staging.html")["issues"])

    def test_duplicate_titles_are_flagged_across_files(self):
        self.write("a/index.html", "<head><title>Kaca Tempered Bandung - Kaca.co.id</title></head>")
        self.write("b/index.html", "<head><title>Kaca Tempered Bandung - Kaca.co.id</title></head>")
        rows = [self.row("a/index.html"), self.row("b/index.html")]
        audit.apply_duplicate_flags(rows)
        self.assertTrue(all("duplicate_title" in row["issues"] for row in rows))
        self.assertTrue(all(row["status"] == "REVIEW" for row in rows))

    def test_discovery_skips_ignored_dirs_and_symlinks(self):
        self.write("index.html", "<title>Primary page title for audit</title>")
        self.write(".github/template.html", "<title>Ignored template title</title>")
        target = self.write("target.html", "<title>Target page title for audit</title>")
        link = self.root / "link.html"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            pass
        paths = [
            path.relative_to(self.root).as_posix()
            for path in audit.discover_html_files(self.root, allow_untracked=True)
        ]
        self.assertEqual(paths, ["index.html", "target.html"])

    def test_discovery_fails_closed_without_git(self):
        self.write("index.html", "<title>Primary page title for audit</title>")
        with self.assertRaises(ValueError):
            audit.discover_html_files(self.root)

    def test_report_escapes_cells_and_links_paths(self):
        self.write(
            "folder/page (1).html",
            "<head><title>Kaca | Film &amp; &lt;Promo&gt; [2026]</title></head>",
        )
        row = self.row("folder/page (1).html")
        audit.apply_duplicate_flags([row])
        report = audit.build_report([row], "owner/repo", "main", "", 15, 60)
        self.assertIn("Kaca \\| Film & &lt;Promo&gt; \\[2026\\]", report)
        self.assertIn("blob/main/folder/page%20%281%29.html", report)
        self.assertIn("| Files scanned | 1 |", report)

    def test_write_is_idempotent(self):
        output = self.root / "reports" / "audit.md"
        self.assertTrue(audit.write_if_changed(output, "first\n"))
        self.assertFalse(audit.write_if_changed(output, "first\n"))
        self.assertTrue(audit.write_if_changed(output, "second\n"))
        self.assertEqual(output.read_text(encoding="utf-8"), "second\n")

    def test_output_validation_rejects_escape(self):
        with self.assertRaises(ValueError):
            audit.validate_output(self.root, "../escape.md")
        with self.assertRaises(ValueError):
            audit.validate_output(self.root, ".github/audit.md")
        self.assertEqual(audit.validate_output(self.root, "reports/audit.md"), self.root / "reports" / "audit.md")


if __name__ == "__main__":
    unittest.main(verbosity=2)
