"""In-process simulation of button flows and quick commands with fake Telegram + fake exchange (nothing is sent)."""
import sys, time, unittest
import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hbbase as H
import hbcore as C

UID = 111

class FakeTG:
    def __init__(self): self.sent, self.calls, self.n = [], [], 1000
    def call(self, m, p, timeout=40): self.calls.append((m, p)); return {"ok": True}
    def send(self, chat, text, markup=None):
        self.n += 1; self.sent.append((text, markup)); return self.n
    def unbutton(self, chat, mid): pass
    def last(self): return self.sent[-1][0]
    def buttons(self):
        mk = self.sent[-1][1] or {}
        return [b["callback_data"] for r in mk.get("inline_keyboard", []) for b in r]
    def labels(self):
        mk = self.sent[-1][1] or {}
        return [b["text"] for r in mk.get("inline_keyboard", []) for b in r]

class FakeEx:
    def __init__(self): self.log = []
    def update_leverage(self, lev, sym, is_cross=True): self.log.append(("lev", sym, lev, is_cross)); return {"status": "ok"}
    def order(self, sym, is_buy, sz, px, ot, reduce_only=False, cloid=None):
        self.log.append(("order", sym, is_buy, sz, px, ot, reduce_only, str(cloid)))
        if "limit" in ot: return {"status": "ok", "response": {"data": {"statuses": [{"filled": {"totalSz": str(sz), "avgPx": str(px), "oid": 1}}]}}}
        return {"status": "ok", "response": {"data": {"statuses": [{"resting": {"oid": 2}}]}}}
    def bulk_orders(self, reqs):
        self.log.append(("bulk", reqs)); return {"status": "ok", "response": {"data": {"statuses": [{"resting": {"oid": 3}}] * len(reqs)}}}
    def bulk_cancel(self, reqs):
        self.log.append(("cancel", reqs)); return {"status": "ok", "response": {"data": {"statuses": ["success"] * len(reqs)}}}

class FakeInfo:
    def __init__(self): self.withdrawable, self.pos, self.oo = 100.0, [], []
    def user_state(self, a):
        return {"withdrawable": str(self.withdrawable), "assetPositions": [{"position": p} for p in self.pos],
                "marginSummary": {"accountValue": "100", "totalMarginUsed": "0"}}
    def frontend_open_orders(self, a): return self.oo
    def spot_user_state(self, a): return {"balances": []}

class FakeHL:
    mode_val = "standard"
    def mode(self): return self.mode_val
    def available(self, coin=None, side=1):
        if self.mode_val in ("unified", "portfolio"):
            return self.avail, self.mode_val, self.spot_total
        return float(self.info.withdrawable), "standard", None
    def __init__(self):
        self.avail, self.spot_total = 100.0, 100.0
        self.ex, self.info, self.trade_block, self.taker, self.ts = FakeEx(), FakeInfo(), None, 0.00045, time.time()
        self.assets = {"BTC": {"name": "BTC", "szDecimals": 5, "maxLeverage": 40, "mark": 50000.0, "delisted": False},
                       "ETH": {"name": "ETH", "szDecimals": 4, "maxLeverage": 25, "mark": 2000.0, "delisted": False},
                       "KPEPE": {"name": "kPEPE", "szDecimals": 0, "maxLeverage": 10, "mark": 0.01, "delisted": False}}
    def asset(self, sym):
        a = self.assets.get(sym.strip().upper())
        if not a: raise H.TradeError(f"unknown coin '{sym}'. Use the ticker, e.g. BTC, ETH, SOL")
        return a, a["mark"]

def mk(**cfg):
    c = {"network": "testnet", "max_margin": 50.0, "lev_caps": {"BTC": 40, "default": 10}, "slip_pct": 0.5, "offset": 0, "allowed_user_id": UID}
    c.update(cfg)
    b = H.Bot(tg=FakeTG(), hl=FakeHL(), cfg=c, main_addr="0xmain")
    b._mid = 0
    return b

def text(b, t, uid=UID):
    b._mid += 1
    b.process({"message": {"message_id": b._mid, "from": {"id": uid}, "chat": {"id": uid, "type": "private"}, "text": t}}, UID)

def tap(b, data, uid=UID):
    b._mid += 1
    b.process({"callback_query": {"id": "c", "from": {"id": uid}, "data": data,
                                  "message": {"message_id": b.tg.n, "chat": {"id": uid}}}}, UID)

def orders(b): return [x for x in b.hl.ex.log if x[0] in ("order", "bulk")]

class Flows(unittest.TestCase):
    def test_unauthorized_ignored(self):
        b = mk(); text(b, "/ql btc 5", uid=999); tap(b, "qca", uid=999)
        self.assertEqual(b.tg.sent, []); self.assertEqual(b.hl.ex.log, [])

    def test_guided_long_full(self):
        b = mk()
        text(b, "LONG"); self.assertIn("type the coin", b.tg.last())
        text(b, "dogex"); self.assertIn("unknown coin", b.tg.last())
        text(b, "btc"); self.assertIn("Mark 50,000", b.tg.last()); self.assertIn("coin max 40x", b.tg.last())
        self.assertEqual([d for d in b.tg.buttons() if d[2:].isdigit()], ["f:5", "f:10", "f:20", "f:50"])
        text(b, "$60"); self.assertIn("over your max", b.tg.last())
        tap(b, "f:20"); self.assertIn("Leverage?", b.tg.last())
        self.assertEqual([d for d in b.tg.buttons() if d[2:].isdigit()], ["f:1", "f:3", "f:5", "f:10", "f:20", "f:40"])
        tap(b, "f:back"); self.assertIn("$ margin?", b.tg.last())
        text(b, "20"); tap(b, "f:other"); self.assertIn("Type leverage", b.tg.last())
        text(b, "41"); self.assertIn("1-40x", b.tg.last())
        text(b, "10x"); self.assertIn("Take profit", b.tg.last())
        tap(b, "f:3"); self.assertIn("Stop loss", b.tg.last())
        tap(b, "f:back"); self.assertIn("Take profit", b.tg.last())
        tap(b, "f:3"); tap(b, "f:1")
        s = b.tg.last(); self.assertIn("LONG BTC", s); self.assertIn("Size: 0.004 BTC", s); self.assertIn("Est. liquidation", s)
        self.assertIn("Stop loss: 49,950", s); self.assertIn("Final TP: 50,150", s); self.assertIn("Confirm", b.tg.labels()[0])   # 1% / 3% ROE at 10x = 0.1% / 0.3% price
        self.assertIn("-1.00% ROE (price -0.10%)", s); self.assertIn("+3.00% ROE (price +0.30%)", s)
        self.assertEqual(orders(b), [])                       # nothing sent before confirm
        y = b.tg.buttons()[0]; tap(b, y)
        lev = [x for x in b.hl.ex.log if x[0] == "lev"][0]; self.assertEqual(lev, ("lev", "BTC", 10, False))
        o = [x for x in b.hl.ex.log if x[0] == "order"][0]
        self.assertTrue(o[2]); self.assertEqual(o[3], 0.004); self.assertEqual(o[5], {"limit": {"tif": "Ioc"}}); self.assertFalse(o[6])
        bulk = [x for x in b.hl.ex.log if x[0] == "bulk"][0][1]
        self.assertEqual([r["order_type"]["trigger"]["tpsl"] for r in bulk], ["sl", "tp"]); self.assertTrue(all(r["reduce_only"] for r in bulk))
        self.assertIn("Filled 0.004 BTC", b.tg.last())
        n = len(b.hl.ex.log); tap(b, y); self.assertEqual(len(b.hl.ex.log), n)   # replay does nothing

    def test_flow_timeout_and_cancel(self):
        b = mk(); text(b, "SHORT"); b.flow["exp"] = time.time() - 1; text(b, "ETH")
        self.assertIn("timed out", b.tg.last()); self.assertIsNone(b.flow)
        text(b, "SHORT"); tap(b, "f:cancel"); self.assertIn("Cancelled", b.tg.last()); self.assertIsNone(b.flow)

    def test_guided_errors(self):
        b = mk(); text(b, "SHORT"); text(b, "ETH")
        self.assertEqual([d for d in b.tg.buttons() if d[2:].isdigit()], ["f:5", "f:10", "f:20", "f:50"])
        text(b, "0.5"); self.assertIn("too small", b.tg.last())
        text(b, "5"); self.assertEqual([d for d in b.tg.buttons() if d[2:].isdigit()], ["f:1", "f:3", "f:5", "f:10"])
        tap(b, "f:1"); self.assertIn("under the $10 minimum", b.tg.last())
        b.hl.info.withdrawable = 2.0
        tap(b, "f:3"); tap(b, "f:none"); tap(b, "f:none")
        self.assertIn("insufficient perps balance", b.tg.last()); self.assertEqual(orders(b), [])

    def test_quick_long_and_dup(self):
        b = mk()
        text(b, "/ql btc 2$")
        lev = [x for x in b.hl.ex.log if x[0] == "lev"][0]; self.assertEqual(lev[2], 10)
        os_ = [x for x in b.hl.ex.log if x[0] == "order"]
        self.assertEqual(len(os_), 2); self.assertEqual(os_[0][3], 0.0004)
        self.assertEqual(os_[0][4], 50250.0)                       # mark + 0.5%
        tp = os_[1]; self.assertTrue(tp[6]); self.assertEqual(tp[5]["trigger"]["tpsl"], "tp"); self.assertEqual(tp[5]["trigger"]["triggerPx"], 50752.0)    # quick TP 10% ROE at 10x = 1% above the 50,250 fill
        self.assertIn("+10% ROE, price +1.00%", b.tg.last())
        self.assertIn("filled 0.0004", b.tg.last()); self.assertIn("No stop loss", b.tg.last()); self.assertIn("placed", b.tg.last())
        text(b, "/QL BTC $2"); self.assertIn("Ignored duplicate", b.tg.last()); self.assertEqual(len([x for x in b.hl.ex.log if x[0] == "order"]), 2)

    def test_quick_short_caps(self):
        b = mk()
        text(b, "/QS ETH $60"); self.assertIn("over your max", b.tg.last())
        text(b, "/qs eth 0.5"); self.assertIn("minimum", b.tg.last())
        text(b, "/qs doge 5"); self.assertIn("unknown coin", b.tg.last())
        b.hl.info.withdrawable = 1
        text(b, "/qs eth 5"); self.assertIn("insufficient", b.tg.last())
        self.assertEqual([x for x in b.hl.ex.log if x[0] == "order"], [])
        b.hl.info.withdrawable = 100; b.cfg["quick_tp_pct"] = 5
        text(b, "/Qs kpepe 2")
        o = [x for x in b.hl.ex.log if x[0] == "order"]; self.assertEqual(o[0][1], "kPEPE"); self.assertFalse(o[0][2])
        self.assertAlmostEqual(o[1][5]["trigger"]["triggerPx"], 0.0099)     # 5% ROE at 10x = 0.5% below the 0.00995 fill

    def test_qc_close_and_all(self):
        b = mk()
        b.hl.info.pos = [{"coin": "BTC", "szi": "0.001", "unrealizedPnl": "1.5"}, {"coin": "ETH", "szi": "-0.01", "unrealizedPnl": "-0.2"}]
        b.hl.info.oo = [{"coin": "BTC", "oid": 7}, {"coin": "ETH", "oid": 8}]
        text(b, "/QC"); self.assertIn("qc:BTC", b.tg.buttons()); self.assertIn("qca", b.tg.buttons())
        tap(b, "qc:BTC")
        o = [x for x in b.hl.ex.log if x[0] == "order"][0]
        self.assertEqual((o[1], o[2], o[3], o[6]), ("BTC", False, 0.001, True)); self.assertEqual(o[4], 49750.0)
        self.assertEqual([x for x in b.hl.ex.log if x[0] == "cancel"][0][1], [{"coin": "BTC", "oid": 7}])
        self.assertIn("Closed", b.tg.last())
        n = len(b.hl.ex.log); tap(b, "qc:BTC"); self.assertEqual(len(b.hl.ex.log), n)   # double tap ignored
        text(b, "/qc"); tap(b, "qca"); self.assertIn("Close ALL", b.tg.last()); n = len(b.hl.ex.log)
        self.assertEqual(len(b.hl.ex.log), n)        # needs confirm
        tap(b, b.tg.buttons()[0]); self.assertEqual(len([x for x in b.hl.ex.log if x[0] == "order"]), 3)

    def test_close_menu_confirm(self):
        b = mk(); b.hl.info.pos = [{"coin": "ETH", "szi": "-0.01", "unrealizedPnl": "0"}]
        text(b, "CLOSE"); tap(b, "cl:ETH"); self.assertIn("CLOSE ETH", b.tg.last()); self.assertEqual(orders(b), [])
        tap(b, b.tg.buttons()[0]); o = [x for x in b.hl.ex.log if x[0] == "order"][0]
        self.assertTrue(o[2]); self.assertTrue(o[6]); self.assertEqual(o[4], 2010.0)

    def test_settings_buttons(self):
        b = mk()
        text(b, "SETTINGS"); self.assertIn("SETTINGS", b.tg.last())
        tap(b, "s:maxm"); tap(b, "s:maxm:25"); self.assertEqual(b.cfg["max_margin"], 25.0)
        tap(b, "s:maxm"); text(b, "5000"); self.assertIn("<= $1000", b.tg.last()); text(b, "$40"); self.assertEqual(b.cfg["max_margin"], 40.0)
        tap(b, "s:slip"); text(b, "6"); self.assertIn("5%", b.tg.last()); tap(b, "s:slip:1"); self.assertEqual(b.cfg["slip_pct"], 1.0)
        tap(b, "s:dlev"); tap(b, "s:dlev:BTC"); self.assertIn("s:dlev:BTC:40", b.tg.buttons()); tap(b, "s:dlev:BTC:20")
        self.assertEqual(b.cfg["default_lev"]["BTC"], 20)
        tap(b, "s:dlev"); text(b, "eth"); tap(b, "s:dlev:ETH:5"); self.assertEqual(b.cfg["default_lev"]["ETH"], 5)
        tap(b, "s:dlev"); tap(b, "s:dlev:default"); tap(b, "s:dlev:default:3"); self.assertEqual(b.cfg["default_lev"]["default"], 3)
        tap(b, "s:dlev"); tap(b, "s:dlev:BTC"); tap(b, "s:dlev:BTC:reset"); self.assertNotIn("BTC", b.cfg["default_lev"])
        tap(b, "s:cap"); tap(b, "s:cap:ETH"); self.assertNotIn("s:cap:ETH:40", b.tg.buttons()); tap(b, "s:cap:ETH:20")
        self.assertEqual(b.cfg["lev_caps"]["ETH"], 20)
        tap(b, "s:dtp"); self.assertIn("s:dtp:100", b.tg.buttons()); self.assertNotIn("s:dtp:1", b.tg.buttons())
        tap(b, "s:dtp:25"); tap(b, "s:dsl"); tap(b, "s:dsl:50"); self.assertEqual((b.cfg["default_tp_pct"], b.cfg["default_sl_pct"]), (25.0, 50.0))
        self.assertIn("Default TP: 25% ROE", b.tg.last()); self.assertIn("Default SL: 50% ROE", b.tg.last())
        tap(b, "s:dtp"); tap(b, "s:dtp:builtin"); self.assertIsNone(b.cfg["default_tp_pct"])
        tap(b, "s:qtp"); text(b, "7%"); self.assertEqual(b.cfg["quick_tp_pct"], 7.0)
        tap(b, "s:qls"); tap(b, "s:qls:cap"); self.assertEqual(b.cfg["quick_lev_source"], "cap")
        text(b, "/ql btc 2"); self.assertEqual([x for x in b.hl.ex.log if x[0] == "lev"][-1][2], 40)
        tap(b, "s:net"); tap(b, "s:net:mainnet"); self.assertIn("REAL MONEY", b.tg.last()); self.assertEqual(b.cfg["network"], "testnet")
        self.assertEqual(orders(b)[0][0], "order")

    def test_disabled_and_help(self):
        b = mk(); b.hl.ex = None; b.hl.trade_block = "trading disabled: agent key missing"
        text(b, "/ql btc 5"); self.assertEqual(b.tg.last(), "trading disabled: agent key missing")
        text(b, "LONG"); self.assertEqual(b.tg.last(), "trading disabled: agent key missing")
        text(b, "/help"); self.assertIn("/QL", b.tg.last()); self.assertIn("keyboard", b.tg.sent[-1][1])
        text(b, "/positions"); self.assertIn("Positions", b.tg.last())

class ROEFlows(unittest.TestCase):
    def guided_to_sl(self, b, coin, lev):
        text(b, "LONG"); text(b, coin); tap(b, "f:20"); text(b, f"{lev}x")
        self.assertIn("Take profit % ROE", b.tg.last())

    def test_guided_presets_and_sl_hiding(self):
        b = mk(); self.guided_to_sl(b, "btc", 10)
        self.assertEqual([d for d in b.tg.buttons() if d[2:].isdigit()], ["f:10", "f:25", "f:50", "f:100"])
        self.assertIn("f:default", b.tg.buttons()); self.assertIn("f:none", b.tg.buttons())
        tap(b, "f:25"); self.assertIn("Stop loss % ROE", b.tg.last())
        self.assertIn("Est. liquidation at 10x", b.tg.last())
        self.assertEqual([d for d in b.tg.buttons() if d[2:].isdigit()], ["f:10", "f:25", "f:50"])   # 100% ROE hidden at 10x
        self.assertIn("Hidden (at or beyond liquidation): 100%", b.tg.last())
        tap(b, "f:50")
        s = b.tg.last(); self.assertIn("+25.00% ROE (price +2.50%)", s); self.assertIn("-50.00% ROE (price -5.00%)", s)
        self.assertEqual(orders(b), [])

    def test_guided_typed_sl_beyond_liq_rejected(self):
        b = mk(); self.guided_to_sl(b, "btc", 40)
        tap(b, "f:10"); self.assertIn("Stop loss % ROE", b.tg.last())
        self.assertNotIn("f:100", b.tg.buttons())
        text(b, "100"); self.assertIn("beyond liquidation", b.tg.last())
        self.assertIn("Stop loss % ROE", b.tg.last())
        text(b, "25% ROE")
        s = b.tg.last(); self.assertIn("LONG BTC", s); self.assertIn("ROE (price -0.62%)", s); self.assertIn("-24.96% ROE (price -0.62%)", s)   # 25% ROE after price rounding to 49,688

    def test_guided_builtin_default_display(self):
        b = mk(); self.guided_to_sl(b, "btc", 10)
        tap(b, "f:default"); tap(b, "f:default")
        s = b.tg.last()
        self.assertIn("Stop loss: 49,000", s)                      # built-in 2% price move unchanged
        self.assertIn("-20.00% ROE (price -2.00%)", s)             # displayed as ROE at 10x
        self.assertIn("+30.00% ROE (price +3.00%)", s)             # TP1 = 1.5x SL distance = 3% price
        self.assertIn("+60.00% ROE (price +6.00%)", s)             # TP2 = 3x = 6% price

    def test_command_tp_sl_roe_and_price_and_fee_warning(self):
        b = mk()
        text(b, "/long BTC 20 10x tp=10% sl=10%")
        s = b.tg.last(); self.assertIn("+10.00% ROE (price +1.00%)", s); self.assertIn("-10.00% ROE (price -1.00%)", s)
        self.assertNotIn("below round-trip fees", s)
        text(b, "/long BTC 20 10x tp=51500 sl=49000")              # prices stay prices
        s = b.tg.last(); self.assertIn("Final TP: 51,500", s); self.assertIn("+30.00% ROE (price +3.00%)", s)
        text(b, "/short BTC 20 40x tp=0.5%")
        self.assertIn("below round-trip fees", b.tg.last())
        text(b, "/long BTC 20 40x sl=100%")
        self.assertIn("liquidation", b.tg.last())
        self.assertEqual(orders(b), [])

    def test_quick_fee_warning(self):
        b = mk(); b.cfg["quick_tp_pct"] = 0.5
        text(b, "/ql btc 2")
        self.assertIn("below round-trip fees", b.tg.last())
        b2 = mk(); text(b2, "/ql eth 2")
        self.assertNotIn("below round-trip fees", b2.tg.last())


class Unified(unittest.TestCase):
    def setUp(self):
        global HLMOD
        HLMOD = H
        self.posts = []

    def mkhl(self, mode_raw, perps_wd="0.0"):
        h = object.__new__(HLMOD.HL)
        h.main, h._mode, h._mode_ts, h._taker = "0xmain", None, 0, 0.00045
        calls = self.posts
        def post(body):
            calls.append(body["type"])
            if body["type"] == "userAbstraction":
                if isinstance(mode_raw, Exception): raise mode_raw
                return mode_raw
            if body["type"] == "spotClearinghouseState":
                return {"balances": [{"coin": "USDC", "total": "11.479218", "hold": "0.0"}]}
            if body["type"] == "activeAssetData":
                return {"availableToTrade": ["11.479218", "11.479218"]}
        h.info_post = post
        class I: pass
        h.info = I(); h.info.user_state = lambda u: {"withdrawable": perps_wd}
        return h

    def test_modes(self):
        self.assertEqual(self.mkhl("unifiedAccount").available("BTC"), (11.479218, "unified", 11.479218))
        self.assertEqual(self.mkhl("portfolioMargin").available("BTC", -1)[:2], (11.479218, "portfolio"))
        self.assertEqual(self.mkhl("default").available("BTC")[1], "standard")
        self.assertEqual(self.mkhl("default", "7.5").available("BTC")[0], 7.5)
        self.assertEqual(self.mkhl(RuntimeError("x")).available("BTC")[1], "standard")
        h = self.mkhl("unifiedAccount"); self.posts.clear(); h.available(); h.available()
        self.assertEqual(self.posts.count("userAbstraction"), 1)   # cached

    def test_unified_fallback_spot(self):
        h = self.mkhl("unifiedAccount")
        self.assertEqual(h.available(None)[0], 11.479218)

    def test_error_messages(self):
        with self.assertRaisesRegex(C.TradeError, r"not enough available to trade \(unified\): \$11.48"):
            C.check_balance(11.479218, 20, 0.01, "unified")
        with self.assertRaisesRegex(C.TradeError, "insufficient perps balance"):
            C.check_balance(1, 20, 0.01, "standard")
        C.check_balance(11.479218, 5, 0.01, "unified")

    def test_flow_unified_quick(self):
        b = mk(); b.hl.mode_val = "unified"; b.hl.avail = 11.479218; b.hl.spot_total = 11.479218
        b.hl.info.withdrawable = 0.0
        text(b, "/ql btc 5")
        self.assertIn("filled", b.tg.last())
        for t in list(b.recent): b.recent[t] = 0
        text(b, "/ql btc 20"); self.assertIn("not enough available to trade (unified): $11.48", b.tg.last())
        text(b, "BALANCE"); self.assertIn("Account mode: UNIFIED", b.tg.last()); self.assertIn("Available to trade: $11.48", b.tg.last())
        text(b, "LONG"); text(b, "BTC"); text(b, "5"); tap(b, "f:10"); tap(b, "f:default"); tap(b, "f:default")
        self.assertIn("Available to trade (unified): $11.48", b.tg.last())

    def test_flow_standard_unchanged(self):
        b = mk(); b.hl.info.withdrawable = 1.0
        text(b, "/ql btc 5"); self.assertIn("insufficient perps balance", b.tg.last())
        text(b, "BALANCE"); self.assertIn("Account mode: standard", b.tg.last())

if __name__ == "__main__":
    unittest.main(verbosity=1)
