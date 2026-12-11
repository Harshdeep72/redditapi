#!/usr/bin/env python3
"""Turn a cookie export into a verified pool the API can rotate through.

Input is the directory layout the export tool produces: one .txt per Reddit
account, a human-readable header block, then Netscape cookie lines::

    .reddit.com  FALSE  /  TRUE  1799600552  reddit_session  eyJhbGciOi...

Every cookie is probed once against its own ``about.json``. Reddit answers 200
with the full record for a live session and 403/401 for a dead one, so the probe
both removes the dead sessions and captures the account's current karma — the
same request the pool will later make for other accounts.

    python3 tools/build_cookie_pool.py --src /path/to/Reddit_XXX/Cookies \\
        --out cookies_pool.json.gz --concurrency 6

Output is gzip-compressed JSON: ``{"built_at": ..., "cookies": [{...}]}``.
"""

from __future__ import annotations

import argparse
import base64
import glob
import gzip
import json
import os
import random
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from curl_cffi import requests as cffi_requests

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
BASE_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "User-Agent": UA,
    "Referer": "https://www.reddit.com/",
    "Origin": "https://www.reddit.com",
}


def jwt_exp(token: str) -> float | None:
    """Read the expiry out of a reddit_session JWT without verifying it."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload)).get("exp") or 0)
    except Exception:
        return None


def parse_cookie_file(path: str) -> dict | None:
    """One export file -> the record the pool needs, or None if unusable."""
    try:
        text = open(path, encoding="utf-8", errors="replace").read()
    except OSError:
        return None

    match = re.search(r"\[([^\]]+)\]\.txt$", path)
    username = match.group(1) if match else os.path.basename(path).rsplit(".", 1)[0]

    pairs: list[tuple[str, str]] = []
    expiry = 0
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) != 7 or not parts[0].endswith("reddit.com"):
            continue
        name, value = parts[5], parts[6]
        pairs.append((name, value))
        if name == "reddit_session":
            expiry = int(parts[4] or 0)
    if not any(k == "reddit_session" for k, _ in pairs):
        return None

    # The header block states the export's own view of the account. Trust it
    # only as a tie-breaker — the probe is what decides.
    header_suspended = "– Suspended: true" in text or "- Suspended: true" in text
    return {
        "user": username,
        "cookie": "; ".join(f"{k}={v}" for k, v in pairs),
        "expires_at": expiry,
        "header_suspended": header_suspended,
    }


def probe(record: dict, timeout: float = 20.0) -> dict | None:
    """Ask Reddit what this session can see about its own account."""
    headers = dict(BASE_HEADERS)
    headers["Cookie"] = record["cookie"]
    url = f"https://www.reddit.com/user/{record['user']}/about.json?raw_json=1"
    try:
        with cffi_requests.Session(impersonate="chrome131") as session:
            resp = session.get(url, headers=headers, timeout=timeout)
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}

    if resp.status_code != 200:
        return {"error": f"HTTP {resp.status_code}"}
    try:
        data = resp.json().get("data") or {}
    except Exception:
        return {"error": "response was not JSON"}

    name = data.get("name")
    if not name:
        return {"error": "no name in payload"}
    if name.lower() != record["user"].lower():
        return {"error": f"cookie belongs to {name}, not {record['user']}"}
    if data.get("is_suspended"):
        return {"error": "suspended"}

    return {
        "user": name,
        "cookie": record["cookie"],
        "expires_at": record["expires_at"],
        "total_karma": int(data.get("total_karma") or 0),
        "link_karma": int(data.get("link_karma") or 0),
        "comment_karma": int(data.get("comment_karma") or 0),
        "created_utc": float(data.get("created_utc") or 0),
        "verified_at": int(time.time()),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True, help="directory of exported cookie .txt files")
    ap.add_argument("--out", default="cookies_pool.json.gz")
    ap.add_argument("--concurrency", type=int, default=6)
    ap.add_argument("--limit", type=int, default=0, help="probe at most N files (0 = all)")
    ap.add_argument("--push", default="", help="service base URL to replace the live pool, e.g. https://reddit-karma-api.onrender.com")
    ap.add_argument("--key", default=os.environ.get("KARMA_API_KEY", ""), help="x-api-key for --push")
    args = ap.parse_args()

    files = sorted(glob.glob(os.path.join(args.src, "*.txt")))
    if args.limit:
        files = files[: args.limit]
    print(f"[pool] {len(files)} files in {args.src}", flush=True)

    records = []
    now = time.time()
    skipped = 0
    for path in files:
        rec = parse_cookie_file(path)
        if rec is None:
            skipped += 1
            continue
        # A session whose JWT already expired cannot authenticate; do not spend
        # a request proving it.
        exp = jwt_exp(dict(p.split("=", 1) for p in rec["cookie"].split("; ") if "=" in p).get("reddit_session", ""))
        if exp and exp < now:
            skipped += 1
            continue
        records.append(rec)
    print(f"[pool] {len(records)} unexpired sessions to probe, {skipped} skipped", flush=True)

    live: list[dict] = []
    dead = 0
    done = 0
    started = time.time()
    with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
        futures = {pool.submit(probe, rec): rec for rec in records}
        for fut in as_completed(futures):
            done += 1
            result = fut.result()
            if result and "cookie" in result:
                live.append(result)
            else:
                dead += 1
            if done % 100 == 0:
                rate = done / max(0.001, time.time() - started)
                print(
                    f"[pool] {done}/{len(records)} probed, {len(live)} live, {dead} dead "
                    f"({rate:.1f}/s)",
                    flush=True,
                )
            # Jitter keeps the probe pattern from looking like a fixed-rate bot.
            time.sleep(random.uniform(0.0, 0.15))

    payload = {
        "built_at": int(time.time()),
        "source": args.src,
        "probed": len(records),
        "live": len(live),
        "cookies": sorted(live, key=lambda r: r["user"].lower()),
    }
    with gzip.open(args.out, "wb") as fh:
        fh.write(json.dumps(payload, separators=(",", ":")).encode())
    size = os.path.getsize(args.out)
    print(f"[pool] wrote {args.out} — {len(live)} live cookies, {size / 1024 / 1024:.1f} MB", flush=True)

    if args.push:
        import urllib.request

        body = json.dumps({"cookies": [
            {"user": r["user"], "cookie": r["cookie"], "expires_at": r["expires_at"]} for r in live
        ]}).encode()
        req = urllib.request.Request(
            f"{args.push.rstrip('/')}/api/external/admin/set-cookie-pool",
            data=body,
            headers={"Content-Type": "application/json", "x-api-key": args.key},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                print(f"[pool] pushed to {args.push}: {resp.status} {resp.read()[:120]!r}", flush=True)
        except Exception as exc:
            print(f"[pool] push failed: {type(exc).__name__}: {exc}", flush=True)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
