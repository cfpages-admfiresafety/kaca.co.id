#!/usr/bin/env python3
"""Reconcile Google coverage states into a remediation queue and drift ledger.

Ingests a coverage JSON (one entry per URL, e.g. from the Google URL Inspection
API via gog or the CI service-account workflow), maps each coverage state to the
fix that actually resolves it (never "more pings"), updates the per-URL index
ledger, and reports drift against the previous state.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

LEDGER_SCHEMA = "index-ledger/v1"
INDEXED_STATES = {"submitted and indexed"}


def ledger_key(raw: str) -> str:
    """Site-relative path so coverage keys match the audit ledger keys."""
    if raw.startswith("http://") or raw.startswith("https://"):
        path = urlsplit(raw).path or "/"
        return path
    return raw if raw.startswith("/") else "/" + raw

STATE_ROUTES = [
    ("excluded by", "EXCLUDED", "strip noindex / unblock the URL", "index-assurance", "high"),
    ("noindex", "EXCLUDED", "strip noindex / unblock the URL", "index-assurance", "high"),
    ("duplicate, google chose different canonical", "DUPLICATE_CANONICAL", "fix canonical or consolidate with the chosen page", "html-canonical-tag-normalization", "high"),
    ("duplicate, submitted url not selected", "DUPLICATE_CANONICAL", "fix canonical or consolidate with the chosen page", "html-canonical-tag-normalization", "high"),
    ("soft 404", "SOFT_404", "fix content/status so the page is not a thin shell", "programmatic-seo", "high"),
    ("crawled - currently not indexed", "CRAWLED_NOT_INDEXED", "differentiate content, add internal links, build crawl authority", "programmatic-seo + internal-linking", "high"),
    ("discovered - currently not indexed", "DISCOVERED_NOT_INDEXED", "improve crawl budget: internal links, freshness, sitemap", "internal-linking", "medium"),
    ("url is unknown to google", "UNKNOWN", "submit via sitemap + internal links, then re-check", "index-assurance + internal-linking", "medium"),
    ("page with redirect", "REDIRECT", "point the canonical at the final URL", "html-canonical-tag-normalization", "medium"),
    ("alternate page with proper canonical tag", "ALTERNATE_OK", "none (consolidated correctly)", "-", "low"),
    ("submitted and indexed", "INDEXED", "none", "-", "none"),
]


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_state(raw: str) -> tuple[str, str, str, str, str]:
    folded = (raw or "").strip().lower()
    for needle, bucket, route, owner, severity in STATE_ROUTES:
        if needle in folded:
            return bucket, route, owner, severity, raw
    return "OTHER", "manual review", "-", "low", raw


def load_json(path: Path, default: dict) -> dict:
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            pass
    return default


def reconcile(coverage: dict, ledger: dict) -> tuple[list[dict], list[dict], dict]:
    urls = coverage.get("urls", {})
    entries = ledger.setdefault("urls", {})
    queue: list[dict] = []
    drift: list[dict] = []
    summary = {"checked": 0, "indexed": 0, "problems": 0, "buckets": {}}
    for url, info in urls.items():
        state = info.get("state", "") if isinstance(info, dict) else str(info)
        bucket, route, owner, severity, raw = normalize_state(state)
        key = ledger_key(url)
        summary["checked"] += 1
        summary["buckets"][bucket] = summary["buckets"].get(bucket, 0) + 1
        entry = entries.setdefault(key, {"first_seen": now_iso(), "attempts": 0, "actions": []})
        prev = (entry.get("coverage") or {}).get("bucket")
        entry["coverage"] = {"state": raw, "bucket": bucket, "checked": coverage.get("checked", now_iso())}
        if bucket == "INDEXED":
            summary["indexed"] += 1
        elif bucket not in ("ALTERNATE_OK",):
            summary["problems"] += 1
            queue.append({"url": key, "state": raw, "bucket": bucket, "route": route, "owner": owner, "severity": severity})
        if prev and prev != bucket:
            drift.append({"url": key, "from": prev, "to": bucket})
    ledger["generated"] = now_iso()
    return queue, drift, summary


def build_report(queue: list[dict], drift: list[dict], summary: dict, site: str) -> str:
    lines = [
        "# Index Status Reconcile",
        "",
        f"- Site: `{site or 'local'}`",
        f"- Checked: {summary['checked']}",
        f"- Indexed: {summary['indexed']}",
        f"- Problems: {summary['problems']}",
        "",
        "## Buckets",
        "",
        "| Bucket | Count |",
        "|---|---:|",
    ]
    for k in sorted(summary["buckets"]):
        lines.append(f"| {k} | {summary['buckets'][k]} |")
    lines += ["", "## Remediation queue", "", "| URL | State | Route | Owner | Severity |", "|---|---|---|---|---|"]
    for item in sorted(queue, key=lambda x: (x["severity"], x["url"])):
        lines.append(f"| `{item['url']}` | {item['state']} | {item['route']} | {item['owner']} | {item['severity']} |")
    if drift:
        lines += ["", "## Drift since last run", "", "| URL | From | To |", "|---|---|---|"]
        for d in drift:
            lines.append(f"| `{d['url']}` | {d['from']} | {d['to']} |")
    lines.append("")
    return "\n".join(lines)


def write_if_changed(path: Path, content: str) -> bool:
    payload = content.encode("utf-8")
    if path.exists() and path.read_bytes() == payload:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".index-reconcile-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as h:
            h.write(payload)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return True


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Reconcile GSC coverage into a remediation queue")
    p.add_argument("command", nargs="?", default="reconcile", choices=["reconcile", "verify"])
    p.add_argument("--coverage", default="")
    p.add_argument("--ledger", default="data/index-ledger.json")
    p.add_argument("--queue-out", default="")
    p.add_argument("--report", default="")
    p.add_argument("--site", default="")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.command == "verify":
        print(json.dumps({"ok": True, "states": [r[0] for r in STATE_ROUTES]}))
        return 0
    if not args.coverage:
        print(json.dumps({"status": "error", "reason": "--coverage required"}))
        return 1
    coverage = load_json(Path(args.coverage), {})
    ledger = load_json(Path(args.ledger), {"schema": LEDGER_SCHEMA, "urls": {}})
    if ledger.get("schema") != LEDGER_SCHEMA:
        ledger = {"schema": LEDGER_SCHEMA, "urls": ledger.get("urls", {})}
    site = args.site or coverage.get("site", "")
    queue, drift, summary = reconcile(coverage, ledger)
    write_if_changed(Path(args.ledger), json.dumps(ledger, indent=2, sort_keys=True) + "\n")
    if args.queue_out:
        write_if_changed(Path(args.queue_out), json.dumps({"site": site, "generated": ledger["generated"], "items": queue}, indent=2) + "\n")
    if args.report:
        write_if_changed(Path(args.report), build_report(queue, drift, summary, site))
    print(json.dumps({"summary": summary, "queue": len(queue), "drift": len(drift)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())