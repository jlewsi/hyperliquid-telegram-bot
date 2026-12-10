"""Stub tests for the public multi-user bot. No network, no real orders, keys are generated at runtime."""
import json, os, secrets, sys, tempfile, time, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hyperbot_public as P
import recap as R
import test_flows as TF
from eth_account import Account

OP = 999


class FakeMarket:
    def __init__(self, net):
        self.network, self.url, self.idx, self.assets = net, "http://fake", {0: "BTC", 1: "ETH"}, {}


def new_acct():
    k = "0x" + secrets.token_hex(32)
    return k, Account.from_key(k).address


class Env:
    def __init__(self, **over):
        self.tmp = tempfile.mkdtemp()
        s = dict(P.DEFAULT_SETTINGS, operator_telegram_id=OP, disabled_flag_path=os.path.join(self.tmp, "disabled"),
                 status_path=os.path.join(self.tmp, "status.json"), timezone="America/New_York")
        s.update(over)
        self.tg = TF.FakeTG()
        self.deleted, self.delete_ok, self.approved = [], True, set()
        orig = self.tg.call

        def call(m, p, timeout=40):
            if m == "deleteMessage":
                self.deleted.append(p["message_id"]); return {"ok": self.delete_ok}
            return orig(m, p, timeout)
        self.tg.call = call
        self.hls = {}

        def make_hl(market, main, wallet, block, rec):
            h = TF.FakeHL()
            h.trade_block = block
            if block:
                h.ex = None
            h.wallet_addr = wallet.address if wallet is not None else None
            return h
        self.store = P.Store(os.path.join(self.tmp, "users.db"))
        self.vault = P.Vault(P.Vault.generate())
        self.act = P.ActivityLog(os.path.join(self.tmp, "activity"), P.tz(s), 30)
        self.app = P.App(s, self.tg, self.store, self.vault, self.act,
                         agent_check=lambda m, main, agent: (main.lower(), agent.lower()) in self.approved,
                         make_hl=make_hl, market_cls=FakeMarket)
        self.mid = 0

    def text(self, uid, t, chat_type="private", username=None):
        self.mid += 1
        self.app.process({"message": {"message_id": self.mid, "from": {"id": uid, "username": username or f"u{uid}"},
                                      "chat": {"id": uid if chat_type == "private" else -100, "type": chat_type}, "text": t}})
        return self.mid

    def tap(self, uid, data):
        self.mid += 1
        self.app.process({"callback_query": {"id": "c", "from": {"id": uid, "username": f"u{uid}"}, "data": data,
                                             "message": {"message_id": self.tg.n + self.mid, "chat": {"id": uid, "type": "private"}}}})

    def onboard(self, uid, approve=True):
        main_k, main = new_acct()
        ag_k, ag = new_acct()
        if approve:
            self.approved.add((main.lower(), ag.lower()))
        self.text(uid, "/start"); self.tap(uid, "acc")
        self.tap(uid, "w:main"); self.text(uid, main)
        self.tap(uid, "w:key"); self.text(uid, ag_k)
        return main_k, main, ag_k, ag

    def last(self):
        return self.tg.last()


class Public(unittest.TestCase):
    def test_encrypt_roundtrip_and_binding(self):
        v = P.Vault(P.Vault.generate())
        k, _ = new_acct()
        blob = v.enc(1, k)
        self.assertNotIn(k.encode(), blob)
        self.assertEqual(v.dec(1, blob), k)
        with self.assertRaises(Exception):
            v.dec(2, blob)                       # bound to the user id
        with self.assertRaises(Exception):
            P.Vault(P.Vault.generate()).dec(1, blob)   # wrong master key

    def test_onboarding_requires_disclaimer(self):
        e = Env()
        e.text(1, "/start")
        self.assertIn("acc", e.tg.buttons())
        e.tap(1, "w:main")
        self.assertIn("DISCLAIMER", e.last())
        e.text(1, "LONG")
        self.assertIn("accept the disclaimer", e.last())
        self.assertIn("operator logs activity and trades", e.tg.sent[0][0])

    def test_agent_key_stored_encrypted_and_masked(self):
        e = Env()
        main_k, main, ag_k, ag = e.onboard(1)
        r = e.store.get(1)
        self.assertEqual(r["agent_addr"], ag)
        self.assertNotIn(ag_k[2:].encode(), bytes(r["enc_key"]))
        with open(os.path.join(e.tmp, "users.db"), "rb") as f:
            self.assertNotIn(ag_k[2:].lower().encode(), f.read().lower())
        self.assertIn(e.mid, e.deleted)                       # key message deleted
        self.assertIn("verified and stored encrypted", e.last())
        self.assertNotIn(ag_k[2:], " ".join(t for t, _ in e.tg.sent))
        e.text(1, "/wallet")
        self.assertIn(P.mask_addr(ag), e.last())
        self.assertNotIn(ag, e.last())
        self.assertEqual(oct(os.stat(os.path.join(e.tmp, "users.db")).st_mode & 0o777), "0o600")

    def test_main_key_rejected(self):
        e = Env()
        main_k, main = new_acct()
        e.text(1, "/start"); e.tap(1, "acc"); e.tap(1, "w:main"); e.text(1, main)
        e.tap(1, "w:key"); e.text(1, main_k)
        self.assertIn("MAIN wallet private key", e.last())
        self.assertIsNone(e.store.get(1)["enc_key"])
        self.assertIn(e.mid, e.deleted)

    def test_unapproved_agent_rejected(self):
        e = Env()
        e.onboard(1, approve=False)
        self.assertIn("not an approved API wallet", e.last())
        self.assertIsNone(e.store.get(1)["enc_key"])

    def test_delete_failure_warns_and_stray_key_deleted(self):
        e = Env()
        e.delete_ok = False
        e.text(1, "/start")
        k, _ = new_acct()
        mid = e.text(1, k)                                   # not in the set-key flow
        self.assertIn(mid, e.deleted)
        self.assertIn("did NOT store", e.last())
        self.assertIn("could NOT delete", e.last())
        self.assertIsNone(e.store.get(1)["enc_key"])

    def test_bad_main_address(self):
        e = Env()
        e.text(1, "/start"); e.tap(1, "acc"); e.tap(1, "w:main"); e.text(1, "0x1234")
        self.assertIn("Not a valid address", e.last())
        self.assertIsNone(e.store.get(1)["main_addr"])

    def test_multi_user_isolation(self):
        e = Env()
        _, m1, _, a1 = e.onboard(1)
        e.text(2, "/start")
        e.text(1, "/setmax 20")
        e.text(2, "/setmax 100")
        self.assertEqual(json.loads(e.store.get(1)["cfg"])["max_margin"], 20.0)
        self.assertEqual(json.loads(e.store.get(2)["cfg"])["max_margin"], 100.0)
        e.text(2, "/ql BTC 5")
        self.assertIn("accept the disclaimer", e.last())
        s1, s2 = e.app.sessions[1], e.app.sessions[2]
        self.assertIsNot(s1.hl, s2.hl)
        self.assertEqual(s1.hl.wallet_addr, a1)
        self.assertIsNone(s2.hl.ex)
        e.text(1, "/ql BTC 5")
        self.assertIn("filled", e.last())
        self.assertTrue(TF.orders(s1))
        self.assertEqual(json.loads(e.store.get(1)["cfg"])["network"], "mainnet")   # default network

    def test_rate_limits(self):
        e = Env(user_orders_per_min=5, user_cmds_per_min=20)
        e.onboard(1)                                          # uses 6 messages
        for i in range(5):
            e.text(1, f"/ql BTC {5 + i}")
            self.assertIn("filled", e.last())
        e.text(1, "/ql BTC 20")
        self.assertIn("rate limit", e.last())
        n = len(e.tg.sent)
        for i in range(20):
            e.text(1, "/menu")
        self.assertIn("Slow down", e.last())
        sent = len(e.tg.sent)
        e.text(1, "/menu")
        self.assertEqual(len(e.tg.sent), sent)                # silent after the first warning

    def test_global_order_limit(self):
        e = Env(global_orders_per_min=2)
        e.onboard(1); e.onboard(2)
        e.text(1, "/ql BTC 5"); e.text(2, "/ql BTC 6")
        e.text(1, "/ql ETH 7")
        self.assertIn("global order limit", e.last())

    def test_admin_gating(self):
        e = Env()
        e.onboard(1)
        e.text(1, "/admin")
        self.assertIn("Unknown command", e.last())
        e.text(OP, "/admin")
        self.assertIn("Users: 2", e.last())
        self.assertIn("Users with API wallet: 1", e.last())
        self.assertNotIn("0x", e.last())

    def test_kill_switch(self):
        e = Env()
        e.onboard(1)
        open(e.app.s["disabled_flag_path"], "w").close()
        before = len(TF.orders(e.app.sessions[1]))
        e.text(1, "/ql BTC 5")
        self.assertIn("temporarily disabled", e.last())
        self.assertIn("take-profit / stop-loss orders already on the exchange stay live", e.last())
        self.assertEqual(len(TF.orders(e.app.sessions[1])), before)
        e.text(OP, "/admin")
        self.assertIn("DISABLED", e.last())
        os.remove(e.app.s["disabled_flag_path"])
        e.text(1, "/ql BTC 5")
        self.assertIn("filled", e.last())

    def test_groups_ignored_and_user_cap(self):
        e = Env(max_users=2)
        e.text(1, "/start", chat_type="group")
        self.assertEqual(e.tg.sent, [])
        e.text(1, "/start"); e.text(2, "/start")
        e.text(3, "/start")
        self.assertIn("user limit", e.last())
        self.assertIsNone(e.store.get(3))

    def test_key_delete_wipes_and_vacuums(self):
        e = Env()
        _, _, ag_k, _ = e.onboard(1)
        e.tap(1, "w:del"); e.tap(1, "w:delyes")
        self.assertIsNone(e.store.get(1)["enc_key"])
        self.assertIsNone(e.store.get(1)["agent_addr"])
        self.assertIn("deleted from the database", e.last())
        e.text(1, "/ql BTC 5")
        self.assertIn("trading disabled", e.last())

    def test_no_withdraw_wrapper(self):
        posted = []

        class Ex:
            def _post_action(self, action, sig, nonce):
                posted.append(action["type"])
                return {"status": "ok", "response": {"data": {"statuses": [{"filled": {"totalSz": "0.001", "avgPx": "50000"}}]}}}

            def post(self, path, payload=None):
                posted.append(("post", path)); return {}
        evs = []
        ex = P.guard_exchange(Ex(), evs.append, {0: "BTC"}.get)
        for t in ("withdraw3", "usdSend", "spotSend", "usdClassTransfer", "vaultTransfer", "approveAgent",
                  "subAccountTransfer", "sendAsset", "cancelByCloid", "setReferrer"):
            with self.assertRaises(RuntimeError):
                ex._post_action({"type": t}, None, 0)
            with self.assertRaises(RuntimeError):
                ex.post("/exchange", {"action": {"type": t}})
        self.assertEqual(posted, [])
        ex._post_action({"type": "updateLeverage", "asset": 0, "isCross": False, "leverage": 10}, None, 0)
        ex._post_action({"type": "order", "orders": [{"a": 0, "b": True, "p": "50100", "s": "0.001", "r": False,
                                                      "t": {"limit": {"tif": "Ioc"}}}]}, None, 0)
        ex.post("/info", {"type": "meta"})
        self.assertEqual(posted, ["updateLeverage", "order", ("post", "/info")])
        self.assertEqual(evs[0]["kind"], "entry"); self.assertEqual(evs[0]["lev"], 10); self.assertEqual(evs[0]["coin"], "BTC")

    def test_scrub_and_activity_log(self):
        k, _ = new_acct()
        self.assertNotIn(k[2:], P.scrub(f"oops {k} and {k[2:]}"))
        self.assertEqual(P.scrub("123456789:" + "A" * 35), "[REDACTED]")
        tmp = tempfile.mkdtemp()
        a = P.ActivityLog(tmp, P.tz({"timezone": "America/New_York"}), 30)
        a.write({"type": "error", "detail": "bad " + k})
        with open(os.path.join(tmp, a.day() + ".jsonl")) as f:
            self.assertNotIn(k[2:], f.read())
        self.assertEqual(oct(os.stat(os.path.join(tmp, a.day() + ".jsonl")).st_mode & 0o777), "0o600")
        open(os.path.join(tmp, "2000-01-01.jsonl"), "w").close()
        a.prune()
        self.assertFalse(os.path.exists(os.path.join(tmp, "2000-01-01.jsonl")))

    def test_recap_skip_and_content(self):
        e = Env()
        now = time.time()
        day, txt = R.build(e.app.s, e.act, e.store, now=now)
        self.assertIsNone(txt)                                 # no activity -> skipped
        e.onboard(1)
        t = now - 60
        for ev in ({"type": "order", "uid": 1, "user": "bob", "coin": "BTC", "kind": "entry", "side": "buy", "lev": 10,
                    "status": "filled", "avg": "50000", "filled": "0.004", "ts": t, "net": "mainnet"},
                   {"type": "order", "uid": 1, "user": "bob", "coin": "BTC", "kind": "tp", "side": "sell", "trigger": 50500,
                    "status": "placed", "ts": t + 1, "net": "mainnet"},
                   {"type": "order", "uid": 1, "user": "bob", "coin": "ETH", "kind": "entry", "side": "sell", "status": "failed",
                    "error": "Insufficient margin", "ts": t + 2, "net": "mainnet"}):
            e.act.write(ev)
        fake_post = lambda url, body: [{"closedPnl": "1.5", "coin": "BTC", "time": int(t * 1000) + 5000, "px": "50500",
                                        "sz": "0.004", "dir": "Close Long", "fee": "0.09"}]
        day, txt = R.build(e.app.s, e.act, e.store, day=e.act.day(t), post=fake_post)
        self.assertIn("@bob BTC LONG margin $20.00 10x fill 50,000", txt)
        self.assertIn("TP 50,500", txt)
        self.assertIn("PnL $+1.50", txt)
        self.assertIn("Failed orders: 1", txt)
        self.assertIn("Total users: 1", txt)


if __name__ == "__main__":
    unittest.main(verbosity=2)
