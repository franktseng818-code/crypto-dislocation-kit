#!/usr/bin/env python3
"""Live 4-exchange USDT perpetual price dislocation monitor.

Reads the SealedAccord "Observed Price Dislocation" leaderboard (rolling ~24 h)
for Binance, Bitget, Bybit and OKX USDT perpetuals and prints:

  * the venue scoreboard (p50 / p95 / p99 / max deviation in bps)
  * the top mark-price deviation events
  * the top trade-price dislocation events

Two data sources:

  RapidAPI (default)  needs a free RapidAPI key in RAPIDAPI_KEY
                      https://rapidapi.com/TsengFrank/api/sealedaccord-cross-exchange-price-dislocation-api
  Public (--public)   the same leaderboard JSON served for the public web page,
                      no key needed
                      https://sealed-accord.pages.dev/forensics/leaderboard/

Standard library only.

Examples:
  python3 examples/dislocation_monitor.py --public
  RAPIDAPI_KEY=... python3 examples/dislocation_monitor.py --top 5
  python3 examples/dislocation_monitor.py --public --watch 600 --min-bps 50
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

RAPIDAPI_HOST = "sealedaccord-cross-exchange-price-dislocation-api.p.rapidapi.com"
RAPIDAPI_BASE = f"https://{RAPIDAPI_HOST}"
PUBLIC_BASE = "https://sealed-accord-forensics-api.franktseng1001.workers.dev"
RAPIDAPI_LISTING = "https://rapidapi.com/TsengFrank/api/sealedaccord-cross-exchange-price-dislocation-api"
USER_AGENT = "crypto-dislocation-kit/1.0"


class FetchError(Exception):
    pass


def http_get_json(url: str, headers: dict | None = None, retries: int = 3, timeout: float = 20.0):
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    hdrs.update(headers or {})
    delay = 1.5
    last = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "replace")[:200]
            except Exception:
                pass
            if e.code in (401, 403):
                raise FetchError(f"HTTP {e.code} from {url}: check your RapidAPI key and subscription. {body}")
            if e.code == 429:
                last = FetchError(f"HTTP 429 rate/quota limit from {url}. {body}")
            elif e.code >= 500:
                last = FetchError(f"HTTP {e.code} from {url} (temporary). {body}")
            else:
                raise FetchError(f"HTTP {e.code} from {url}. {body}")
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            last = FetchError(f"request failed for {url}: {e}")
        if attempt < retries:
            time.sleep(delay)
            delay *= 2
    raise last


def resolve_source(public: bool):
    """Return (base_url, headers, label)."""
    if public:
        return PUBLIC_BASE, {}, "public leaderboard"
    key = os.environ.get("RAPIDAPI_KEY") or os.environ.get("X_RAPIDAPI_KEY")
    if not key:
        raise FetchError("RAPIDAPI_KEY is not set. Get a free key (BASIC tier, 1,000 requests/day) at "
                         f"{RAPIDAPI_LISTING} or run with --public.")
    return RAPIDAPI_BASE, {"X-RapidAPI-Key": key, "X-RapidAPI-Host": RAPIDAPI_HOST}, "RapidAPI"


def fmt_bps(x):
    return "n/a" if x is None else f"{x:,.2f}"


def age_seconds(doc) -> float | None:
    ms = doc.get("generated_at_ms")
    if ms:
        return time.time() - ms / 1000.0
    g = doc.get("generated_at_utc")
    if g:
        try:
            return time.time() - datetime.fromisoformat(g.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def print_events(title, events, top, min_bps):
    rows = [e for e in events if (e.get("deviation_bps") or 0) >= min_bps][:top]
    print(f"\n{title}")
    if not rows:
        print("  (none above threshold)")
        return
    print(f"  {'#':>2}  {'venue':<8} {'symbol':<11} {'time (UTC)':<23} {'venue px':>12} {'ref px':>12} "
          f"{'dev bps':>9} {'dur s':>6}  flag")
    for e in rows:
        flag = "SEVERE" if e.get("severe") else ""
        print(f"  {e.get('rank', ''):>2}  {e.get('venue', ''):<8} {e.get('symbol', ''):<11} "
              f"{str(e.get('ts_utc', ''))[:23]:<23} {e.get('venue_price', 0):>12.6g} "
              f"{e.get('reference_price', 0):>12.6g} {e.get('deviation_bps', 0):>9.2f} "
              f"{e.get('approx_duration_s', ''):>6}  {flag}")


def print_leaderboard(doc, top: int, min_bps: float, source: str):
    w = doc.get("window", {})
    age = age_seconds(doc)
    stale_after = doc.get("stale_after_s", 1800)
    print("=" * 96)
    print(f" {doc.get('title_en', 'Observed Price Dislocation')}  |  source: {source}")
    print(f" generated: {doc.get('generated_at_utc', '?')}"
          + (f"  ({age / 60:.1f} min ago)" if age is not None else "")
          + ("  [STALE]" if age is not None and age > stale_after else ""))
    print(f" window:    {w.get('start_utc', '?')} -> {w.get('end_utc', '?')} UTC"
          f"   symbols compared: {doc.get('symbols_compared_count', '?')}")
    print("=" * 96)

    print("\nVenue scoreboard (deviation vs median of the other venues, 5 s buckets)")
    print(f"  {'venue':<8} | {'mark p50':>8} {'mark p95':>8} {'mark p99':>8} {'mark max':>9} {'>=50bps/1k':>10} "
          f"| {'trade p95':>9} {'trade p99':>9} {'trade max':>9} {'>=50bps/1k':>10}")
    for v in doc.get("venue_scoreboard", []):
        m = v.get("mark_deviation", {}) or {}
        t = v.get("trade_dislocation", {}) or {}
        print(f"  {v.get('venue', ''):<8} | {fmt_bps(m.get('p50_bps')):>8} {fmt_bps(m.get('p95_bps')):>8} "
              f"{fmt_bps(m.get('p99_bps')):>8} {fmt_bps(m.get('max_bps')):>9} "
              f"{fmt_bps(m.get('per_1k_buckets_ge_50bps')):>10} "
              f"| {fmt_bps(t.get('p95_bps')):>9} {fmt_bps(t.get('p99_bps')):>9} {fmt_bps(t.get('max_bps')):>9} "
              f"{fmt_bps(t.get('per_1k_buckets_ge_50bps')):>10}")

    print_events("Top mark-price deviation events", doc.get("top_mark_events", []), top, min_bps)
    print_events("Top trade-price dislocation events", doc.get("top_trade_events", []), top, min_bps)
    thr = (doc.get("method", {}) or {}).get("thresholds_bps", {})
    print(f"\nThresholds: notable >= {thr.get('notable', 15)} bps, severe >= {thr.get('severe', 50)} bps.")
    print("Observed numeric differences between venues; not findings of fault by any exchange. Not financial advice.")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Monitor cross-exchange price dislocation on Binance, Bitget, Bybit and OKX.")
    p.add_argument("--public", action="store_true", help="use the public leaderboard JSON (no RapidAPI key)")
    p.add_argument("--top", type=int, default=10, help="events to show per table (default 10)")
    p.add_argument("--min-bps", type=float, default=0.0, help="only show events with deviation >= this (default 0)")
    p.add_argument("--watch", type=float, metavar="SECONDS", help="refresh every N seconds until Ctrl+C")
    p.add_argument("--json", action="store_true", help="print the raw leaderboard JSON instead")
    p.add_argument("--severe-exit-code", action="store_true",
                   help="exit with code 3 if any listed event is severe (>= 50 bps); useful for cron alerts")
    args = p.parse_args(argv)

    try:
        base, headers, label = resolve_source(args.public)
    except FetchError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    while True:
        try:
            doc = http_get_json(f"{base}/leaderboard.json", headers)
        except FetchError as e:
            print(f"error: {e}", file=sys.stderr)
            if not args.watch:
                return 1
            time.sleep(args.watch)
            continue
        if args.json:
            print(json.dumps(doc, indent=2))
        else:
            print_leaderboard(doc, args.top, args.min_bps, label)
        severe = any(e.get("severe") for e in doc.get("top_mark_events", []) + doc.get("top_trade_events", []))
        if not args.watch:
            return 3 if (args.severe_exit_code and severe) else 0
        try:
            time.sleep(args.watch)
        except KeyboardInterrupt:
            return 0


if __name__ == "__main__":
    sys.exit(main())
