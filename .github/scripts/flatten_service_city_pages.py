#!/usr/bin/env python3
"""Flatten exact service-city index.html files into root-level .html files."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

REDIRECT_START = "# START canonical service-city redirects"
REDIRECT_END = "# END canonical service-city redirects"
IGNORED_DIRS = {".git", ".github", "node_modules", "vendor", "dist", "build"}
SLUG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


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
            for path in root.rglob("*")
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


def build_rows(root: Path, tracked: set[str], services: list[str], cities: list[str]) -> list[dict]:
    rows: list[dict] = []
    for slug in services + cities:
        if not SLUG_RE.fullmatch(slug):
            raise ValueError(f"invalid service or city slug: {slug}")
    for service in sorted(services, key=len, reverse=True):
        for city in cities:
            slug = f"{service}-{city}"
            source = f"{slug}/index.html"
            target = f"{slug}.html"
            inside_root(root, source)
            inside_root(root, target)
            source_path = root / source
            target_path = root / target
            source_exists = source in tracked or source_path.is_file()
            target_exists = target in tracked or target_path.is_file()
            status = "planned"
            reason = "source page flattened to root .html"

            if source_exists and target_exists:
                status, reason = "blocked", "source and target both exist"
            elif not source_exists and target_exists:
                status, reason = "already_moved", "target already present"
            elif not source_exists:
                status, reason = "blocked", "neither source nor target exists"

            if source_exists:
                extra = sorted(
                    path for path in tracked if path.startswith(f"{slug}/") and path != source
                )
                if extra:
                    status, reason = "blocked", f"source directory has extra tracked files: {', '.join(extra[:3])}"
                if source_path.is_symlink() or (source_path.exists() and not source_path.is_file()):
                    status, reason = "blocked", "source is not a regular file"
            if target_path.is_symlink() or (target_path.exists() and not target_path.is_file()):
                status, reason = "blocked", "target is not a regular file"

            rows.append(
                {
                    "slug": slug,
                    "service": service,
                    "city": city,
                    "source": source,
                    "target": target,
                    "status": status,
                    "reason": reason,
                }
            )
    return sorted(rows, key=lambda row: row["slug"])


def redirect_block(rows: list[dict]) -> str:
    lines = [REDIRECT_START]
    for row in rows:
        slug = row["slug"]
        lines.append(f"/{slug} /{slug}.html 301")
        lines.append(f"/{slug}/ /{slug}.html 301")
        lines.append(f"/{slug}/index.html /{slug}.html 301")
    lines.append(REDIRECT_END)
    return "\n".join(lines) + "\n"


def upsert_redirects(existing: str, block: str) -> str:
    newline = "\r\n" if "\r\n" in existing else "\n"
    normalized_block = block.replace("\n", newline)
    while True:
        start = existing.find(REDIRECT_START)
        end = existing.find(REDIRECT_END, start + len(REDIRECT_START)) if start != -1 else -1
        if start == -1 or end == -1:
            break
        existing = existing[:start] + existing[end + len(REDIRECT_END):]
    before = existing.strip("\r\n")
    return (before + newline + normalized_block if before else normalized_block)


def write_if_changed(path: Path, content: str) -> bool:
    payload = content.encode("utf-8")
    if path.exists() and path.read_bytes() == payload:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".flatten-service-city-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        os.replace(temp_name, path)
    except BaseException:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
        raise
    return True


def apply_plan(root: Path, rows: list[dict], redirects_path: Path, block: str) -> bool:
    for row in rows:
        if row["status"] != "planned":
            continue
        result = subprocess.run(
            ["git", "mv", "--", row["source"], row["target"]],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if result.returncode != 0:
            print(f"error: git mv failed for {row['source']}: {result.stderr.strip()}", file=sys.stderr)
            return False
        row["status"] = "moved"
    existing = redirects_path.read_text(encoding="utf-8") if redirects_path.exists() else ""
    write_if_changed(redirects_path, upsert_redirects(existing, block))
    return True


def build_report(rows: list[dict], mode: str, expected: int) -> str:
    counts = {status: sum(1 for row in rows if row["status"] == status) for status in ("planned", "moved", "already_moved", "blocked")}
    lines = [
        "# Service City Flatten Report",
        "",
        f"- Mode: `{mode}`",
        f"- Expected slugs: {expected}",
        f"- Planned: {counts['planned']}",
        f"- Moved: {counts['moved']}",
        f"- Already moved: {counts['already_moved']}",
        f"- Blocked: {counts['blocked']}",
        "- Scope: exact service-plus-city allowlist only; no other page content is edited",
        "",
        "| Slug | Source | Target | Service | City | Status | Reason |",
        "|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        lines.append(
            f"| `{row['slug']}` | `{row['source']}` | `{row['target']}` | `{row['service']}` | "
            f"`{row['city']}` | {row['status']} | {row['reason']} |"
        )
    lines.append("")
    return "\n".join(lines)


def write_manifest(path: Path, rows: list[dict], report: str, redirects: str) -> None:
    payload = {
        "moves": [
            {"source": row["source"], "target": row["target"]}
            for row in rows
            if row["status"] in {"planned", "moved", "already_moved"}
        ],
        "allowed_paths": sorted(
            {row["source"] for row in rows}
            | {row["target"] for row in rows}
            | {report, redirects}
        ),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def verify(root: Path, manifest_path: Path) -> bool:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    allowed = set(manifest["allowed_paths"])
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
    for move in manifest["moves"]:
        if (root / move["source"]).exists():
            print(f"error: source still exists: {move['source']}", file=sys.stderr)
            return False
        if not (root / move["target"]).is_file():
            print(f"error: target missing: {move['target']}", file=sys.stderr)
            return False
    print(f"verified {len(manifest['moves'])} flattened pages; changed paths stay inside the exact allowlist")
    return True


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, help="Repository root")
    parser.add_argument("--services", default="", help="Comma-separated service slugs")
    parser.add_argument("--cities", default="", help="Comma-separated city slugs")
    parser.add_argument("--expected-count", type=int, default=0, help="Required exact matrix size")
    parser.add_argument("--apply", action="store_true", help="Perform the moves and redirect update")
    parser.add_argument("--verify", action="store_true", help="Verify postconditions against a manifest")
    parser.add_argument("--manifest", required=True, help="Manifest path; may be outside the repository")
    parser.add_argument("--report", default="reports/service-city-flatten-report.md", help="Relative Markdown report path")
    parser.add_argument("--redirects-path", default="_redirects", help="Relative Cloudflare Pages redirects file")
    parser.add_argument("--allow-untracked", action="store_true", help="Allow filesystem fallback when git ls-files is unavailable")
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

    services = parse_csv(args.services)
    cities = parse_csv(args.cities)
    if not services or not cities:
        print("error: --services and --cities are required", file=sys.stderr)
        return 2
    expected = len(services) * len(cities)
    if args.expected_count < 1:
        print("error: --expected-count must be positive", file=sys.stderr)
        return 2
    if args.expected_count != expected:
        print(f"error: service/city matrix is {expected}, expected {args.expected_count}", file=sys.stderr)
        return 2
    try:
        report_path = inside_root(root, args.report)
        redirects_path = inside_root(root, args.redirects_path)
        if not args.report.endswith(".md"):
            raise ValueError("--report must be a Markdown path")
        if Path(args.redirects_path).name != "_redirects":
            raise ValueError("--redirects-path must be a file named _redirects")
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    try:
        tracked = discover_tracked_files(root, args.allow_untracked)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    try:
        rows = build_rows(root, tracked, services, cities)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    blocked = [row for row in rows if row["status"] == "blocked"]
    mode = "plan"
    if args.apply:
        if blocked:
            print(f"error: {len(blocked)} blocked slug(s); refusing to apply", file=sys.stderr)
        elif not apply_plan(root, rows, redirects_path, redirect_block(rows)):
            return 1
        else:
            mode = "applied"

    write_if_changed(report_path, build_report(rows, mode, expected))
    write_manifest(Path(args.manifest), rows, args.report, args.redirects_path)
    planned = sum(1 for row in rows if row["status"] == "planned")
    moved = sum(1 for row in rows if row["status"] == "moved")
    already = sum(1 for row in rows if row["status"] == "already_moved")
    print(f"matrix={expected} planned={planned} moved={moved} already_moved={already} blocked={len(blocked)} mode={mode}")
    return 3 if blocked else 0


if __name__ == "__main__":
    raise SystemExit(main())
