#!/usr/bin/env python3
"""Deterministic Markdown inventory of <title> tags in tracked HTML files."""

from __future__ import annotations

import argparse
import html as html_lib
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote

MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_TITLE_CELL_CHARS = 240
IGNORED_DIRS = {".git", ".github", "node_modules", "vendor", "dist", "build"}
PLACEHOLDER_TOKENS = (
    "oxygen sandbox",
    "sandbox",
    "localhost",
    "staging",
    "untitled",
    "example domain",
    "lorem ipsum",
    "new document",
)
COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
IGNORED_BLOCK_RE = re.compile(r"<(script|style|textarea|svg)\b[^>]*>.*?</\1\s*>", re.DOTALL | re.IGNORECASE)
UNCLOSED_IGNORED_RE = re.compile(r"<(script|style|textarea|svg)\b[^>]*>.*\Z", re.DOTALL | re.IGNORECASE)
TITLE_RE = re.compile(r"<title\b[^>]*>(.*?)</title\s*>", re.DOTALL | re.IGNORECASE)
UNCLOSED_TITLE_RE = re.compile(r"<title\b[^>]*>(.*)\Z", re.DOTALL | re.IGNORECASE)
TAG_RE = re.compile(r"<[^>]+>")
HEAD_OPEN_RE = re.compile(r"<head\b", re.IGNORECASE)
HEAD_CLOSE_RE = re.compile(r"</head\s*>", re.IGNORECASE)
ISSUE_ORDER = (
    "read_error",
    "missing_title",
    "empty_title",
    "multiple_titles",
    "title_outside_head",
    "title_recovered",
    "too_short",
    "too_long",
    "missing_brand",
    "repeated_brand",
    "duplicate_title",
    "placeholder_title",
    "title_truncated",
)


def normalize_title(parts: list[str]) -> str:
    return re.sub(r"\s+", " ", "".join(parts)).strip()


def recover_titles(text: str) -> list[tuple[str, int, bool]]:
    masked = COMMENT_RE.sub(" ", text)
    masked = IGNORED_BLOCK_RE.sub(" ", masked)
    masked = UNCLOSED_IGNORED_RE.sub(" ", masked)
    matches = list(TITLE_RE.finditer(masked))
    if not matches:
        unclosed = UNCLOSED_TITLE_RE.search(masked)
        if unclosed:
            matches = [unclosed]

    recovered: list[tuple[str, int, bool]] = []
    for match in matches:
        raw = TAG_RE.sub("", match.group(1))
        title = normalize_title([html_lib.unescape(raw)])
        head_open = HEAD_OPEN_RE.search(masked, 0, match.start())
        head_close = HEAD_CLOSE_RE.search(masked, 0, match.start())
        in_head = bool(head_open and (not head_close or head_open.end() > head_close.end()))
        line = text.count("\n", 0, match.start()) + 1
        recovered.append((title, line, in_head))
    return recovered


class TitleParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.titles: list[str] = []
        self.title_lines: list[int] = []
        self.title_in_head: list[bool] = []
        self._capture: list[str] = []
        self._in_title = False
        self._in_head = False
        self._ignored_depth = 0
        self._svg_depth = 0
        self._current_in_head = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "textarea"}:
            self._ignored_depth += 1
            return
        if self._ignored_depth:
            return
        if tag == "svg":
            self._svg_depth += 1
            return
        if tag == "head":
            self._in_head = True
            return
        if tag == "title" and self._svg_depth == 0 and not self._in_title:
            self._in_title = True
            self._capture = []
            self._current_in_head = self._in_head

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "textarea"}:
            if self._ignored_depth:
                self._ignored_depth -= 1
            return
        if self._ignored_depth:
            return
        if tag == "svg":
            if self._svg_depth:
                self._svg_depth -= 1
            return
        if tag == "title" and self._in_title:
            self.titles.append(normalize_title(self._capture))
            self.title_lines.append(self.getpos()[0])
            self.title_in_head.append(self._current_in_head)
            self._in_title = False
            self._capture = []
            return
        if tag == "head":
            self._in_head = False

    def handle_data(self, data: str) -> None:
        if self._in_title and not self._ignored_depth:
            self._capture.append(data)


def discover_html_files(root: Path, allow_untracked: bool = False) -> list[Path]:
    paths: list[Path] = []
    try:
        result = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=root,
            capture_output=True,
            text=False,
            timeout=60,
            check=False,
        )
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        result = None

    if result is not None and result.returncode == 0:
        candidates = [
            Path(item.decode("utf-8", errors="surrogateescape"))
            for item in result.stdout.split(b"\0")
            if item
        ]
    elif allow_untracked:
        candidates = [p for p in root.rglob("*.html") if p.is_file()]
    else:
        raise ValueError("git ls-files is unavailable; pass --allow-untracked to scan untracked files explicitly")

    resolved_root = root.resolve()
    for candidate in candidates:
        if not candidate.name.lower().endswith(".html"):
            continue
        if any(part in IGNORED_DIRS for part in candidate.parts):
            continue
        path = root / candidate if not candidate.is_absolute() else candidate
        if path.is_symlink():
            continue
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved_root not in resolved.parents:
            continue
        if resolved.is_symlink() or not resolved.is_file():
            continue
        paths.append(path)

    return sorted(paths, key=lambda p: p.relative_to(root).as_posix())


def placeholder_issues(title: str) -> bool:
    folded = title.casefold()
    return any(re.search(r"(?<!\w)" + re.escape(token) + r"(?!\w)", folded) for token in PLACEHOLDER_TOKENS)


def scan_file(path: Path, root: Path, expected_brand: str, min_chars: int, max_chars: int) -> dict:
    relative = path.relative_to(root).as_posix()
    row = {
        "path": relative,
        "title": "",
        "chars": 0,
        "count": 0,
        "line": 0,
        "status": "REVIEW",
        "issues": ["read_error"],
    }
    try:
        raw = path.read_bytes()
        if len(raw) > MAX_FILE_BYTES:
            return row
        text = raw.decode("utf-8-sig")
        parser = TitleParser()
        parser.feed(text)
        parser.close()
    except (OSError, UnicodeError):
        return row

    titles = list(parser.titles)
    lines = list(parser.title_lines)
    in_heads = list(parser.title_in_head)
    recovered = False
    if not titles:
        fallback = recover_titles(text)
        if fallback:
            titles = [item[0] for item in fallback]
            lines = [item[1] for item in fallback]
            in_heads = [item[2] for item in fallback]
            recovered = True

    title = titles[0] if titles else ""
    issues: list[str] = []
    if not titles:
        issues.append("missing_title")
    else:
        if recovered:
            issues.append("title_recovered")
        if not title:
            issues.append("empty_title")
        if len(titles) > 1:
            issues.append("multiple_titles")
        if not all(in_heads):
            issues.append("title_outside_head")
        if min_chars and len(title) < min_chars:
            issues.append("too_short")
        if len(title) > max_chars:
            issues.append("too_long")
        folded = title.casefold()
        if expected_brand:
            brand = expected_brand.strip().casefold()
            if brand and brand not in folded:
                issues.append("missing_brand")
            if brand and folded.count(brand) > 1:
                issues.append("repeated_brand")
        if placeholder_issues(title):
            issues.append("placeholder_title")

    row.update(
        {
            "title": title,
            "chars": len(title),
            "count": len(titles),
            "line": lines[0] if lines else 0,
            "status": "PASS" if not issues else "REVIEW",
            "issues": issues,
        }
    )
    return row


def apply_duplicate_flags(rows: list[dict]) -> None:
    counts = Counter(row["title"].casefold() for row in rows if row["title"])
    for row in rows:
        if row["title"] and counts[row["title"].casefold()] > 1:
            row["issues"].append("duplicate_title")
            row["status"] = "REVIEW"
        if len(escape_markdown(row["title"])) > MAX_TITLE_CELL_CHARS:
            row["issues"].append("title_truncated")
            row["status"] = "REVIEW"
        row["issues"] = [issue for issue in ISSUE_ORDER if issue in set(row["issues"])]


def escape_markdown(value: str) -> str:
    collapsed = re.sub(r"\s+", " ", value).strip()
    return (
        collapsed.replace("\\", "\\\\")
        .replace("|", "\\|")
        .replace("`", "\\`")
        .replace("[", "\\[")
        .replace("]", "\\]")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def markdown_cell(value: str) -> str:
    escaped = escape_markdown(value)
    if len(escaped) > MAX_TITLE_CELL_CHARS:
        escaped = escaped[: MAX_TITLE_CELL_CHARS - 1].rstrip() + "…"
    return escaped or "-"


def build_report(rows: list[dict], repo: str, branch: str, expected_brand: str, min_chars: int, max_chars: int) -> str:
    total = len(rows)
    passed = sum(1 for row in rows if row["status"] == "PASS")
    review = total - passed
    issue_counts = Counter(issue for row in rows for issue in row["issues"])

    lines = [
        "# HTML Title Audit",
        "",
        f"- Repository: `{markdown_cell(repo) if repo else 'local'}`",
        f"- Branch: `{markdown_cell(branch) if branch else 'local'}`",
        "- Scope: tracked `.html` files, sorted by path",
        f"- Length rules: minimum {min_chars} characters, maximum {max_chars} characters",
        f"- Expected brand: `{markdown_cell(expected_brand) if expected_brand else 'not set'}`",
        f"- Status: `PASS` means no flagged issues; `REVIEW` means at least one flagged issue",
        "",
        "## Summary",
        "",
        "| Metric | Count |",
        "|---|---:|",
        f"| Files scanned | {total} |",
        f"| PASS | {passed} |",
        f"| REVIEW | {review} |",
        "",
        "## Issue counts",
        "",
        "| Issue | Files |",
        "|---|---:|",
    ]
    for issue in ISSUE_ORDER:
        lines.append(f"| `{issue}` | {issue_counts.get(issue, 0)} |")

    lines.extend(
        [
            "",
            "## Title inventory",
            "",
            "| File | Title | Chars | Count | Line | Status | Issues |",
            "|---|---|---:|---:|---:|---|---|",
        ]
    )
    for row in rows:
        link = quote(row["path"], safe="/-_.~")
        if repo and branch:
            file_cell = f"[{markdown_cell(row['path'])}](https://github.com/{markdown_cell(repo)}/blob/{markdown_cell(branch)}/{link})"
        else:
            file_cell = markdown_cell(row["path"])
        issues = ", ".join(f"`{issue}`" for issue in row["issues"]) or "-"
        lines.append(
            f"| {file_cell} | {markdown_cell(row['title'])} | {row['chars']} | {row['count']} | "
            f"{row['line']} | {row['status']} | {issues} |"
        )
    lines.append("")
    return "\n".join(lines)


def validate_output(root: Path, output: str) -> Path:
    candidate = Path(output)
    if candidate.is_absolute() or not candidate.as_posix().endswith(".md"):
        raise ValueError("--output must be a relative Markdown path")
    parts = candidate.parts
    if not parts or any(part in {"..", ".", ""} for part in parts) or parts[0] in IGNORED_DIRS:
        raise ValueError("--output must stay inside the repository and outside ignored directories")
    resolved_root = root.resolve()
    resolved = (root / candidate).resolve()
    if resolved_root not in resolved.parents:
        raise ValueError("--output escapes the repository root")
    return root / candidate


def write_if_changed(path: Path, content: str) -> bool:
    payload = content.encode("utf-8")
    if path.exists() and path.read_bytes() == payload:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".html-title-audit-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        os.replace(temp_name, path)
    except BaseException:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
        raise
    return True


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build a Markdown audit of HTML <title> tags")
    parser.add_argument("--root", required=True, help="Repository root to scan")
    parser.add_argument("--output", required=True, help="Relative Markdown report path")
    parser.add_argument("--repo", default="", help="owner/repository for source links")
    parser.add_argument("--branch", default="main", help="Branch name for source links")
    parser.add_argument("--expected-brand", default="", help="Optional brand that every title should contain")
    parser.add_argument("--min-chars", type=int, default=25, help="Minimum accepted title length")
    parser.add_argument("--max-chars", type=int, default=60, help="Maximum accepted title length")
    parser.add_argument("--allow-untracked", action="store_true", help="Allow filesystem fallback when git ls-files is unavailable")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        root = Path(args.root).resolve()
        if not root.is_dir():
            raise ValueError("--root must be an existing directory")
        output = validate_output(root, args.output)
        if args.min_chars < 0 or args.max_chars < 1 or args.min_chars > args.max_chars:
            raise ValueError("--min-chars and --max-chars must form a valid range")
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    try:
        files = discover_html_files(root, args.allow_untracked)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    rows = [
        scan_file(path, root, args.expected_brand, args.min_chars, args.max_chars)
        for path in files
    ]
    apply_duplicate_flags(rows)
    report = build_report(rows, args.repo, args.branch, args.expected_brand, args.min_chars, args.max_chars)
    changed = write_if_changed(output, report)
    passed = sum(1 for row in rows if row["status"] == "PASS")
    print(f"Scanned {len(rows)} HTML files; {passed} PASS, {len(rows) - passed} REVIEW; report changed={changed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
