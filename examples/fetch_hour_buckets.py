#!/usr/bin/env python3
"""Fetch 5-second bucket rows for one symbol and one UTC hour, and summarise them.

Endpoint: GET /{hour}/{symbol}.json   (hour = YYYYMMDD_HH, UTC; symbol = base asset, e.g. BTC)

Each row is one 5-second bucket:
  t    bucket start (epoch seconds)
  m    mark price per venue      i  index price per venue     l  last price per venue
  tl   lowest public trade       th highest public trade      med median mark across venues

For every venue the script reports how far its mark strayed from the median of the
OTHER venues' marks (leave-one-out, same definition as the leaderboard), and the
largest trade excursion beyond the other venues' trade range.

Sources: RapidAPI (RAPIDAPI_KEY env var, default) or --public (no key).

Examples:
  python3 examples/fetch_hour_buckets.py --public --list
  python3 examples/fetch_hour_buckets.py --public BTC                 # latest complete hour
  RAPIDAPI_KEY=... python3 examples/fetch_hour_buckets.py 20261218_18 ETH --csv eth.csv
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import statistics
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from dislocation_monitor import FetchError, http_get_json, resolve_source  # noqa: E402

VENUES = ["binance", "bitget", "bybit", "okx"]


def median_others(values: dict, venue: str, min_others: int = 2):
    others = [v for k, v in values.items() if k != venue and v is not None]
    if len(others) < min_others:
        return None
    return statistics.median(others)


def pct(xs, q):
    if not xs:
        return None
    xs = sorted(xs)
    k = (len(xs) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def summarise(doc):
    rows = doc.get("rows", [])
    per = {v: {"mark_dev": [], "trade_exc": [], "mark_index": []} for v in VENUES}
    worst = []
    for r in rows:
        m = r.get("m") or {}
        idx = r.get("i") or {}
        tl = r.get("tl") or {}
        th = r.get("th") or {}
        for v in VENUES:
            mv = m.get(v)
            ref = median_others(m, v)
            if mv and ref:
                d = (mv / ref - 1.0) * 1e4
                per[v]["mark_dev"].append(abs(d))
                worst.append((abs(d), r["t"], v, "mark", d))
            if mv and idx.get(v):
                per[v]["mark_index"].append(abs(mv / idx[v] - 1.0) * 1e4)
            for key, sign in (("tl", -1), ("th", 1)):
                src = tl if key == "tl" else th
                tv = src.get(v)
                oref = median_others(src, v)
                if tv and oref:
                    exc = sign * (tv / oref - 1.0) * 1e4   # positive = beyond others' range
                    if exc > 0:
                        per[v]["trade_exc"].append(exc)
                        worst.append((exc, r["t"], v, "trade_low" if key == "tl" else "trade_high", sign * exc))
    worst.sort(reverse=True)
    return rows, per, worst


def utc(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def f(x):
    return "n/a" if x is None else f"{x:.2f}"


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Fetch and summarise 5-second cross-exchange buckets for one symbol-hour.")
    p.add_argument("hour", nargs="?", help="UTC hour YYYYMMDD_HH (default: latest complete hour in index.json)")
    p.add_argument("symbol", nargs="?", help="base asset, e.g. BTC, ETH, SOL (default BTC)")
    p.add_argument("--public", action="store_true", help="use the public data endpoint (no RapidAPI key)")
    p.add_argument("--list", action="store_true", help="list available hours and symbols, then exit")
    p.add_argument("--csv", metavar="PATH", help="write the bucket rows to CSV")
    p.add_argument("--json", action="store_true", help="print the raw JSON")
    p.add_argument("--top", type=int, default=5, help="largest deviations to list (default 5)")
    args = p.parse_args(argv)

    try:
        base, headers, label = resolve_source(args.public)
        index = http_get_json(f"{base}/index.json", headers)
        hours = [h["key"] if isinstance(h, dict) else str(h) for h in index.get("hours", [])]
        symbols = index.get("symbols", [])
        if args.list:
            print(f"source: {label}; index generated {index.get('generated_at_utc')}")
            print(f"hours ({len(hours)}): {', '.join(hours)}")
            print(f"symbols ({len(symbols)}): {', '.join(symbols)}")
            return 0
        symbol = (args.symbol or "BTC").upper().replace("USDT", "")
        hour = args.hour
        if hour is None:
            if not hours:
                raise FetchError("index.json lists no hours")
            hour = hours[-2] if len(hours) >= 2 else hours[-1]  # last hour may still be filling
        if hours and hour not in hours:
            raise FetchError(f"hour {hour} is not available. Available: {hours[0]} .. {hours[-1]}")
        if symbols and symbol not in symbols:
            raise FetchError(f"symbol {symbol} is not available. Try --list.")
        doc = http_get_json(f"{base}/{hour}/{symbol}.json", headers, retries=4)
    except FetchError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(doc, indent=2))
        return 0

    rows, per, worst = summarise(doc)
    print("=" * 88)
    print(f" {doc.get('symbol', symbol)}  hour {doc.get('hour', hour)} UTC  |  source: {label}  |  "
          f"{len(rows)} buckets x {doc.get('bucket_s', 5)} s")
    if rows:
        print(f" span: {utc(rows[0]['t'])} -> {utc(rows[-1]['t'])} UTC")
    print("=" * 88)
    print(f" {'venue':<8} {'buckets':>8} {'|mark dev| p50':>15} {'p95':>8} {'max':>8} {'>=15bps':>8} "
          f"{'|mark-index| p95':>17} {'trade exc max':>14}")
    for v in VENUES:
        md = per[v]["mark_dev"]
        print(f" {v:<8} {len(md):>8} {f(pct(md, 0.5)):>15} {f(pct(md, 0.95)):>8} {f(max(md) if md else None):>8} "
              f"{sum(1 for x in md if x >= 15):>8} {f(pct(per[v]['mark_index'], 0.95)):>17} "
              f"{f(max(per[v]['trade_exc']) if per[v]['trade_exc'] else None):>14}")
    print(" (values in bps; mark dev = venue mark vs median of the other venues' marks)")
    if worst:
        print(f"\n Largest deviations in this hour:")
        for mag, t, v, kind, signed in worst[:args.top]:
            print(f"  {utc(t)} UTC  {v:<8} {kind:<10} {signed:+8.2f} bps")

    if args.csv:
        with open(args.csv, "w", newline="") as fh:
            w = csv.writer(fh)
            cols = ["time_utc"]
            for fld in ("m", "i", "l", "tl", "th"):
                cols += [f"{fld}_{v}" for v in VENUES]
            cols.append("median_mark")
            w.writerow(cols)
            for r in rows:
                line = [utc(r["t"])]
                for fld in ("m", "i", "l", "tl", "th"):
                    line += [(r.get(fld) or {}).get(v, "") for v in VENUES]
                line.append(r.get("med", ""))
                w.writerow(line)
        print(f"\n wrote {len(rows)} rows to {args.csv}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
