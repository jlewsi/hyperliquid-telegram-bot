#!/usr/bin/env python3
"""Single-user Hyperliquid Telegram trading engine (menus, guided flow, quick trades, ROE TP/SL).
The public multi-user bot (hyperbot_public.py) subclasses Bot per Telegram user. Long-polling only. No transfers/withdrawals:
the exchange client is wrapped so only order/cancel/leverage actions can ever be posted."""
import hashlib, json, logging, os, re, secrets, sys, threading, time
from concurrent.futures import ThreadPoolExecutor
import requests
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hbcore as C
from hbcore import TradeError

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stdout)
for n in ("urllib3", "requests", "hyperliquid", "websocket"):
    logging.getLogger(n).setLevel(logging.CRITICAL)   # urllib3 warnings could include the bot URL
log = logging.getLogger("hyperbot")

STATE = os.environ.get("STATE_DIRECTORY", "/var/lib/hyperbot").split(":")[0]
CRED = os.environ.get("CREDENTIALS_DIRECTORY", "")
CFG_PATH = os.path.join(STATE, "config.json")
URLS = {"testnet": "https://api.hyperliquid-testnet.xyz", "mainnet": "https://api.hyperliquid.xyz"}
ALLOWED_ACTIONS = {"order", "cancel", "cancelByCloid", "updateLeverage"}
CONFIRM_TTL = 60
FLOW_TTL = 300
DUP_WINDOW = 3.0
META_REFRESH = 5
DEFAULT_CFG = {"network": "testnet", "max_margin": 50.0, "lev_caps": {"BTC": 40, "default": 10},
               "slip_pct": 0.5, "allowed_user_id": None, "offset": 0,
               "default_lev": {"default": 10}, "default_tp_pct": None, "default_sl_pct": None,
               "quick_tp_pct": 10.0, "quick_lev_source": "default"}
MENU = {"keyboard": [["LONG", "SHORT"], ["POSITIONS", "ORDERS", "CLOSE"], ["BALANCE", "SETTINGS"]],
        "resize_keyboard": True, "is_persistent": True}
BOT_COMMANDS = [("ql", "Quick long, no confirm: /ql BTC 20"), ("qs", "Quick short, no confirm: /qs ETH 15"),
                ("qc", "Quick close: tap a position"), ("long", "Long with confirm: /long BTC 20 10x"),
                ("short", "Short with confirm: /short ETH 15 5x"), ("close", "Close with confirm: /close BTC"),
                ("cancel", "Cancel orders: /cancel BTC or /cancel all"), ("positions", "Open positions"),
                ("orders", "Open orders"), ("balance", "Balances"), ("settings", "Settings (buttons)"),
                ("setmax", "Max $ margin per trade"), ("setlev", "Leverage cap: /setlev BTC 40"),
                ("slip", "Default slippage %"), ("network", "Show or switch network"),
                ("menu", "Show the button menu"), ("help", "Full help")]

HELP = """HYPERLIQUID BOT — HELP
Only you can use this bot. Isolated margin only. It never withdraws or transfers funds.
"$" amounts are MARGIN (your money at risk); position size = margin x leverage.
Minimum position is $10 (margin x leverage). Max margin per trade: see Settings.

MENU BUTTONS (bottom of the chat)
• LONG / SHORT — guided trade: type the coin (shows mark price and max leverage) → pick $ margin (5/10/20/50 or type any amount) → pick leverage (only values allowed for that coin and your caps; Other = type it) → TP % ROE (10/25/50/100, Default, None) → SL % ROE (same; SL presets at or beyond liquidation for your leverage are hidden) → summary with size, entry, est. liquidation, TP/SL, fees, slippage → Confirm or Cancel. Back and Cancel work at every step; an unfinished flow times out after 5 min.
• POSITIONS — size, entry, mark, PnL, liquidation price and attached TP/SL for each open position.
• ORDERS — all open orders (including TP/SL triggers).
• CLOSE — your positions as buttons; tap one to see a close confirm (market, reduce-only), then Confirm.
• BALANCE — account mode (unified / portfolio / standard), spot USDC and Available to trade (unified/portfolio), or perps value, margin used and withdrawable (standard).
• SETTINGS — change everything with buttons: max margin, default leverage (global and per coin), leverage caps, default TP % ROE and SL % ROE, default slippage, quick TP % ROE, quick leverage source, network.

QUICK COMMANDS — NO CONFIRMATION, they trade immediately
• /QL <coin> <$> — quick LONG. Examples: /QL BTC 20   /ql eth 5$   /Ql SOL $2.5
• /QS <coin> <$> — quick SHORT. Examples: /QS ETH 15   /qs btc $3
  Uses the coin's default leverage (Settings; or your cap if quick leverage source = "max allowed"), always limited by your cap and the coin's max; default slippage; NO stop loss; one take-profit for the full size at the quick TP % ROE from your fill (default 10% ROE; price move % = ROE % ÷ leverage). Max margin, $10 minimum and free balance are checked first. The reply shows filled size, average price and whether the TP was placed. The same quick order sent twice within 3 s is ignored.
• /QC — open positions as buttons. One tap = close that position NOW at market (reduce-only, IOC at mark ± slippage) and cancel its TP/SL orders. [Close ALL] asks to confirm first.

TRADE COMMANDS (with confirm screen, 60 s, single use)
• /long <coin> <$margin> <lev>x [options]   e.g. /long BTC 20 10x
• /short <coin> <$margin> <lev>x [options]  e.g. /short ETH 15 5x
  Options: tp=10%,25% (two TPs) or tp=25% or tp=105000 (price) or tp=none
           sl=10% or sl=95000 (price) or sl=none
           partial=30 (% of size closed at the first TP, default 50)
           slip=1 (slippage %, max 5)
  Example: /long BTC 20 10x tp=10%,25% sl=10% partial=50 slip=0.5
  TP/SL "%":
  • A "%" on tp= or sl= is ROE: the % gain or loss on your MARGIN.
  • Price move % = ROE % ÷ leverage. Example: 10x, TP 10% ROE = price +1.00%; SL 10% ROE = price -1.00%.
  • A plain number without % is a price (e.g. tp=105000).
  • Summaries show both, e.g. "TP +10% ROE (price +1.00%)".
  • An SL at or beyond liquidation is rejected (checked against the real isolated liquidation distance for your leverage).
  • If a TP is below round-trip fees (about 0.0432% per side × 2 × leverage, in ROE), the summary warns you.
  Defaults when you give no tp/sl (and Settings default TP/SL are "built-in"): SL at a 2% price move (or half way to liquidation if closer), TP1 at 1.5x and TP2 at 3x the SL distance, half the size at TP1. They work the same as before; summaries show them as ROE too. If either half would be under $10 you get one TP for the full size (the bot says so).
• /close <coin> [slip=1] — market reduce-only close after confirm, then cancels that coin's TP/SL. e.g. /close BTC
• /cancel <coin> or /cancel all — cancel open orders after confirm. e.g. /cancel ETH

INFO
• /positions  /orders  /balance — same as the buttons.
• /settings — settings buttons.   /menu — bring back the button menu.   /help — this text.

SETTINGS BY COMMAND
• /setmax 50 — max $ margin per trade (up to $1000).
• /setlev BTC 40  or  /setlev default 10 — leverage CAP (the coin's own max still applies).
• /slip 0.5 — default slippage % (hard cap 5%, cannot be overridden).
• /network — show network and whether trading is enabled.
• /network testnet  or  /network mainnet — switch (asks to confirm; mainnet = real money).

HOW ORDERS ARE PLACED
Leverage is set to isolated first, then an IOC limit order at mark ± slippage (fills now or cancels; never rests). Protective orders are reduce-only market triggers: SL for the full size, TP(s) as chosen. Every order has a client order ID, so the same tap or message can never execute twice; a NEW identical quick message sent more than 3 s later is a new order.

ERRORS YOU MAY SEE
unknown coin · over your max margin · leverage over cap · under the $10 minimum · insufficient perps balance (standard accounts: move USDC spot → perps in the Hyperliquid app) · not enough available to trade (unified) · SL beyond liquidation · "trading disabled: …" (agent key missing / not approved on this network)."""


def cred(name):
    p = os.path.join(CRED, "hb_" + name) if CRED else ""
    if p and os.path.isfile(p):
        with open(p) as f:
            return f.read()
    return None


def load_cfg():
    cfg = json.loads(json.dumps(DEFAULT_CFG))
    try:
        with open(CFG_PATH) as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        pass
    return cfg


def save_cfg(cfg):
    tmp = CFG_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(cfg, f, indent=1)
    os.replace(tmp, CFG_PATH)


def kb(*rows):
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in r] for r in rows if r]}


class TG:
    def __init__(self, token):
        self._base = "https://api.telegram.org/bot" + token.strip() + "/"
        self.s = requests.Session()

    def call(self, method, params, timeout=40):
        try:
            r = self.s.post(self._base + method, json=params, timeout=timeout)
            return r.json()
        except Exception as e:  # never include the URL (it holds the token)
            log.warning("telegram %s failed: %s", method, type(e).__name__)
            return {"ok": False}

    def send(self, chat, text, markup=None):
        p = {"chat_id": chat, "text": text[:4096], "disable_web_page_preview": True}
        if markup:
            p["reply_markup"] = markup
        r = self.call("sendMessage", p)
        return r.get("result", {}).get("message_id") if r.get("ok") else None

    def unbutton(self, chat, msg_id):
        if msg_id:
            self.call("editMessageReplyMarkup", {"chat_id": chat, "message_id": msg_id,
                                                 "reply_markup": {"inline_keyboard": []}}, timeout=10)


class HL:
    """SDK wrapper for one network, with a cached meta/mark table refreshed in the background."""
    def __init__(self, network, main_addr, api_addr, agent_key):
        from hyperliquid.info import Info
        self.network = network
        self.url = URLS[network]
        self.main = main_addr
        self.info = Info(self.url, skip_ws=True)
        self._ms = requests.Session()
        self.assets, self.ts, self._taker, self._taker_ts = {}, 0.0, None, 0.0
        self._mode, self._mode_ts = None, 0.0
        self.refresh()
        self.ex = None
        self.trade_block = None
        if not agent_key:
            self.trade_block = "trading disabled: agent key missing"
            return
        from eth_account import Account
        try:
            k = agent_key.strip()
            wallet = Account.from_key(k if k.lower().startswith("0x") else "0x" + k)
            del k
        except Exception:
            self.trade_block = "trading disabled: agent key unreadable"
            return
        if api_addr and wallet.address.lower() != api_addr.lower():
            self.trade_block = "trading disabled: agent key does not match the API wallet address in hyper.key"
            return
        try:
            agents = [a.get("address", "").lower() for a in self.info.extra_agents(main_addr) or []]
        except Exception:
            agents = None
        if agents is not None and wallet.address.lower() not in agents:
            self.trade_block = f"trading disabled: API wallet is not an approved agent on {network}"
            return
        from hyperliquid.exchange import Exchange
        ex = Exchange(wallet, self.url, account_address=main_addr, meta=self.info.meta())
        orig = ex._post_action

        def guarded(action, signature, nonce):
            if action.get("type") not in ALLOWED_ACTIONS:
                log.error("blocked non-trading action type=%s", action.get("type"))
                raise RuntimeError("action type not allowed")
            return orig(action, signature, nonce)
        ex._post_action = guarded
        self.ex = ex

    def refresh(self):
        r = self._ms.post(self.url + "/info", json={"type": "metaAndAssetCtxs"}, timeout=10)
        meta, ctxs = r.json()
        a = {}
        for u, c in zip(meta["universe"], ctxs):
            if c.get("markPx") is None:
                continue
            a[u["name"].upper()] = {"name": u["name"], "szDecimals": u["szDecimals"], "maxLeverage": u["maxLeverage"],
                                    "mark": float(c["markPx"]), "delisted": bool(u.get("isDelisted"))}
        self.assets, self.ts = a, time.time()

    def asset(self, sym):
        if time.time() - self.ts > 3 * META_REFRESH:
            self.refresh()
        a = self.assets.get(sym.strip().upper())
        if not a or a["delisted"]:
            raise TradeError(f"unknown coin '{sym}'. Use the ticker, e.g. BTC, ETH, SOL")
        return a, a["mark"]

    def info_post(self, body):
        r = self._ms.post(self.url + "/info", json=body, timeout=10)
        return r.json()

    def mode(self):
        """Account abstraction mode ('unified' | 'portfolio' | 'standard'), cached 30 s."""
        if self._mode is None or time.time() - self._mode_ts > 30:
            try:
                self._mode = C.mode_name(self.info_post({"type": "userAbstraction", "user": self.main}))
                self._mode_ts = time.time()
            except Exception as e:
                log.warning("userAbstraction failed: %s", type(e).__name__)
                if self._mode is None:
                    return "standard"
        return self._mode

    def spot_usdc(self):
        sp = self.info_post({"type": "spotClearinghouseState", "user": self.main})
        for b in sp.get("balances", []) if isinstance(sp, dict) else []:
            if b.get("coin") == "USDC":
                return float(b.get("total", 0)), float(b.get("hold", 0))
        return 0.0, 0.0

    def available(self, coin=None, side=1):
        """Free margin for a new position. Unified/portfolio: Hyperliquid's activeAssetData.availableToTrade
        for the coin (matches the app's 'Available to Trade'); fallback spot USDC - hold.
        Standard: perps withdrawable. Returns (available_usd, mode, spot_usdc_total)."""
        mode = self.mode()
        if mode in ("unified", "portfolio"):
            total, hold = self.spot_usdc()
            avail = None
            if coin:
                try:
                    a = self.info_post({"type": "activeAssetData", "user": self.main, "coin": coin})["availableToTrade"]
                    avail = float(a[0] if side == 1 else a[1])
                except Exception as e:
                    log.warning("activeAssetData failed: %s", type(e).__name__)
            if avail is None:
                avail = max(0.0, total - hold)
            return avail, mode, total
        st = self.info.user_state(self.main)
        return float(st["withdrawable"]), mode, None

    @property
    def taker(self):
        if self._taker is None or time.time() - self._taker_ts > 600:
            try:
                self._taker = float(self.info.user_fees(self.main)["userCrossRate"])
            except Exception:
                self._taker = self._taker or C.DEFAULT_TAKER
            self._taker_ts = time.time()
        return self._taker


def fmt(x, d=6):
    if x is None:
        return "-"
    return f"{x:,.{d}g}" if abs(x) < 1e6 else f"{x:,.0f}"


def roe_txt(px, p):
    """'TP +10.00% ROE (price +1.00%)' style: ROE on margin, then the coin price move. Signed in the profit direction."""
    roe = C.roe_at(px, p["mark"], p["side"], p["lev"])
    pm = p["side"] * (px / p["mark"] - 1) * 100
    return f"{roe:+.2f}% ROE (price {pm:+.2f}%)"


def rej(e):
    return str(e) if str(e).startswith("trading disabled") else f"❌ {e}"


def statuses(res):
    try:
        if res.get("status") != "ok":
            return [{"error": str(res.get("response"))[:200]}]
        return res["response"]["data"]["statuses"]
    except Exception:
        return [{"error": str(res)[:200]}]


def ok_status(s):
    return isinstance(s, dict) and ("resting" in s or "filled" in s) or s in ("waitingForTrigger", "success")


def cloid_for(*parts):
    return "0x" + hashlib.sha256(":".join(map(str, parts)).encode()).hexdigest()[:32]


class Bot:
    def __init__(self, tg=None, hl=None, cfg=None, main_addr=None):
        self.cfg = cfg if cfg is not None else load_cfg()
        for k, v in DEFAULT_CFG.items():
            self.cfg.setdefault(k, json.loads(json.dumps(v)))
        self.pending, self.flow, self.recent = {}, None, {}
        if tg is not None:              # test mode
            self.tg, self.hl, self.main_addr, self.persist = tg, hl, main_addr or "0x0", False
            return
        self.persist = True
        tok = cred("telegram-token.txt")
        if not tok:
            log.error("telegram token credential missing"); sys.exit(1)
        self.tg = TG(tok)
        lines = [l.strip() for l in (cred("hyper.key") or "").splitlines() if l.strip()]
        addrs = [m.group(0) if m else None for m in (re.search(r"0x[0-9a-fA-F]{40}", l) for l in lines)]
        self.api_addr = self.cfg.get("agent_address") or (addrs[0] if len(addrs) > 0 else None)
        self.main_addr = addrs[1] if len(addrs) > 1 else None
        self.agent_key = cred("agent.key")
        if not self.main_addr:
            log.error("hyper.key missing main wallet address"); sys.exit(1)
        if os.environ.get("HYPERBOT_FORCE_TESTNET") == "1":
            self.cfg["network"] = "testnet"
        self.connect()

    def save(self):
        if self.persist:
            save_cfg(self.cfg)

    def connect(self):
        self.hl = HL(self.cfg["network"], self.main_addr, self.api_addr, self.agent_key)
        log.info("connected network=%s trading=%s", self.cfg["network"],
                 "enabled" if self.hl.ex else "disabled (" + self.hl.trade_block + ")")

    def refresher(self):
        while True:
            time.sleep(META_REFRESH)
            try:
                self.hl.refresh()
            except Exception as e:
                log.warning("meta refresh failed: %s", type(e).__name__)

    # ---------- helpers ----------
    def need_trading(self):
        if not self.hl.ex:
            raise TradeError(self.hl.trade_block)

    def dup(self, key):
        now = time.time()
        self.recent = {k: t for k, t in self.recent.items() if now - t < DUP_WINDOW}
        if key in self.recent:
            return True
        self.recent[key] = now
        return False

    def user_state(self):
        return self.hl.info.user_state(self.main_addr)

    def positions(self, st=None):
        st = st or self.user_state()
        return [ap["position"] for ap in st["assetPositions"] if float(ap["position"]["szi"]) != 0]

    def side_word(self, side):
        return "LONG" if side == 1 else "SHORT"

    # ---------- confirmations ----------
    def ask(self, chat, text, action, back=False):
        action.setdefault("net", self.cfg["network"])
        nid = secrets.token_hex(8)
        self.pending = {k: v for k, v in self.pending.items() if v["exp"] > time.time()}
        self.pending[nid] = {"exp": time.time() + CONFIRM_TTL, "action": action, "cloid": "0x" + secrets.token_hex(16)}
        row2 = [("⬅ Back", "f:back")] if back else []
        return self.tg.send(chat, text + f"\n\nExpires in {CONFIRM_TTL}s.",
                            kb([("✅ Confirm", "y:" + nid), ("✖ Cancel", "n:" + nid)], row2))

    def run_confirm(self, chat, kind, nid):
        p = self.pending.pop(nid, None)       # single use
        if kind == "n" and self.flow and self.flow.get("kind") == "open":
            self.flow = None
        if not p:
            return self.tg.send(chat, "That confirmation is no longer valid (already used, cancelled or bot restarted).")
        if p["exp"] < time.time():
            return self.tg.send(chat, "Confirmation expired. Start again.")
        if kind != "y":
            return self.tg.send(chat, "Cancelled. Nothing sent.")
        a = p["action"]
        if a.get("net") != self.cfg["network"]:
            return self.tg.send(chat, "Network changed since this was prepared. Nothing sent.")
        if a["type"] == "open":
            self.flow = None
            self.exec_open(chat, a["plan"], p["cloid"])
        elif a["type"] == "close":
            self.tg.send(chat, self.close_now(a["sym"], a.get("slip"), p["cloid"]))
        elif a["type"] == "closeall":
            for pos in self.positions():
                self.tg.send(chat, self.close_now(pos["coin"], None, cloid_for(p["cloid"], pos["coin"])))
        elif a["type"] == "cancel":
            self.need_trading()
            self.tg.send(chat, f"Cancelled {self.cancel_orders(a['sym'])} order(s).")
        elif a["type"] == "network":
            self.cfg["network"] = a["to"]; self.save(); self.connect()
            self.tg.send(chat, f"Network is now {a['to'].upper()}." + (f"\n{self.hl.trade_block}" if self.hl.trade_block else ""))

    # ---------- open (confirmed) ----------
    def confirm_text(self, p):
        sym = p["sym"]
        tp_lines = []
        for i, (px, sz) in enumerate(p["tp_legs"]):
            label = "Final TP" if i == len(p["tp_legs"]) - 1 else "Partial TP"
            tp_lines.append(f"{label}: {fmt(px)}  ({sz:g} {sym}, {roe_txt(px, p)})")
        if not tp_lines:
            tp_lines = ["Take profit: none"]
        sl_line = (f"Stop loss: {fmt(p['sl'])}  (full size, {roe_txt(p['sl'], p)})"
                   if p["sl"] is not None else "Stop loss: NONE ⚠️")
        note = f"\nNote: {p['tp_note']}" if p["tp_note"] and p["tp_note"] != "no TP" else ""
        tp_fee = sum(px * sz for px, sz in p["tp_legs"]) * p["taker"]
        return (f"{self.side_word(p['side'])} {sym} on {self.cfg['network'].upper()} (isolated {p['lev']}x)\n"
                f"Margin: ${p['margin']:.2f}\n"
                f"Size: {p['sz']:g} {sym}  (notional ${p['notional']:,.2f})\n"
                f"Mark/entry est: {fmt(p['mark'])}\n"
                f"Limit (IOC, {p['slip']:g}% slip): {fmt(p['limit_px'])}\n" + (f"Available to trade ({p['mode']}): ${p['available']:.2f}\n" if "available" in p else "") +
                f"Est. liquidation: {fmt(p['liq'])}  (-{C.liq_roe(p['mark'], p['side'], p['lev'], p['max_lev']):.1f}% ROE)\n"
                + "\n".join(tp_lines) + "\n" + sl_line + "\n"
                f"Est. fees: open ${p['fee_open']:.3f} + TP ${tp_fee:.3f} (or SL ${p['fee_exit']:.3f}) at {p['taker'] * 100:.4f}% taker"
                + note + "".join("\n" + w for w in p.get("warnings", [])))

    def prepare_open(self, sym_in, side, margin, lev, opts):
        self.need_trading()
        a, mark = self.hl.asset(sym_in)
        p = C.plan_open(a["name"], side, margin, lev, opts, a, mark, self.cfg, self.hl.taker)
        avail, mode, _ = self.hl.available(a["name"], side)
        C.check_balance(avail, p["margin"], p["fee_open"], mode)
        p["available"], p["mode"] = avail, mode
        return p

    def cmd_open(self, chat, side, args):
        self.need_trading()
        sym, margin, lev, opts = C.parse_trade_args(args)
        p = self.prepare_open(sym, side, margin, lev, opts)
        self.ask(chat, self.confirm_text(p), {"type": "open", "plan": p})

    def exec_open(self, chat, p, cloid_hex):
        from hyperliquid.utils.types import Cloid
        self.need_trading()
        sym, side, ex = p["sym"], p["side"], self.hl.ex
        r = ex.update_leverage(p["lev"], sym, is_cross=False)
        if r.get("status") != "ok":
            raise TradeError(f"could not set isolated {p['lev']}x: {str(r.get('response'))[:200]}")
        base = int(cloid_hex, 16)
        st = statuses(ex.order(sym, side == 1, p["sz"], p["limit_px"], {"limit": {"tif": "Ioc"}},
                               reduce_only=False, cloid=Cloid(cloid_hex)))[0]
        log.info("TRADE open net=%s coin=%s side=%s sz=%s limit=%s lev=%s cloid=%s result=%s",
                 self.cfg["network"], sym, self.side_word(side), p["sz"], p["limit_px"], p["lev"], cloid_hex, json.dumps(st)[:300])
        if "filled" not in st:
            return self.tg.send(chat, f"Order NOT filled: {st.get('error', st)}\nNo TP/SL placed.")
        fsz, avg = float(st["filled"]["totalSz"]), float(st["filled"]["avgPx"])
        tps = [l[0] for l in p["tp_legs"]]
        if abs(fsz - p["sz"]) < 1e-12 or not tps:
            legs, note = p["tp_legs"], p["tp_note"]
        else:
            legs, note = C.split_tps(fsz, p["sz_dec"], tps, C.DEFAULT_PARTIAL)
        ex_buy = side == -1
        reqs, names = [], []
        if p["sl"] is not None:
            reqs.append({"coin": sym, "is_buy": ex_buy, "sz": fsz, "limit_px": C.trigger_limit(p["sl"], ex_buy, p["sz_dec"]),
                         "order_type": {"trigger": {"triggerPx": p["sl"], "isMarket": True, "tpsl": "sl"}},
                         "reduce_only": True, "cloid": Cloid.from_int((base + 1) % (1 << 128))})
            names.append("SL")
        for i, (px, sz) in enumerate(legs):
            reqs.append({"coin": sym, "is_buy": ex_buy, "sz": sz, "limit_px": C.trigger_limit(px, ex_buy, p["sz_dec"]),
                         "order_type": {"trigger": {"triggerPx": px, "isMarket": True, "tpsl": "tp"}},
                         "reduce_only": True, "cloid": Cloid.from_int((base + 2 + i) % (1 << 128))})
            names.append("TP" + str(i + 1))
        lines = []
        if reqs:
            sts = statuses(ex.bulk_orders(reqs))
            log.info("TRADE tpsl net=%s coin=%s results=%s", self.cfg["network"], sym, json.dumps(sts)[:400])
            lines = [f"{n}: {'OK' if ok_status(s) else 'FAILED ' + str(s)[:120]}" for n, s in zip(names, sts)]
        else:
            lines = ["No TP/SL (as chosen)"]
        self.tg.send(chat, f"✅ Filled {fsz:g} {sym} @ {fmt(avg)}\n" + "\n".join(lines)
                     + (f"\nNote: {note}" if note and note != "no TP" else "")
                     + ("\n⚠️ Check ORDERS: a protective order failed." if any("FAILED" in l for l in lines) else ""))

    # ---------- quick trades ----------
    def quick_open(self, chat, text, msg_id):
        from hyperliquid.utils.types import Cloid
        side, sym_in, margin = C.parse_quick(text)
        self.need_trading()
        a, mark = self.hl.asset(sym_in)
        sym = a["name"]
        if self.dup(("q", side, sym, margin)):
            return self.tg.send(chat, f"Ignored duplicate quick {self.side_word(side)} {sym} ${margin:g} (within {DUP_WINDOW:g}s).")
        q = C.plan_quick(sym, side, margin, a, mark, self.cfg, self.hl.taker)
        ex = self.hl.ex
        with ThreadPoolExecutor(2) as pool:      # balance check and leverage in parallel
            fs = pool.submit(self.hl.available, sym, side)
            fl = pool.submit(ex.update_leverage, q["lev"], sym, False)
            (avail, mode, _), lr = fs.result(), fl.result()
        C.check_balance(avail, q["margin"], q["fee_open"], mode)
        if lr.get("status") != "ok":
            raise TradeError(f"could not set isolated {q['lev']}x: {str(lr.get('response'))[:200]}")
        cl = cloid_for(chat, msg_id, "q")
        o = statuses(ex.order(sym, side == 1, q["sz"], q["limit_px"], {"limit": {"tif": "Ioc"}},
                              reduce_only=False, cloid=Cloid(cl)))[0]
        log.info("TRADE quick net=%s coin=%s side=%s sz=%s limit=%s lev=%s cloid=%s result=%s", self.cfg["network"],
                 sym, self.side_word(side), q["sz"], q["limit_px"], q["lev"], cl, json.dumps(o)[:300])
        if "filled" not in o:
            return self.tg.send(chat, f"❌ Quick {self.side_word(side)} {sym} NOT filled: {o.get('error', o)}")
        fsz, avg = float(o["filled"]["totalSz"]), float(o["filled"]["avgPx"])
        pct = float(self.cfg["quick_tp_pct"])
        tp = C.quick_tp_px(avg, side, pct, q["sz_dec"], q["lev"])
        if fsz * tp < C.MIN_ORDER_USD:
            tpmsg = "TP NOT placed (under $10)"
        else:
            t = statuses(ex.order(sym, side == -1, fsz, C.trigger_limit(tp, side == -1, q["sz_dec"]),
                                  {"trigger": {"triggerPx": tp, "isMarket": True, "tpsl": "tp"}},
                                  reduce_only=True, cloid=Cloid(cloid_for(chat, msg_id, "qtp"))))[0]
            log.info("TRADE quicktp net=%s coin=%s tp=%s result=%s", self.cfg["network"], sym, tp, json.dumps(t)[:200])
            tpmsg = f"TP {fmt(tp)} (+{pct:g}% ROE, price {side * (tp / avg - 1) * 100:+.2f}%): " + ("placed" if ok_status(t) else f"FAILED {str(t)[:120]}")
        fee_rt = C.round_trip_fee_roe(q["lev"])
        feewarn = (f"\n⚠️ TP +{pct:g}% ROE is below round-trip fees (about {fee_rt:.2f}% ROE at {q['lev']}x); "
                   "a TP hit there would still lose money after fees.") if pct < fee_rt else ""
        self.tg.send(chat, f"✅ {self.side_word(side)} {sym} {q['lev']}x filled {fsz:g} @ {fmt(avg)} (${fsz * avg:,.2f})\n"
                           f"{tpmsg}\nNo stop loss. Est. liq {fmt(C.liq_price(avg, fsz, side, fsz * avg / q['lev'], q['max_lev']))}" + feewarn)

    def close_now(self, sym, slip, cloid_hex):
        """Market reduce-only close (IOC at mark -/+ slippage) and cancel the coin's orders. Returns message."""
        from hyperliquid.utils.types import Cloid
        self.need_trading()
        slip = float(slip if slip is not None else self.cfg["slip_pct"])
        if not (0 < slip <= C.HARD_SLIP_PCT):
            raise TradeError(f"slippage must be > 0 and <= {C.HARD_SLIP_PCT:g}%")
        pos = next((p for p in self.positions() if p["coin"] == sym), None)
        if not pos:
            return f"No open {sym} position."
        a, mark = self.hl.asset(sym)
        szi = float(pos["szi"]); side = 1 if szi > 0 else -1
        lim = C.round_px(mark * (1 - side * slip / 100), int(a["szDecimals"]))
        st = statuses(self.hl.ex.order(sym, side == -1, abs(szi), lim, {"limit": {"tif": "Ioc"}},
                                       reduce_only=True, cloid=Cloid(cloid_hex)))[0]
        log.info("TRADE close net=%s coin=%s sz=%s limit=%s cloid=%s result=%s", self.cfg["network"], sym, abs(szi), lim,
                 cloid_hex, json.dumps(st)[:300])
        if "filled" not in st:
            return f"❌ Close {sym} NOT filled: {st.get('error', st)}"
        f = st["filled"]
        msg = f"✅ Closed {f['totalSz']} {sym} @ {f['avgPx']}"
        rest = abs(szi) - float(f["totalSz"])
        if rest > 1e-12:
            msg += f"\n⚠️ {rest:g} {sym} still open (partial fill); TP/SL kept."
        else:
            msg += f"\nCancelled {self.cancel_orders(sym)} {sym} TP/SL order(s)."
        return msg

    def cancel_orders(self, sym):
        oo = [o for o in self.hl.info.frontend_open_orders(self.main_addr) if sym in (None, o["coin"])]
        if not oo:
            return 0
        sts = statuses(self.hl.ex.bulk_cancel([{"coin": o["coin"], "oid": o["oid"]} for o in oo]))
        log.info("TRADE cancel net=%s coin=%s count=%d results=%s", self.cfg["network"], sym or "ALL", len(oo), json.dumps(sts)[:300])
        return sum(1 for s in sts if s == "success")

    def pos_buttons(self, prefix):
        rows = []
        for p in self.positions():
            szi = float(p["szi"])
            rows.append([(f"{p['coin']} {'LONG' if szi > 0 else 'SHORT'} {abs(szi):g}  PnL ${float(p['unrealizedPnl']):.2f}",
                          f"{prefix}:{p['coin']}")])
        return rows

    def cmd_qc(self, chat):
        self.need_trading()
        rows = self.pos_buttons("qc")
        if not rows:
            return self.tg.send(chat, "No open positions.")
        rows.append([("🛑 Close ALL", "qca"), ("✖ Dismiss", "x")])
        self.tg.send(chat, "Tap a position to close it NOW at market (no confirm):", kb(*rows))

    def cmd_close_menu(self, chat):
        self.need_trading()
        rows = self.pos_buttons("cl")
        if not rows:
            return self.tg.send(chat, "No open positions.")
        rows.append([("✖ Cancel", "x")])
        self.tg.send(chat, "Which position do you want to close? (you'll get a confirm)", kb(*rows))

    def cmd_close(self, chat, args):
        if not args:
            raise TradeError("usage: /close BTC [slip=1]")
        self.need_trading()
        a, mark = self.hl.asset(args[0])
        sym = a["name"]
        slip = self.cfg["slip_pct"]
        for x in args[1:]:
            if x.lower().startswith("slip="):
                slip = float(x[5:])
        if not (0 < slip <= C.HARD_SLIP_PCT):
            raise TradeError(f"slippage must be > 0 and <= {C.HARD_SLIP_PCT:g}%")
        pos = next((p for p in self.positions() if p["coin"] == sym), None)
        if not pos:
            raise TradeError(f"no open {sym} position")
        szi = float(pos["szi"]); side = 1 if szi > 0 else -1
        lim = C.round_px(mark * (1 - side * slip / 100), int(a["szDecimals"]))
        self.ask(chat, f"CLOSE {sym} on {self.cfg['network'].upper()}\nSize: {abs(szi):g} ({'long' if side == 1 else 'short'})\n"
                       f"Mark: {fmt(mark)}  Limit (IOC reduce-only, {slip:g}% slip): {fmt(lim)}\n"
                       f"Unrealized PnL: ${float(pos['unrealizedPnl']):.2f}\nIts TP/SL orders will be cancelled after.",
                 {"type": "close", "sym": sym, "slip": slip})

    def cmd_cancel(self, chat, args):
        self.need_trading()
        sym = None if (not args or args[0].lower() == "all") else self.hl.asset(args[0])[0]["name"]
        oo = [o for o in self.hl.info.frontend_open_orders(self.main_addr) if sym in (None, o["coin"])]
        if not oo:
            return self.tg.send(chat, "No open orders" + (f" for {sym}." if sym else "."))
        self.ask(chat, f"Cancel {len(oo)} open order(s) for {sym or 'ALL coins'} on {self.cfg['network'].upper()}?",
                 {"type": "cancel", "sym": sym})

    # ---------- read-only ----------
    def cmd_positions(self, chat):
        st = self.user_state()
        oo = self.hl.info.frontend_open_orders(self.main_addr)
        out = []
        for p in self.positions(st):
            c = p["coin"]
            mark = self.hl.assets.get(c.upper(), {}).get("mark")
            trig = [f"{'TP' if 'Take' in o.get('orderType', '') else 'SL'} {o['triggerPx']} ({o['sz']})"
                    for o in oo if o["coin"] == c and o.get("isTrigger")]
            out.append(f"{c} {'LONG' if float(p['szi']) > 0 else 'SHORT'} {abs(float(p['szi'])):g} "
                       f"({p['leverage']['type']} {p['leverage']['value']}x)\n"
                       f"  entry {p['entryPx']}  mark {fmt(mark)}  liq {p.get('liquidationPx') or '-'}\n"
                       f"  PnL ${float(p['unrealizedPnl']):.2f} ({float(p['returnOnEquity']) * 100:.1f}% ROE)  margin ${float(p['marginUsed']):.2f}\n"
                       f"  {', '.join(trig) or 'no TP/SL attached'}")
        self.tg.send(chat, f"Positions ({self.cfg['network']}):\n" + ("\n".join(out) or "none"))

    def cmd_orders(self, chat):
        oo = self.hl.info.frontend_open_orders(self.main_addr)
        lines = [f"{o['coin']} {'BUY' if o['side'] == 'B' else 'SELL'} {o['sz']} {o.get('orderType', '')}"
                 f" {('trigger ' + str(o['triggerPx'])) if o.get('isTrigger') else ('@ ' + str(o['limitPx']))}"
                 f"{' reduce-only' if o.get('reduceOnly') else ''}" for o in oo]
        self.tg.send(chat, f"Open orders ({self.cfg['network']}):\n" + ("\n".join(lines) or "none"))

    def cmd_balance(self, chat):
        st = self.user_state()
        ms = st["marginSummary"]
        sp = self.hl.info.spot_user_state(self.main_addr).get("balances", [])
        spot = "\n".join(f"  {b['coin']}: {float(b['total']):g}" for b in sp if float(b["total"]) != 0) or "  none"
        mode = self.hl.mode()
        if mode in ("unified", "portfolio"):
            avail, _, total = self.hl.available("BTC", 1)
            head = (f"Account mode: {mode.upper()} (spot USDC is the collateral)\nSpot USDC: ${total:,.2f}\n"
                    f"Available to trade: ${avail:,.2f}")
        else:
            head = (f"Account mode: standard\nPerps account value: ${float(ms['accountValue']):,.2f}\n"
                    f"Margin used: ${float(ms['totalMarginUsed']):,.2f}\nFree to trade (withdrawable): ${float(st['withdrawable']):,.2f}")
        self.tg.send(chat, f"Balance ({self.cfg['network']}):\n{head}\nSpot:\n{spot}")

    # ---------- settings (buttons) ----------
    def settings_text(self):
        c = self.cfg
        caps = ", ".join(f"{k} {v}x" for k, v in c["lev_caps"].items())
        dl = ", ".join(f"{k} {v}x" for k, v in c["default_lev"].items())
        dtp = f"{c['default_tp_pct']:g}% ROE (single TP)" if c["default_tp_pct"] else "built-in (TP1 1.5x / TP2 3x SL distance)"
        dsl = f"{c['default_sl_pct']:g}% ROE" if c["default_sl_pct"] else "built-in (2% price move or half way to liq)"
        return (f"⚙️ SETTINGS\nNetwork: {c['network'].upper()} — trading {'enabled' if self.hl.ex else 'DISABLED'}\n"
                f"Max margin/trade: ${c['max_margin']:g}\nDefault leverage: {dl}\nLeverage caps: {caps} (coin max always applies)\n"
                f"Default TP: {dtp}\nDefault SL: {dsl}\nDefault slippage: {c['slip_pct']:g}% (hard cap {C.HARD_SLIP_PCT:g}%)\n"
                f"Quick TP: {c['quick_tp_pct']:g}% ROE, no SL\nQuick leverage: {'max allowed (cap)' if c['quick_lev_source'] == 'cap' else 'coin default leverage'}")

    def settings_menu(self, chat):
        self.flow = None
        self.tg.send(chat, self.settings_text(), kb(
            [("Max margin", "s:maxm"), ("Slippage", "s:slip")],
            [("Default leverage", "s:dlev"), ("Leverage caps", "s:cap")],
            [("Default TP %", "s:dtp"), ("Default SL %", "s:dsl")],
            [("Quick TP %", "s:qtp"), ("Quick leverage", "s:qls")],
            [("Network", "s:net"), ("✖ Done", "x")]))

    SET_OPTS = {"maxm": ("Max $ margin per trade", ["10", "25", "50", "100", "250"]),
                "slip": ("Default slippage %", ["0.2", "0.5", "1", "2"]),
                "dtp": ("Default TP % ROE (single TP)", ["10", "25", "50", "100", "builtin"]),
                "dsl": ("Default SL % ROE", ["10", "25", "50", "100", "builtin"]),
                "qtp": ("Quick TP % ROE", ["10", "25", "50", "100"])}

    def on_setting(self, chat, data):
        parts = data.split(":")[1:]
        key = parts[0]
        back = [("⬅ Back", "s:menu"), ("✖ Cancel", "x")]
        if key == "menu":
            return self.settings_menu(chat)
        if key in self.SET_OPTS and len(parts) == 1:
            title, vals = self.SET_OPTS[key]
            row = [(v if v != "builtin" else "Built-in", f"s:{key}:{v}") for v in vals]
            self.flow = {"kind": "settype", "key": key, "exp": time.time() + FLOW_TTL}
            return self.tg.send(chat, f"{title}: tap a value or type one.", kb(row, back))
        if key in self.SET_OPTS:
            return self.apply_setting(chat, key, parts[1])
        if key == "qls":
            if len(parts) == 1:
                return self.tg.send(chat, "Quick trades use which leverage?", kb(
                    [("Coin default leverage", "s:qls:default")], [("Max allowed (your cap)", "s:qls:cap")], back))
            self.cfg["quick_lev_source"] = "cap" if parts[1] == "cap" else "default"; self.save()
            return self.settings_menu(chat)
        if key in ("dlev", "cap"):
            what = "Default leverage" if key == "dlev" else "Leverage cap"
            if len(parts) == 1:          # choose scope
                self.flow = {"kind": "setcoin", "key": key, "exp": time.time() + FLOW_TTL}
                return self.tg.send(chat, f"{what}: for which coin? Tap one or type a ticker.", kb(
                    [("All coins (global)", f"s:{key}:default")], [(c, f"s:{key}:{c}") for c in ("BTC", "ETH", "SOL")], back))
            scope = parts[1]
            if len(parts) == 2:          # choose value
                amax = 50 if scope == "default" else int(self.hl.asset(scope)[0]["maxLeverage"])
                caps = self.cfg["lev_caps"]
                if scope == "default":
                    lim = 50 if key == "cap" else int(caps.get("default", 10))
                else:
                    lim = amax if key == "cap" else C.lev_cap(scope, caps, amax)
                vals = [b for b in C.LEV_BUTTONS if b <= lim]
                self.flow = {"kind": "settype", "key": f"{key}:{scope}", "exp": time.time() + FLOW_TTL}
                extra = [(f"Reset {scope} to global", f"s:{key}:{scope}:reset")] if scope != "default" and scope in self.cfg[
                    "default_lev" if key == "dlev" else "lev_caps"] else []
                return self.tg.send(chat, f"{what} for {'all coins' if scope == 'default' else scope}"
                                          f"{'' if scope == 'default' else f' (coin max {amax}x)'}: tap or type a number.",
                                    kb([(f"{v}x", f"s:{key}:{scope}:{v}") for v in vals], extra, back))
            return self.apply_setting(chat, f"{key}:{scope}", parts[2])
        if key == "net":
            if len(parts) == 1:
                other = "mainnet" if self.cfg["network"] == "testnet" else "testnet"
                return self.tg.send(chat, f"Network is {self.cfg['network'].upper()}.", kb(
                    [(f"Switch to {other.upper()}", f"s:net:{other}")], back))
            return self.handle(chat, "/network " + parts[1], 0)

    def apply_setting(self, chat, key, val):
        c = self.cfg
        v = val.strip().lower().rstrip("x%").replace("$", "")
        try:
            if key == "maxm":
                f = float(v)
                if not 0 < f <= C.HARD_MAX_MARGIN:
                    raise TradeError(f"max margin must be > 0 and <= ${C.HARD_MAX_MARGIN:g}")
                c["max_margin"] = f
            elif key == "slip":
                f = float(v)
                if not 0 < f <= C.HARD_SLIP_PCT:
                    raise TradeError(f"slippage must be > 0 and <= {C.HARD_SLIP_PCT:g}%")
                c["slip_pct"] = f
            elif key in ("dtp", "dsl"):
                f = None if v == "builtin" else float(v)
                if f is not None and not 0.1 <= f <= 1000:
                    raise TradeError("must be between 0.1 and 1000 (% ROE)")
                c["default_tp_pct" if key == "dtp" else "default_sl_pct"] = f
            elif key == "qtp":
                f = float(v)
                if not 0.1 <= f <= 1000:
                    raise TradeError("quick TP must be between 0.1 and 1000 (% ROE)")
                c["quick_tp_pct"] = f
            elif key.startswith(("dlev:", "cap:")):
                k, scope = key.split(":")
                table = c["default_lev"] if k == "dlev" else c["lev_caps"]
                if v == "reset":
                    table.pop(scope, None)
                else:
                    n = int(float(v))
                    if not 1 <= n <= 50:
                        raise TradeError("leverage must be 1-50")
                    table[scope] = n
            else:
                raise TradeError("unknown setting")
        except ValueError:
            raise TradeError(f"'{val}' is not a number")
        self.save()
        self.flow = None
        self.tg.send(chat, "✅ Saved.")
        self.settings_menu(chat)

    # ---------- guided LONG/SHORT flow ----------
    def start_flow(self, chat, side):
        self.need_trading()
        self.flow = {"kind": "open", "side": side, "step": "coin", "d": {}, "hist": [], "exp": time.time() + FLOW_TTL}
        self.render(chat)

    def render(self, chat, err=None):
        f = self.flow
        d, side, step = f["d"], f["side"], f["step"]
        nav = [("⬅ Back", "f:back"), ("✖ Cancel", "f:cancel")] if f["hist"] else [("✖ Cancel", "f:cancel")]
        head = (f"❌ {err}\n\n" if err else "") + f"{self.side_word(side)}"
        if step != "coin":
            head += f" {d['sym']}"
        prev = f.get("msg")
        if step == "coin":
            m = self.tg.send(chat, head + " — type the coin (e.g. BTC, ETH, SOL, DOGE) or tap one:",
                             kb([(c, "f:" + c) for c in ("BTC", "ETH", "SOL")], nav))
        elif step == "margin":
            a, mark = self.hl.asset(d["sym"])
            vals = [v for v in (5, 10, 20, 50) if v <= self.cfg["max_margin"]]
            m = self.tg.send(chat, head + f"\nMark {fmt(mark)} · coin max {a['maxLeverage']}x · your cap "
                                          f"{C.lev_cap(d['sym'], self.cfg['lev_caps'], a['maxLeverage'])}x\n"
                                          f"$ margin? Tap or type an amount (max ${self.cfg['max_margin']:g}).",
                             kb([(f"${v}", f"f:{v}") for v in vals], nav))
        elif step in ("lev", "lev_other"):
            a, _ = self.hl.asset(d["sym"])
            cap = C.lev_cap(d["sym"], self.cfg["lev_caps"], a["maxLeverage"])
            dflt = C.default_lev(d["sym"], self.cfg, a["maxLeverage"])
            if step == "lev":
                btns = [(f"{v}x" + (" ★" if v == dflt else ""), f"f:{v}") for v in C.lev_buttons(d["sym"], self.cfg["lev_caps"], a["maxLeverage"])]
                m = self.tg.send(chat, head + f" ${d['margin']:g}\nLeverage? (max {cap}x, ★ = your default {dflt}x)",
                                 kb(btns, [("Other", "f:other")], nav))
            else:
                m = self.tg.send(chat, head + f" ${d['margin']:g}\nType leverage, 1 to {cap}:", kb(nav))
        elif step in ("tp", "sl"):
            dv = self.cfg["default_tp_pct" if step == "tp" else "default_sl_pct"]
            dlabel = f"Default ({dv:g}% ROE)" if dv else "Default"
            name = "Take profit" if step == "tp" else "Stop loss"
            a, mark = self.hl.asset(d["sym"])
            lev = d["lev"]
            amax = int(a["maxLeverage"])
            lroe = C.liq_roe(mark, side, lev, amax)
            presets = list(C.ROE_PRESETS)
            note = f"\nEst. liquidation at {lev}x: -{lroe:.1f}% ROE." if step == "sl" else ""
            if step == "sl":
                hidden = [v for v in presets if not C.sl_preset_ok(v, mark, side, lev, amax)]
                presets = [v for v in presets if v not in hidden]
                if hidden:
                    note += " Hidden (at or beyond liquidation): " + ", ".join(f"{v}%" for v in hidden) + "."
                if dv and dv >= lroe - 1e-9:
                    note += f" Your Settings default SL {dv:g}% ROE is at or beyond liquidation and will be rejected."
            m = self.tg.send(chat, head + f" ${d['margin']:g} {lev}x\n{name} % ROE (on margin; price move % = ROE % ÷ {lev})? "
                                          "Tap a preset or type a % ROE." + note,
                             kb([(f"{v}%", f"f:{v}") for v in presets], [(dlabel, "f:default"), ("None", "f:none")], nav))
        elif step == "summary":
            opts = {}
            for k in ("tp", "sl"):
                v = d[k]
                if v == "none":
                    opts[k] = "none"
                elif v == "default":
                    dv = self.cfg["default_tp_pct" if k == "tp" else "default_sl_pct"]
                    if dv:
                        opts[k] = f"{dv:g}%"
                else:
                    opts[k] = f"{v}%"
            try:
                p = self.prepare_open(d["sym"], side, d["margin"], d["lev"], opts)
            except TradeError as e:
                f["step"] = f["hist"].pop()
                return self.render(chat, err=str(e))
            m = self.ask(chat, self.confirm_text(p), {"type": "open", "plan": p}, back=True)
        else:
            m = None
        self.tg.unbutton(chat, prev)
        f["msg"] = m

    def flow_input(self, chat, val):
        f = self.flow
        if f["exp"] < time.time():
            self.flow = None
            return self.tg.send(chat, "That trade setup timed out. Tap LONG or SHORT to start again.")
        f["exp"] = time.time() + FLOW_TTL
        v = val.strip()
        if v.lower() == "cancel":
            self.tg.unbutton(chat, f.get("msg"))
            self.flow = None
            return self.tg.send(chat, "Cancelled. Nothing sent.")
        if v.lower() == "back":
            if f["hist"]:
                f["step"] = f["hist"].pop()
            return self.render(chat)
        step, d, side = f["step"], f["d"], f["side"]
        try:
            if step == "coin":
                a, _ = self.hl.asset(v)
                d["sym"] = a["name"]; nxt = "margin"
            elif step == "margin":
                m = C.parse_amount(v)
                a, _ = self.hl.asset(d["sym"])
                cap = C.lev_cap(d["sym"], self.cfg["lev_caps"], a["maxLeverage"])
                if m > self.cfg["max_margin"]:
                    raise TradeError(f"${m:g} is over your max ${self.cfg['max_margin']:g} per trade (change it in SETTINGS)")
                if m * cap < C.MIN_ORDER_USD:
                    raise TradeError(f"${m:g} is too small: even at {cap}x it is under the ${C.MIN_ORDER_USD:g} minimum")
                d["margin"] = m; nxt = "lev"
            elif step in ("lev", "lev_other"):
                if v.lower() == "other":
                    nxt = "lev_other"
                else:
                    try:
                        n = int(v.lower().rstrip("x"))
                    except ValueError:
                        raise TradeError(f"'{v}' is not a whole number")
                    a, _ = self.hl.asset(d["sym"])
                    cap = C.lev_cap(d["sym"], self.cfg["lev_caps"], a["maxLeverage"])
                    if not 1 <= n <= cap:
                        raise TradeError(f"leverage must be 1-{cap}x for {d['sym']}")
                    if d["margin"] * n < C.MIN_ORDER_USD:
                        raise TradeError(f"${d['margin']:g} x {n}x = ${d['margin'] * n:g}, under the ${C.MIN_ORDER_USD:g} minimum")
                    d["lev"] = n; nxt = "tp"
            elif step in ("tp", "sl"):
                if v.lower() in ("default", "none"):
                    d[step] = v.lower()
                else:
                    x = float(v.strip().lower().replace("roe", "").strip().rstrip("%").strip())
                    if not 0 < x:
                        raise TradeError("% ROE must be > 0")
                    if step == "sl":
                        a, mark = self.hl.asset(d["sym"])
                        lroe = C.liq_roe(mark, side, d["lev"], int(a["maxLeverage"]))
                        if x >= lroe - 1e-9:
                            raise TradeError(f"SL {x:g}% ROE is at or beyond liquidation (-{lroe:.1f}% ROE at {d['lev']}x)")
                    d[step] = f"{x:g}"
                nxt = "sl" if step == "tp" else "summary"
            else:
                return
        except (TradeError, ValueError) as e:
            return self.render(chat, err=str(e))
        if step != "lev_other":
            f["hist"].append(step)
        f["step"] = nxt
        self.render(chat)

    # ---------- dispatch ----------
    def on_callback(self, cq):
        chat = cq["message"]["chat"]["id"]
        mid = cq["message"]["message_id"]
        data = cq.get("data", "")
        self.tg.call("answerCallbackQuery", {"callback_query_id": cq["id"]}, timeout=10)
        if self.dup(("cb", mid, data)):
            return
        try:
            if data == "x":
                self.flow = None
                return self.tg.unbutton(chat, mid)
            if data[:2] in ("y:", "n:"):
                self.tg.unbutton(chat, mid)
                return self.run_confirm(chat, data[0], data[2:])
            if data.startswith("f:"):
                if not self.flow or self.flow.get("kind") != "open":
                    self.tg.unbutton(chat, mid)
                    return self.tg.send(chat, "That trade setup is no longer active. Tap LONG or SHORT.")
                return self.flow_input(chat, data[2:])
            if data.startswith("s:"):
                self.tg.unbutton(chat, mid)
                return self.on_setting(chat, data)
            if data.startswith("qc:"):
                sym = data[3:]
                if self.dup(("qc", sym)):
                    return
                self.tg.unbutton(chat, mid)
                return self.tg.send(chat, self.close_now(sym, None, cloid_for(chat, mid, data)))
            if data == "qca":
                self.tg.unbutton(chat, mid)
                n = len(self.positions())
                return self.ask(chat, f"Close ALL {n} position(s) at market on {self.cfg['network'].upper()}?", {"type": "closeall"})
            if data.startswith("cl:"):
                self.tg.unbutton(chat, mid)
                return self.cmd_close(chat, [data[3:]])
        except TradeError as e:
            self.tg.send(chat, rej(e))

    def on_text(self, chat, text, msg_id):
        t = text.strip()
        up = t.upper()
        menu = {"LONG": lambda: self.start_flow(chat, 1), "SHORT": lambda: self.start_flow(chat, -1),
                "POSITIONS": lambda: self.cmd_positions(chat), "ORDERS": lambda: self.cmd_orders(chat),
                "CLOSE": lambda: self.cmd_close_menu(chat), "BALANCE": lambda: self.cmd_balance(chat),
                "SETTINGS": lambda: self.settings_menu(chat)}
        if up in menu:
            if self.flow and self.flow.get("kind") == "open":
                self.tg.unbutton(chat, self.flow.get("msg"))
            self.flow = None
            return menu[up]()
        if t.startswith("/"):
            return self.handle(chat, t, msg_id)
        f = self.flow
        if f and f["kind"] == "open":
            return self.flow_input(chat, t)
        if f and f["kind"] in ("settype", "setcoin"):
            if f["exp"] < time.time():
                self.flow = None
                return self.tg.send(chat, "Settings input timed out.")
            if f["kind"] == "setcoin":
                a, _ = self.hl.asset(t)
                return self.on_setting(chat, f"s:{f['key']}:{a['name']}")
            return self.apply_setting(chat, f["key"], t)
        self.tg.send(chat, "Use the menu buttons below, or send /help.", MENU)

    def handle(self, chat, text, msg_id):
        parts = text.strip().split()
        cmd = parts[0].split("@")[0].lower()
        args = parts[1:]
        if cmd in ("/ql", "/qs"):
            return self.quick_open(chat, text, msg_id)
        if cmd == "/qc":
            return self.cmd_qc(chat)
        if cmd in ("/start", "/menu"):
            return self.tg.send(chat, "Menu is below. Send /help for everything the bot can do.", MENU)
        if cmd == "/help":
            return self.tg.send(chat, HELP, MENU)
        if cmd == "/long":
            return self.cmd_open(chat, 1, args)
        if cmd == "/short":
            return self.cmd_open(chat, -1, args)
        if cmd == "/close":
            return self.cmd_close(chat, args)
        if cmd == "/cancel":
            return self.cmd_cancel(chat, args)
        if cmd == "/positions":
            return self.cmd_positions(chat)
        if cmd == "/orders":
            return self.cmd_orders(chat)
        if cmd == "/balance":
            return self.cmd_balance(chat)
        if cmd == "/settings":
            return self.settings_menu(chat)
        if cmd == "/setmax":
            return self.apply_setting(chat, "maxm", args[0] if args else "0")
        if cmd == "/setlev":
            if len(args) != 2:
                raise TradeError("usage: /setlev BTC 40  or  /setlev default 10")
            scope = "default" if args[0].lower() == "default" else self.hl.asset(args[0])[0]["name"]
            return self.apply_setting(chat, f"cap:{scope}", args[1])
        if cmd == "/slip":
            return self.apply_setting(chat, "slip", args[0] if args else "0")
        if cmd == "/network":
            if not args:
                return self.tg.send(chat, f"Network: {self.cfg['network'].upper()} ({URLS[self.cfg['network']]})\n"
                                          f"Trading: {'enabled' if self.hl.ex else self.hl.trade_block}")
            to = args[0].lower()
            if to not in URLS:
                raise TradeError("usage: /network testnet|mainnet")
            if os.environ.get("HYPERBOT_FORCE_TESTNET") == "1" and to == "mainnet":
                raise TradeError("mainnet is locked by the server config (HYPERBOT_FORCE_TESTNET=1)")
            if to == self.cfg["network"]:
                return self.tg.send(chat, f"Already on {to}.")
            return self.ask(chat, f"Switch to {to.upper()}?" + (" ⚠️ REAL MONEY." if to == "mainnet" else ""),
                            {"type": "network", "to": to})
        self.tg.send(chat, "Unknown command. Send /help.")

    def process(self, u, uid):
        try:
            if "callback_query" in u:
                cq = u["callback_query"]
                if cq["from"]["id"] != uid:
                    log.info("unauthorized user id"); return
                self.on_callback(cq)
            elif "message" in u and "text" in u["message"]:
                m = u["message"]
                if m.get("from", {}).get("id") != uid or m["chat"]["type"] != "private":
                    log.info("unauthorized user id"); return
                try:
                    self.on_text(m["chat"]["id"], m["text"], m["message_id"])
                except TradeError as e:
                    self.tg.send(m["chat"]["id"], rej(e))
        except Exception as e:
            log.exception("handler error")
            try:
                chat = (u.get("message") or u["callback_query"]["message"])["chat"]["id"]
                self.tg.send(chat, f"Error: {type(e).__name__}: {str(e)[:150]}")
            except Exception:
                pass

    def run(self):
        uid = self.cfg.get("allowed_user_id")
        if not isinstance(uid, int) or uid <= 0:
            log.error("allowed_user_id not configured; exiting"); sys.exit(1)
        threading.Thread(target=self.refresher, daemon=True).start()
        r = self.tg.call("setMyCommands", {"commands": [{"command": c, "description": d} for c, d in BOT_COMMANDS]})
        log.info("setMyCommands ok=%s", bool(r.get("ok")))
        for name, default in (("send-online", f"Hyperliquid bot is online ({self.cfg['network']}). Send /help."),
                              ("send-upgraded", "Bot upgraded: menu buttons + /QL /QS /QC. Send /help.")):
            fp = os.path.join(STATE, name)
            if os.path.exists(fp):
                ok = self.tg.send(uid, default, MENU)
                os.remove(fp)
                log.info("%s message sent=%s", name, bool(ok))
        while True:
            r = self.tg.call("getUpdates", {"offset": self.cfg["offset"], "timeout": 30,
                                            "allowed_updates": ["message", "callback_query"]}, timeout=45)
            if not r.get("ok"):
                time.sleep(3); continue
            for u in r["result"]:
                self.cfg["offset"] = u["update_id"] + 1
                save_cfg(self.cfg)
                self.process(u, uid)


if __name__ == "__main__":
    Bot().run()
