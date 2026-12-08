#!/usr/bin/env python3
"""IndexNow submission + Cloudflare purge + index ledger (dry-run by default).

Consumes the worthy.json produced by indexability_audit.py and pushes URLs to
IndexNow participant engines, optionally purges Cloudflare edge cache for the
same URLs, and records a per-URL submission ledger. Never submits a page the
audit did not clear as WORTHY.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

INDEXNOW_ENDPOINTS = {
    "indexnow": "https://api.indexnow.org/indexnow",
    "bing": "https://www.bing.com/indexnow",
    "yandex": "https://yandex.com/indexnow",
    "seznam": "https://search.seznam.cz/indexnow",
    "naver": "https://searchadvisor.naver.com/indexnow",
    "amazon": "https://indexnow.amazonbot.amazon/indexnow",
    "yep": "https://indexnow.yep.com/indexnow",
}
BATCH_LIMIT = 10000
RESUBMIT_MINUTES = 5
LEDGER_SCHEMA = "index-ledger/v1"


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def gen_key(n: int = 16) -> str:
    return secrets.token_hex(n)


def chunked(items: list, size: int) -> list[list]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def load_worthy(path: Path) -> tuple[str, list[str]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    site = data.get("site", "")
    urls = []
    for entry in data.get("urls", []):
        if isinstance(entry, str):
            urls.append(entry)
        elif isinstance(entry, dict) and entry.get("url"):
            if entry.get("verdict", "WORTHY") == "WORTHY":
                urls.append(entry["url"])
    seen, ordered = set(), []
    for u in urls:
        if u not in seen:
            seen.add(u)
            ordered.append(u)
    return site, ordered


def build_indexnow_payload(host: str, key: str, key_location: str, urls: list[str]) -> dict:
    return {"host": host, "key": key, "keyLocation": key_location, "urlList": list(urls)}


def load_ledger(path: Path, site: str) -> dict:
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("schema") == LEDGER_SCHEMA and isinstance(data.get("urls"), dict):
                return data
        except (ValueError, OSError):
            pass
    return {"schema": LEDGER_SCHEMA, "site": site, "generated": now_iso(), "urls": {}}


def verify_ledger(data: dict) -> dict:
    errors = []
    if not isinstance(data, dict):
        return {"ok": False, "errors": ["root is not an object"]}
    if data.get("schema") != LEDGER_SCHEMA:
        errors.append(f"schema != {LEDGER_SCHEMA}")
    if not isinstance(data.get("urls"), dict):
        errors.append("urls is not an object")
    else:
        for url, entry in data["urls"].items():
            if not isinstance(entry, dict):
                errors.append(f"{url}: entry not an object")
                continue
            if not entry.get("first_seen"):
                errors.append(f"{url}: missing first_seen")
            if "attempts" in entry and not isinstance(entry["attempts"], int):
                errors.append(f"{url}: attempts not int")
    return {"ok": not errors, "errors": errors, "count": len(data.get("urls", {})) if isinstance(data.get("urls"), dict) else 0}


def http_post(url: str, payload: dict, headers: dict, timeout: int = 20, retries: int = 3) -> dict:
    body = json.dumps(payload).encode("utf-8")
    hdrs = {"Content-Type": "application/json; charset=utf-8", "User-Agent": "codev-index-assurance/1.0" }
    hdrs.update(headers)
    last = {"status": 0, "error": "no attempt"}
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=body, headers=hdrs, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return {"status": resp.status, "ok": resp.status in (200, 202), "body": resp.read().decode("utf-8", "replace")[:500]}
        except urllib.error.HTTPError as e:
            retry_after = (e.headers.get("Retry-After") if e.headers else None)
            last = {"status": e.code, "ok": False, "retry_after": retry_after, "error": e.reason}
            if e.code == 429 and attempt < retries - 1:
                wait = min(int(retry_after) if (retry_after or "").isdigit() else 2 ** attempt + 1, 30)
                time.sleep(wait)
                continue
            if e.code >= 500 and attempt < retries - 1:
                time.sleep(2 ** attempt + 1)
                continue
            return last
        except (urllib.error.URLError, OSError) as e:
            last = {"status": 0, "ok": False, "error": str(e)}
            if attempt < retries - 1:
                time.sleep(2 ** attempt + 1)
                continue
    return last


def recent_submit(entry: dict, engine: str, reference: datetime) -> bool:
    submitted = (entry.get("submitted") or {}).get(engine)
    if not submitted:
        return False
    try:
        ts = datetime.strptime(submitted, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return (reference - ts) < timedelta(minutes=RESUBMIT_MINUTES)


def plan(urls: list[str], site: str, mode: str) -> dict:
    host = urlsplit(site).netloc if site else ""
    batches = len(chunked(urls, BATCH_LIMIT)) if urls else 0
    return {"mode": mode, "site": site, "host": host, "urls": len(urls), "batches": batches, "engines": list(INDEXNOW_ENDPOINTS)}


def cloudflare_purge(zone: str, token: str, urls: list[str], timeout: int = 20) -> dict:
    endpoint = f"https://api.cloudflare.com/client/v4/zones/{zone}/purge_cache"
    payload = {"files": urls[:30]}
    return http_post(endpoint, payload, {"Authorization": f"Bearer {token}"}, timeout=timeout)


def write_if_changed(path: Path, content: str) -> bool:
    payload = content.encode("utf-8")
    if path.exists() and path.read_bytes() == payload:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".index-ledger-", suffix=".tmp", dir=str(path.parent))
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
    p = argparse.ArgumentParser(description="IndexNow accelerator + ledger")
    p.add_argument("command", choices=["genkey", "plan", "apply", "verify"])
    p.add_argument("--worthy", default="")
    p.add_argument("--site", default="")
    p.add_argument("--mode", default="submit", choices=["submit", "reinforce", "paid"])
    p.add_argument("--engines", default="indexnow,bing")
    p.add_argument("--indexnow-key", default="")
    p.add_argument("--indexnow-key-file", default="")
    p.add_argument("--key", default="")
    p.add_argument("--key-out", default="")
    p.add_argument("--purge", action="store_true")
    p.add_argument("--cf-token", default="")
    p.add_argument("--cf-zone", default="")
    p.add_argument("--ledger", default="data/index-ledger.json")
    p.add_argument("--expected-changes", type=int, default=0)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--report", default="")
    return p.parse_args(argv)


def cmd_genkey(args: argparse.Namespace) -> int:
    key = args.key or gen_key()
    out = Path(args.key_out) if args.key_out else None
    if out:
        write_if_changed(out, key + "\n")
    print(json.dumps({"key": key, "keyfile": f"{key}.txt", "content": key, "key_location_name": f"{key}.txt", "written": bool(out)}))
    return 0


def cmd_plan(args: argparse.Namespace) -> int:
    site, urls = load_worthy(Path(args.worthy))
    site = args.site or site
    print(json.dumps(plan(urls, site, args.mode), indent=2))
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    data = json.loads(Path(args.ledger).read_text(encoding="utf-8")) if Path(args.ledger).is_file() else {}
    result = verify_ledger(data)
    print(json.dumps(result))
    return 0 if result["ok"] else 1


def resolve_key(args: argparse.Namespace) -> str:
    if args.indexnow_key:
        return args.indexnow_key.strip()
    if args.indexnow_key_file and Path(args.indexnow_key_file).is_file():
        return Path(args.indexnow_key_file).read_text(encoding="utf-8").strip()
    return ""


def cmd_apply(args: argparse.Namespace) -> int:
    site, urls = load_worthy(Path(args.worthy))
    site = args.site or site
    host = urlsplit(site).netloc if site else ""
    engine_names = [e.strip() for e in args.engines.split(",") if e.strip() in INDEXNOW_ENDPOINTS]
    if not urls:
        print(json.dumps({"status": "noop", "reason": "no WORTHY urls"}))
        return 0
    if not args.dry_run and args.expected_changes and args.expected_changes != len(urls):
        print(json.dumps({"status": "error", "reason": f"expected {args.expected_changes} but got {len(urls)}"}))
        return 1
    ledger = load_ledger(Path(args.ledger), site)
    reference = datetime.now(timezone.utc)
    key = resolve_key(args)
    key_location = f"https://{host}/{key}.txt" if key else ""
    summary = {"status": "dry-run" if args.dry_run else "applied", "site": site, "urls": len(urls), "engines": engine_names, "per_engine": {}, "purge": None}

    if args.dry_run:
        summary["plan"] = plan(urls, site, args.mode)
        print(json.dumps(summary, indent=2))
        return 0

    if not key:
        print(json.dumps({"status": "error", "reason": "--indexnow-key required to apply"}))
        return 1

    today = now_iso()
    for url in urls:
        entry = ledger["urls"].setdefault(url, {"first_seen": today, "attempts": 0, "actions": [], "submitted": {}})
        entry["attempts"] = entry.get("attempts", 0) + 1

    absolute = {u: site.rstrip("/") + (u if u.startswith("/") else "/" + u) for u in urls}
    total_submitted = 0
    total_pending = 0
    for engine in engine_names:
        endpoint = INDEXNOW_ENDPOINTS[engine]
        pending = [u for u in urls if not recent_submit(ledger["urls"][u], engine, reference)]
        total_pending += len(pending)
        statuses = []
        for batch in chunked(pending, BATCH_LIMIT):
            payload = build_indexnow_payload(host, key, key_location, [absolute[u] for u in batch])
            res = http_post(endpoint, payload, {})
            statuses.append({"count": len(batch), "status": res.get("status"), "ok": res.get("ok")})
            if res.get("ok"):
                stamp = now_iso()
                total_submitted += len(batch)
                for u in batch:
                    ledger["urls"][u]["submitted"][engine] = stamp
                    if engine not in ledger["urls"][u]["actions"]:
                        ledger["urls"][u]["actions"].append(engine)
        summary["per_engine"][engine] = {"submitted": sum(s["count"] for s in statuses if s["ok"]), "skipped_recent": len(urls) - len(pending), "batches": statuses}

    if args.purge and args.cf_token and args.cf_zone:
        abs_urls = [site.rstrip("/") + (u if u.startswith("/") else "/" + u) for u in urls]
        summary["purge"] = cloudflare_purge(args.cf_zone, args.cf_token, abs_urls)
    elif args.purge:
        summary["purge"] = {"status": "skipped", "reason": "missing --cf-token/--cf-zone"}

    ledger["generated"] = now_iso()
    write_if_changed(Path(args.ledger), json.dumps(ledger, indent=2, sort_keys=True) + "\n")
    if args.report:
        lines = ["# Index Submission", "", f"- Site: {site}", f"- Date: {ledger['generated']}", f"- URLs: {len(urls)}", f"- Engines: {','.join(engine_names)}", "", "| Engine | Submitted | Skipped (recent) |", "|---|---:|---:|"]
        for engine in engine_names:
            e = summary["per_engine"][engine]
            lines.append(f"| {engine} | {e['submitted']} | {e['skipped_recent']} |")
        lines.append("")
        write_if_changed(Path(args.report), "\n".join(lines))
    if total_submitted == 0 and total_pending > 0:
        print(json.dumps({"status": "error", "reason": "no URLs accepted by IndexNow; check key/keyLocation and absolute URLs", "per_engine": summary["per_engine"]}))
        return 1
    print(json.dumps({k: summary[k] for k in ("status", "site", "urls", "engines", "purge")}, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.command == "genkey":
        return cmd_genkey(args)
    if args.command == "plan":
        return cmd_plan(args)
    if args.command == "verify":
        return cmd_verify(args)
    return cmd_apply(args)


if __name__ == "__main__":
    raise SystemExit(main())