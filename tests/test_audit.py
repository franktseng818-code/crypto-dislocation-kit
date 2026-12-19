"""Unit tests for tools/zero_lookahead_audit.py and the example scripts.

Run from the repository root:
    python3 -m unittest discover -s tests -v
"""
import csv
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "examples"))

import zero_lookahead_audit as zla  # noqa: E402

EX = os.path.join(ROOT, "examples")
FMT = "%Y-%m-%d %H:%M:%S"


def write_csv(path, header, rows):
    with open(path, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)


def make_bars(n=400, seed=1):
    """Synthetic bars with a mild trend; returns list of [time, o, h, l, c]."""
    import random
    rng = random.Random(seed)
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    bars, px = [], 100.0
    for i in range(n):
        o = px
        c = o * (1 + rng.gauss(0.0008, 0.004))
        h = max(o, c) * 1.0015
        l = min(o, c) * 0.9985
        bars.append([t0 + timedelta(hours=i), o, h, l, c])
        px = c
    return bars


def bars_rows(bars):
    return [[b[0].strftime(FMT), f"{b[1]:.6f}", f"{b[2]:.6f}", f"{b[3]:.6f}", f"{b[4]:.6f}"] for b in bars]


def run_cli(*args):
    return subprocess.run([sys.executable, os.path.join(ROOT, "tools", "zero_lookahead_audit.py"), *args],
                          capture_output=True, text=True)


def check(report, name):
    return next(c for c in report["checks"] if c["check"] == name)


class AuditTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.bars = make_bars()
        self.ohlcv = os.path.join(self.dir, "ohlcv.csv")
        write_csv(self.ohlcv, ["timestamp", "open", "high", "low", "close"], bars_rows(self.bars))

    def tearDown(self):
        self.tmp.cleanup()

    def audit(self, signals_path, *extra):
        out = os.path.join(self.dir, "report.json")
        proc = run_cli("--ohlcv", self.ohlcv, "--signals", signals_path, "--json", out, *extra)
        with open(out) as fh:
            rep = json.load(fh)
        return proc, rep


class TestLookahead(AuditTestBase):
    def signal_indices(self):
        return list(range(30, 380, 15))

    def test_clean_next_bar_signals_pass_lookahead_check(self):
        p = os.path.join(self.dir, "clean.csv")
        write_csv(p, ["timestamp", "side", "stop_loss_pct", "take_profit_pct", "max_bars"],
                  [[self.bars[i][0].strftime(FMT), "long", "1.5", "2.5", "12"] for i in self.signal_indices()])
        proc, rep = self.audit(p)
        self.assertEqual(check(rep, "lookahead")["status"], "PASS")
        self.assertEqual(rep["results"]["lookahead_violations"], [])
        self.assertGreater(rep["trades_evaluated"], 10)
        # entries are on the bar AFTER the signal bar, at its open
        for t in rep["trades"]:
            sig = datetime.strptime(t["signal_time_utc"], "%Y-%m-%d %H:%M")
            ent = datetime.strptime(t["entry_time_utc"], "%Y-%m-%d %H:%M")
            self.assertEqual(ent - sig, timedelta(hours=1))

    def test_injected_same_bar_entry_time_is_caught(self):
        p = os.path.join(self.dir, "leaky.csv")
        write_csv(p, ["signal_time", "entry_time", "side", "stop_loss_pct", "take_profit_pct"],
                  [[self.bars[i][0].strftime(FMT), self.bars[i][0].strftime(FMT), "long", "1.5", "2.5"]
                   for i in self.signal_indices()])
        proc, rep = self.audit(p)
        self.assertEqual(check(rep, "lookahead")["status"], "FAIL")
        self.assertEqual(rep["verdict"], "FAIL")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(len(rep["results"]["lookahead_violations"]), rep["trades_evaluated"])

    def test_injected_entry_price_outside_next_bar_is_caught(self):
        # Claimed fill at a price that traded on the signal bar but not on the next bar.
        p = os.path.join(self.dir, "leaky_px.csv")
        rows = []
        for i in self.signal_indices():
            nxt = self.bars[i + 1]
            probe = self.bars[i][3]  # signal-bar low
            if nxt[3] <= probe <= nxt[2]:
                continue
            rows.append([self.bars[i][0].strftime(FMT), "long", "1.5", "2.5", f"{probe:.6f}"])
        self.assertGreater(len(rows), 3)
        write_csv(p, ["timestamp", "side", "stop_loss_pct", "take_profit_pct", "entry_price"], rows)
        proc, rep = self.audit(p)
        self.assertEqual(check(rep, "lookahead")["status"], "FAIL")

    def test_trades_mode_flags_fill_before_signal_bar_close(self):
        p = os.path.join(self.dir, "trades.csv")
        rows = []
        for i in self.signal_indices():
            e = self.bars[i]  # filled inside the signal bar
            x = self.bars[i + 5]
            rows.append([e[0].strftime(FMT), e[0].strftime(FMT), x[0].strftime(FMT), "long",
                         f"{e[4]:.6f}", f"{x[4]:.6f}"])
        write_csv(p, ["signal_time", "entry_time", "exit_time", "side", "entry_price", "exit_price"], rows)
        proc, rep = self.audit(p, "--mode", "trades")
        self.assertEqual(check(rep, "lookahead")["status"], "FAIL")

    def test_trades_mode_next_bar_fill_passes(self):
        p = os.path.join(self.dir, "trades_ok.csv")
        rows = []
        for i in self.signal_indices():
            e = self.bars[i + 1]
            x = self.bars[i + 6]
            rows.append([self.bars[i][0].strftime(FMT), e[0].strftime(FMT), x[0].strftime(FMT), "long",
                         f"{e[1]:.6f}", f"{x[4]:.6f}"])
        write_csv(p, ["signal_time", "entry_time", "exit_time", "side", "entry_price", "exit_price"], rows)
        proc, rep = self.audit(p, "--mode", "trades")
        self.assertEqual(check(rep, "lookahead")["status"], "PASS")


class TestSameBarAndRobustness(AuditTestBase):
    def test_same_bar_sl_tp_ambiguity_detected(self):
        i = 50
        entry = self.bars[i + 1][1]
        # widen the entry bar so it touches both SL (-1%) and TP (+1%)
        self.bars[i + 1][2] = entry * 1.02
        self.bars[i + 1][3] = entry * 0.98
        write_csv(self.ohlcv, ["timestamp", "open", "high", "low", "close"], bars_rows(self.bars))
        p = os.path.join(self.dir, "sig.csv")
        write_csv(p, ["timestamp", "side", "stop_loss_pct", "take_profit_pct", "max_bars"],
                  [[self.bars[i][0].strftime(FMT), "long", "1.0", "1.0", "5"]])
        proc, rep = self.audit(p)
        self.assertEqual(rep["results"]["same_bar_ambiguous_trades"], 1)
        t = rep["trades"][0]
        self.assertAlmostEqual(t["return_conservative_pct"], -1.0, places=6)
        self.assertAlmostEqual(t["return_optimistic_pct"], 1.0, places=6)
        self.assertIn(check(rep, "same_bar_sl_tp")["status"], ("WARN", "FAIL"))

    def test_cost_sensitivity_flags_thin_edge(self):
        # Tiny winners: gross positive but smaller than round-trip costs.
        p = os.path.join(self.dir, "thin.csv")
        rows = []
        for i in range(30, 380, 15):
            e = self.bars[i + 1]
            x = self.bars[i + 3]
            exit_px = e[1] * 1.0005
            rows.append([self.bars[i][0].strftime(FMT), e[0].strftime(FMT), x[0].strftime(FMT), "long",
                         f"{e[1]:.6f}", f"{exit_px:.6f}"])
        write_csv(p, ["signal_time", "entry_time", "exit_time", "side", "entry_price", "exit_price"], rows)
        proc, rep = self.audit(p, "--mode", "trades")
        self.assertGreater(rep["results"]["gross_conservative"]["expectancy_pct"], 0)
        self.assertEqual(check(rep, "cost_sensitivity")["status"], "FAIL")

    def test_top5_concentration_detected(self):
        p = os.path.join(self.dir, "conc.csv")
        rows = []
        idx = list(range(30, 380, 15))
        for n, i in enumerate(idx):
            e = self.bars[i + 1]
            x = self.bars[i + 3]
            # many small losers, one huge winner carries the result
            ret = 0.60 if n == 0 else -0.01
            rows.append([self.bars[i][0].strftime(FMT), e[0].strftime(FMT), x[0].strftime(FMT), "long",
                         f"{e[1]:.6f}", f"{e[1] * (1 + ret):.6f}"])
        write_csv(p, ["signal_time", "entry_time", "exit_time", "side", "entry_price", "exit_price"], rows)
        proc, rep = self.audit(p, "--mode", "trades", "--fee-bps", "0", "--slippage-bps", "0")
        self.assertGreater(rep["results"]["net_1x_cost_conservative"]["expectancy_pct"], 0)
        self.assertEqual(check(rep, "top5_removal")["status"], "FAIL")


class TestBundledSamples(unittest.TestCase):
    def test_sample_clean_signals(self):
        proc = run_cli("--ohlcv", os.path.join(EX, "sample_ohlcv.csv"),
                       "--signals", os.path.join(EX, "sample_signals.csv"))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("[PASS] lookahead", proc.stdout)
        self.assertIn("VERDICT: PASS", proc.stdout)

    def test_sample_lookahead_signals(self):
        proc = run_cli("--ohlcv", os.path.join(EX, "sample_ohlcv.csv"),
                       "--signals", os.path.join(EX, "sample_signals_lookahead.csv"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("[FAIL] lookahead", proc.stdout)

    def test_sample_trades_mode(self):
        proc = run_cli("--mode", "trades", "--ohlcv", os.path.join(EX, "sample_ohlcv.csv"),
                       "--signals", os.path.join(EX, "sample_trades_optimistic.csv"))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("same_bar_sl_tp", proc.stdout)


class TestHelpers(unittest.TestCase):
    def test_parse_time_formats(self):
        a = zla.parse_time("2026-12-18 18:00:00")
        self.assertEqual(zla.parse_time("2026-12-18T18:00:00Z"), a)
        self.assertEqual(zla.parse_time(str(int(a // 1000))), a)
        self.assertEqual(zla.parse_time(str(int(a))), a)
        self.assertEqual(zla.parse_time(str(int(a * 1000))), a)

    def test_monitor_percentile_summary_on_fixture(self):
        import fetch_hour_buckets as fhb
        doc = {"rows": [{"t": 0, "m": {"binance": 101.0, "bitget": 100.0, "bybit": 100.0, "okx": 100.0},
                         "i": {}, "tl": {}, "th": {}}]}
        rows, per, worst = fhb.summarise(doc)
        self.assertAlmostEqual(per["binance"]["mark_dev"][0], 100.0, places=6)
        self.assertAlmostEqual(per["bybit"]["mark_dev"][0], 0.0, places=6)


if __name__ == "__main__":
    unittest.main()
