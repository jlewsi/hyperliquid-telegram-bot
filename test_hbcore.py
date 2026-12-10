import json, sys, urllib.request, unittest
import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hbcore as C
from hbcore import TradeError

def testnet_meta():
    req = urllib.request.Request("https://api.hyperliquid-testnet.xyz/info",
                                 data=json.dumps({"type": "metaAndAssetCtxs"}).encode(),
                                 headers={"Content-Type": "application/json"})
    meta, ctxs = json.loads(urllib.request.urlopen(req, timeout=20).read())
    return {a["name"]: (a, float(c["markPx"])) for a, c in zip(meta["universe"], ctxs) if c.get("markPx")}

M = testnet_meta()
CFG = {"max_margin": 50.0, "lev_caps": {"BTC": 40, "default": 10}, "slip_pct": 0.5}

def valid_px(px, szd):
    s = f"{px:.10f}".rstrip("0").rstrip(".")
    dec = len(s.split(".")[1]) if "." in s else 0
    sig = len(s.replace(".", "").lstrip("0"))
    return dec <= 6 - szd and (sig <= 5 or px == int(px))

class T(unittest.TestCase):
    def test_sizing_rounding_btc_eth(self):
        for sym, side, m, l in (("BTC", 1, 20, 10), ("ETH", -1, 15, 5)):
            a, mark = M[sym]
            p = C.plan_open(sym, side, m, l, {}, a, mark, CFG)
            d = a["szDecimals"]
            self.assertAlmostEqual(p["sz"], round(p["sz"], d))
            self.assertLessEqual(p["sz"] * mark, m * l + 1e-6)
            self.assertGreater(p["sz"] * mark, m * l - mark * 10 ** -d - 1e-6)
            for px in [p["limit_px"], p["sl"]] + [x for x, _ in p["tp_legs"]]:
                self.assertTrue(valid_px(px, d), (sym, px))
            self.assertAlmostEqual(sum(s for _, s in p["tp_legs"]), p["sz"], places=d)
            if side == 1:
                self.assertTrue(p["liq"] < p["sl"] < mark < p["tp_legs"][0][0] <= p["limit_px"] * 2)
                self.assertGreater(p["limit_px"], mark)
            else:
                self.assertTrue(p["liq"] > p["sl"] > mark > p["tp_legs"][0][0])
                self.assertLess(p["limit_px"], mark)
            print(sym, "mark", mark, "sz", p["sz"], "liq %.6g" % p["liq"], "sl", p["sl"], "tps", p["tp_legs"], p["tp_note"])

    def test_liq_formula(self):
        # 10x long, maxLev 40: mm rate 1.25%, liq ~ entry*(1-0.1+0.0125)/(1-0.0125)
        liq = C.liq_price(100.0, 1.0, 1, 10.0, 40)
        self.assertAlmostEqual(liq, 100 - (10 - 1.25) / (1 - 0.0125), places=9)
        liq_s = C.liq_price(100.0, 1.0, -1, 10.0, 40)
        self.assertAlmostEqual(liq_s, 100 + (10 - 1.25) / (1 + 0.0125), places=9)

    def test_caps(self):
        a, mark = M["BTC"]
        with self.assertRaisesRegex(TradeError, "over your max"):
            C.plan_open("BTC", 1, 51, 10, {}, a, mark, CFG)
        cap = min(40, a["maxLeverage"])
        with self.assertRaisesRegex(TradeError, "leverage"):
            C.plan_open("BTC", 1, 20, cap + 1, {}, a, mark, CFG)
        e, emark = M["ETH"]
        with self.assertRaisesRegex(TradeError, "leverage"):
            C.plan_open("ETH", 1, 20, 11, {}, e, emark, CFG)
        with self.assertRaisesRegex(TradeError, "hard cap"):
            C.plan_open("ETH", 1, 20, 5, {"slip": "5.1"}, e, emark, CFG)
        with self.assertRaisesRegex(TradeError, "minimum"):
            C.plan_open("ETH", 1, 1, 2, {}, e, emark, CFG)
        self.assertEqual(C.lev_cap("XYZ", {"default": 10}, 3), 3)

    def test_sl_beyond_liq_and_custom(self):
        a, mark = M["BTC"]
        with self.assertRaisesRegex(TradeError, "liquidation"):
            C.plan_open("BTC", 1, 20, 40, {"sl": "200%"}, a, mark, CFG)   # 200% ROE at 40x = 5% price move
        p = C.plan_open("BTC", 1, 20, 10, {"tp": "20%,40%", "sl": "10%", "partial": "30"}, a, mark, CFG)
        self.assertAlmostEqual(p["tp_legs"][0][0] / mark, 1.02, places=3)   # 20% ROE / 10x = 2% price
        self.assertAlmostEqual(p["sl"] / mark, 0.99, places=3)              # 10% ROE / 10x = 1% price

    def test_small_tp_halves_single(self):
        e, emark = M["ETH"]
        p = C.plan_open("ETH", 1, 3, 5, {}, e, emark, CFG)   # ~$15 notional -> halves < $10
        self.assertEqual(len(p["tp_legs"]), 1)
        self.assertIn("under $10", p["tp_note"])

    def test_parse(self):
        self.assertEqual(C.parse_trade_args(["btc", "20", "10x"])[:3], ("BTC", 20.0, 10))
        with self.assertRaises(TradeError):
            C.parse_trade_args(["BTC", "20"])
        with self.assertRaises(TradeError):
            C.parse_trade_args(["BTC", "20", "10x", "foo=1"])

class Quick(unittest.TestCase):
    def test_parse_quick(self):
        for t, exp in (("/ql btc 2$", (1, "BTC", 2.0)), ("/QS ETH $2", (-1, "ETH", 2.0)), ("/Ql sol 2.5", (1, "SOL", 2.5)),
                       ("/qs eth 2 $", (-1, "ETH", 2.0)), ("/QL BTC $ 20", (1, "BTC", 20.0)), ("/ql@mybot kpepe 5", (1, "KPEPE", 5.0))):
            self.assertEqual(C.parse_quick(t), exp, t)
        for bad in ("/ql btc", "/ql 2 btc", "/ql btc two", "/qx btc 2", "/ql btc 0"):
            with self.assertRaises(TradeError, msg=bad):
                C.parse_quick(bad)

    def test_parse_amount(self):
        self.assertEqual(C.parse_amount("$12.5"), 12.5)
        self.assertEqual(C.parse_amount("7$"), 7.0)
        with self.assertRaises(TradeError):
            C.parse_amount("abc")

    def test_lev_buttons(self):
        self.assertEqual(C.lev_buttons("BTC", {"BTC": 40, "default": 10}, 40), [1, 3, 5, 10, 20, 40])
        self.assertEqual(C.lev_buttons("BTC", {"BTC": 40, "default": 10}, 25), [1, 3, 5, 10, 20])
        self.assertEqual(C.lev_buttons("ETH", {"BTC": 40, "default": 10}, 25), [1, 3, 5, 10])
        self.assertEqual(C.lev_buttons("XYZ", {"default": 10}, 3), [1, 3])

    def test_quick_lev_and_tp(self):
        cfg = dict(CFG, default_lev={"default": 10}, quick_lev_source="default")
        self.assertEqual(C.quick_lev("BTC", cfg, 40), 10)
        self.assertEqual(C.quick_lev("XYZ", cfg, 5), 5)
        self.assertEqual(C.quick_lev("BTC", dict(cfg, quick_lev_source="cap"), 40), 40)
        self.assertEqual(C.quick_lev("BTC", dict(cfg, default_lev={"default": 10, "BTC": 20}), 40), 20)
        self.assertAlmostEqual(C.quick_tp_px(100.0, 1, 10, 2, 1), 110.0)
        self.assertAlmostEqual(C.quick_tp_px(100.0, -1, 10, 2, 1), 90.0)
        self.assertAlmostEqual(C.quick_tp_px(100.0, 1, 10, 2, 10), 101.0)   # 10% ROE at 10x = 1% price
        a, mark = M["BTC"]
        tp = C.quick_tp_px(mark, 1, 10, a["szDecimals"], 10)
        self.assertTrue(valid_px(tp, a["szDecimals"]))
        self.assertAlmostEqual(tp / mark, 1.01, places=3)

    def test_plan_quick_caps(self):
        cfg = dict(CFG, default_lev={"default": 10}, quick_lev_source="default")
        a, mark = M["ETH"]
        q = C.plan_quick("ETH", 1, 2, a, mark, cfg)
        self.assertEqual(q["lev"], 10)
        self.assertLessEqual(q["notional"], 20 + 1e-9)
        with self.assertRaisesRegex(TradeError, "over your max"):
            C.plan_quick("ETH", 1, 60, a, mark, cfg)
        with self.assertRaisesRegex(TradeError, "minimum"):
            C.plan_quick("ETH", 1, 0.5, a, mark, cfg)
        with self.assertRaisesRegex(TradeError, "insufficient"):
            C.check_balance(1.0, 2.0, 0.01)
        C.check_balance(5.0, 2.0, 0.01)

    def test_none_tp_sl(self):
        a, mark = M["BTC"]
        p = C.plan_open("BTC", 1, 20, 10, {"tp": "none", "sl": "none"}, a, mark, CFG)
        self.assertIsNone(p["sl"]); self.assertEqual(p["tp_legs"], [])
        p = C.plan_open("BTC", -1, 20, 10, {"tp": "30%", "sl": "none"}, a, mark, CFG)
        self.assertEqual(len(p["tp_legs"]), 1); self.assertLess(p["tp_legs"][0][0], mark)


class ROE(unittest.TestCase):
    def test_conversion(self):
        self.assertAlmostEqual(C.roe_to_price_pct(10, 10), 1.0)
        self.assertAlmostEqual(C.roe_to_price_pct(100, 40), 2.5)
        self.assertAlmostEqual(C.price_pct_to_roe(1, 10), 10.0)
        a, mark = M["BTC"]
        p = C.plan_open("BTC", 1, 20, 10, {"tp": "10%", "sl": "10%"}, a, mark, CFG)
        self.assertAlmostEqual(p["tp_legs"][0][0] / mark, 1.01, places=3)
        self.assertAlmostEqual(p["sl"] / mark, 0.99, places=3)
        self.assertAlmostEqual(C.roe_at(p["tp_legs"][0][0], mark, 1, 10), 10.0, places=1)
        self.assertAlmostEqual(C.roe_at(p["sl"], mark, 1, 10), -10.0, places=1)
        s = C.plan_open("BTC", -1, 20, 5, {"tp": "10%", "sl": "10%"}, a, mark, CFG)   # short: 2% price
        self.assertAlmostEqual(s["tp_legs"][0][0] / mark, 0.98, places=3)
        self.assertAlmostEqual(s["sl"] / mark, 1.02, places=3)
        # price values are still prices
        q = C.plan_open("BTC", 1, 20, 10, {"tp": str(round(mark * 1.03)), "sl": str(round(mark * 0.98))}, a, mark, CFG)
        self.assertAlmostEqual(q["tp_legs"][0][0] / mark, 1.03, places=3)
        self.assertAlmostEqual(q["sl"] / mark, 0.98, places=3)

    def test_builtin_defaults_unchanged_but_roe_display(self):
        a, mark = M["BTC"]
        p = C.plan_open("BTC", 1, 20, 10, {}, a, mark, CFG)
        dist = min(0.02 * mark, abs(mark - p["liq"]) / 2)
        self.assertAlmostEqual(p["sl"], mark - dist, delta=mark * 1e-4)          # same SL behaviour: 2% price
        self.assertAlmostEqual(p["tp_legs"][0][0], mark + dist * 1.5, delta=mark * 1e-4)
        self.assertAlmostEqual(p["tp_legs"][1][0], mark + dist * 3.0, delta=mark * 1e-4)
        self.assertAlmostEqual(C.roe_at(p["sl"], mark, 1, 10), -20.0, places=0)  # 2% price x 10x = -20% ROE

    def test_sl_beyond_liquidation_rejected_in_roe(self):
        a, mark = M["BTC"]
        lroe40 = C.liq_roe(mark, 1, 40, a["maxLeverage"])
        self.assertLess(lroe40, 100)                                               # 100% ROE at 40x is past liq
        with self.assertRaisesRegex(TradeError, "liquidation"):
            C.plan_open("BTC", 1, 20, 40, {"sl": "100%"}, a, mark, CFG)
        with self.assertRaisesRegex(TradeError, "liquidation"):
            C.plan_open("BTC", -1, 20, 40, {"sl": f"{lroe40 + 5:g}%"}, a, mark, CFG)
        p = C.plan_open("BTC", 1, 20, 40, {"sl": f"{lroe40 * 0.5:g}%"}, a, mark, CFG)   # inside liq: ok
        self.assertIsNotNone(p["sl"])
        # at 1x long, 100% ROE is exactly the liq boundary region: short at 1x has liq < 100%
        lroe1s = C.liq_roe(mark, -1, 1, a["maxLeverage"])
        self.assertLess(lroe1s, 100)

    def test_preset_hiding(self):
        a, mark = M["BTC"]
        amax = a["maxLeverage"]
        vis40 = [v for v in C.ROE_PRESETS if C.sl_preset_ok(v, mark, 1, 40, amax)]
        self.assertEqual(vis40, [10, 25, 50])                                       # 100% hidden at 40x
        vis10 = [v for v in C.ROE_PRESETS if C.sl_preset_ok(v, mark, 1, 10, amax)]
        self.assertEqual(vis10, [10, 25, 50])                                       # liq ~88.6% ROE at 10x
        vis5 = [v for v in C.ROE_PRESETS if C.sl_preset_ok(v, mark, 1, 5, amax)]
        self.assertEqual(vis5, [10, 25, 50])
        vis3 = [v for v in C.ROE_PRESETS if C.sl_preset_ok(v, mark, 1, 3, amax)]
        self.assertEqual(vis3, [10, 25, 50])
        # low-maintenance coin (maxLev 40) at 1x: liq ~100% ROE -> 100 preset hidden (at/beyond)
        self.assertEqual([v for v in C.ROE_PRESETS if C.sl_preset_ok(v, mark, 1, 1, 40)], [10, 25, 50])

    def test_fee_warning(self):
        a, mark = M["BTC"]
        self.assertAlmostEqual(C.round_trip_fee_roe(10), 0.864)
        p = C.plan_open("BTC", 1, 20, 10, {"tp": "0.5%"}, a, mark, CFG)             # 0.5% ROE < 0.864%
        self.assertTrue(any("below round-trip fees" in w for w in p["warnings"]))
        p = C.plan_open("BTC", 1, 20, 10, {"tp": "10%"}, a, mark, CFG)
        self.assertEqual(p["warnings"], [])
        p = C.plan_open("BTC", 1, 20, 40, {"tp": "3%"}, a, mark, CFG)               # 3% ROE < 3.456% at 40x
        self.assertTrue(p["warnings"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
