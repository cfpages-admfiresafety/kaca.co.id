#!/usr/bin/env python3
"""Bounded, byte-preserving rewrites of HTML <title> text for kaca.co.id phases."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

IGNORED_DIRS = {".git", ".github", "node_modules", "vendor", "dist", "build"}
TITLE_RE = re.compile(r"(<title\b[^>]*>)(.*?)(</title\s*>)", re.DOTALL | re.IGNORECASE)
DOUBLE_BRAND_RE = re.compile(r"(?:\s*-\s*Kaca\.co\.id){2,}\s*$", re.IGNORECASE)
SERVICE_CITY_RE = re.compile(
    r"^(?P<service>.+?) di (?P<city>.+?) #1\s*\|\s*Kontraktor Pemasangan(?:\s*-\s*Kaca\.co\.id){0,2}\s*$",
    re.IGNORECASE,
)


def parse_csv(value: str) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for item in value.split(","):
        cleaned = item.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def discover_tracked_files(root: Path, allow_untracked: bool = False) -> set[str]:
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
        return {item.decode("utf-8", errors="surrogateescape") for item in result.stdout.split(b"\0") if item}
    if allow_untracked:
        return {
            path.relative_to(root).as_posix()
            for path in root.rglob("*.html")
            if path.is_file() and not any(part in IGNORED_DIRS for part in path.relative_to(root).parts)
        }
    raise ValueError("git ls-files is unavailable; pass --allow-untracked to scan untracked files explicitly")


def inside_root(root: Path, relative: str) -> Path:
    candidate = Path(relative)
    if candidate.is_absolute() or any(part in {"..", ""} for part in candidate.parts):
        raise ValueError(f"invalid relative path: {relative}")
    resolved = (root / candidate).resolve()
    if root.resolve() not in resolved.parents:
        raise ValueError(f"path escapes repository root: {relative}")
    return root / candidate


def normalize_title(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def transform_title(title: str, args: argparse.Namespace) -> str | None:
    if args.mode == "replace_suffix":
        suffix = args.from_suffix
        if suffix and title.casefold().endswith(suffix.casefold()):
            return normalize_title(title[: len(title) - len(suffix)] + " " + args.to_suffix)
        return None
    if args.mode == "dedupe_brand":
        if DOUBLE_BRAND_RE.search(title):
            return normalize_title(DOUBLE_BRAND_RE.sub(" - Kaca.co.id", title))
        return None
    if args.mode == "service_city_pipe":
        match = SERVICE_CITY_RE.match(title)
        if not match:
            return None
        return f"Kontraktor Pemasangan {match.group('service').strip()} di {match.group('city').strip()} #1 - Kaca.co.id"
    if args.mode == "enforce_brand":
        if DOUBLE_BRAND_RE.search(title):
            return normalize_title(DOUBLE_BRAND_RE.sub(" - Kaca.co.id", title))
        if not title.casefold().endswith(" - kaca.co.id"):
            return f"{title} - Kaca.co.id"
        return None
    raise ValueError(f"unsupported mode: {args.mode}")


def build_rows(root: Path, tracked: set[str], args: argparse.Namespace) -> list[dict]:
    allowed_paths = None
    if args.scope == "service_city":
        services = parse_csv(args.services)
        cities = parse_csv(args.cities)
        allowed_paths = {f"{service}-{city}.html" for service in services for city in cities}
    rows: list[dict] = []
    for relative in sorted(tracked):
        if not relative.endswith(".html") or any(part in IGNORED_DIRS for part in Path(relative).parts):
            continue
        if allowed_paths is not None and relative not in allowed_paths:
            continue
        path = root / relative
        if path.is_symlink() or not path.is_file():
            continue
        try:
            raw = path.read_bytes()
            if len(raw) > 8 * 1024 * 1024:
                continue
            text = raw.decode("utf-8-sig")
        except (OSError, UnicodeError):
            continue
        matches = list(TITLE_RE.finditer(text))
        if len(matches) != 1:
            continue
        old_title = normalize_title(matches[0].group(2))
        new_title = transform_title(old_title, args)
        if new_title is None or new_title == old_title:
            continue
        rows.append({"path": relative, "old_title": old_title, "new_title": new_title})
    return rows


def rewrite_file(root: Path, row: dict) -> bool:
    path = root / row["path"]
    raw = path.read_bytes()
    text = raw.decode("utf-8-sig")
    matches = list(TITLE_RE.finditer(text))
    if len(matches) != 1 or normalize_title(matches[0].group(2)) != row["old_title"]:
        return False
    match = matches[0]
    updated = text[: match.start()] + match.group(1) + row["new_title"] + match.group(3) + text[match.end():]
    payload = (b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b"") + updated.encode("utf-8")
    fd, temp_name = tempfile.mkstemp(prefix=".title-rewrite-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        os.replace(temp_name, path)
    except BaseException:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
        raise
    return True


def write_if_changed(path: Path, content: str) -> bool:
    payload = content.encode("utf-8")
    if path.exists() and path.read_bytes() == payload:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".title-rewrite-report-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        os.replace(temp_name, path)
    except BaseException:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
        raise
    return True


def cell(value: str) -> str:
    return value.replace("\\", "\\\\").replace("|", "\\|").replace("`", "\\`")


def build_report(rows: list[dict], mode: str, applied: bool) -> str:
    lines = [
        "# HTML Title Rewrite Report",
        "",
        f"- Mode: `{mode}`",
        f"- Applied: `{str(applied).lower()}`",
        f"- Changed files: {len(rows)}",
        "",
        "| File | Old title | New title |",
        "|---|---|---|",
    ]
    for row in rows:
        lines.append(f"| `{cell(row['path'])}` | `{cell(row['old_title'])}` | `{cell(row['new_title'])}` |")
    lines.append("")
    return "\n".join(lines)


def write_manifest(path: Path, rows: list[dict], report: str) -> None:
    payload = {"changed_paths": sorted({row["path"] for row in rows} | {report})}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def verify(root: Path, manifest_path: Path) -> bool:
    allowed = set(json.loads(manifest_path.read_text(encoding="utf-8"))["changed_paths"])
    result = subprocess.run(
        ["git", "-c", "status.renames=false", "status", "--porcelain=v1", "--untracked-files=all", "-z"],
        cwd=root,
        capture_output=True,
        text=False,
        timeout=60,
        check=False,
    )
    if result.returncode != 0:
        print("error: git status failed during verification", file=sys.stderr)
        return False
    changed = {
        item[3:].decode("utf-8", errors="surrogateescape")
        for item in result.stdout.split(b"\0")
        if len(item) > 3
    }
    unexpected = sorted(changed - allowed)
    if unexpected:
        print(f"error: unexpected changed paths: {', '.join(unexpected[:20])}", file=sys.stderr)
        return False
    print(f"verified {len(allowed) - 1} rewritten titles; no unexpected changed paths")
    return True


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    parser.add_argument("--mode", choices=["replace_suffix", "dedupe_brand", "service_city_pipe", "enforce_brand"])
    parser.add_argument("--scope", default="all", choices=["all", "service_city"])
    parser.add_argument("--services", default="")
    parser.add_argument("--cities", default="")
    parser.add_argument("--from-suffix", default="")
    parser.add_argument("--to-suffix", default="")
    parser.add_argument("--expected-changes", type=int)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--report", default="reports/html-title-rewrite-report.md")
    parser.add_argument("--allow-untracked", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        root = Path(args.root).resolve()
        if not root.is_dir():
            raise ValueError("--root must be an existing directory")
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.verify:
        return 0 if verify(root, Path(args.manifest)) else 1
    if not args.mode or args.expected_changes is None:
        print("error: --mode and --expected-changes are required unless --verify is used", file=sys.stderr)
        return 2
    try:
        report_path = inside_root(root, args.report)
        if not args.report.endswith(".md"):
            raise ValueError("--report must be a Markdown path")
        if args.expected_changes < 0:
            raise ValueError("--expected-changes must be non-negative")
        if args.mode == "replace_suffix" and (not args.from_suffix or not args.to_suffix):
            raise ValueError("replace_suffix requires --from-suffix and --to-suffix")
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        tracked = discover_tracked_files(root, args.allow_untracked)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    rows = build_rows(root, tracked, args)
    if len(rows) != args.expected_changes:
        print(f"error: expected {args.expected_changes} title changes, found {len(rows)}", file=sys.stderr)
        return 3
    applied = False
    if args.apply:
        for row in rows:
            if not rewrite_file(root, row):
                print(f"error: title drift or missing title for {row['path']}", file=sys.stderr)
                return 1
        applied = True
    write_if_changed(report_path, build_report(rows, args.mode, applied))
    write_manifest(Path(args.manifest), rows, report_path.relative_to(root).as_posix())
    print(f"mode={args.mode} changes={len(rows)} applied={str(applied).lower()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
