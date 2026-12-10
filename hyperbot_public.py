#!/usr/bin/env python3
"""Hyperliquid Telegram trading bot, public multi-user edition.

Anyone can /start it. Each Telegram user gets their own settings and their own Hyperliquid
API (agent) wallet, stored encrypted (AES-256-GCM) with a per-install master key.
The exchange client is wrapped so only order / cancel / updateLeverage actions can ever be
signed and posted: the bot cannot withdraw or transfer funds. Long-polling only (no inbound port).
"""
import base64, datetime, json, logging, os, re, sqlite3, sys, threading, time
from collections import deque

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import requests
import hbcore as C
from hbcore import TradeError
import hbbase as B

# ---------------------------------------------------------------- logging (scrubbed)
KEY_RE = re.compile(r"(?i)\b(0x)?[0-9a-f]{64}\b")
TOKEN_RE = re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b")


def scrub(s):
    return TOKEN_RE.sub("[REDACTED]", KEY_RE.sub("[REDACTED]", str(s)))


class ScrubFormatter(logging.Formatter):
    def format(self, record):
        return scrub(super().format(record))


for _h in logging.getLogger().handlers:
    _h.setFormatter(ScrubFormatter("%(levelname)s %(message)s"))
log = logging.getLogger("hyperbot-public")

ALLOWED_ACTIONS = {"order", "cancel", "updateLeverage"}
ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
PK_RE = re.compile(r"^(0x)?[0-9a-fA-F]{64}$")
SESSION_IDLE = 1800

DEFAULT_SETTINGS = {
    "operator_telegram_id": None,        # admin (/admin) + operator; None = no admin
    "operator_name": "the operator",     # used in the disclaimer ("stored encrypted on <name>'s server")
    "max_users": 500,
    "user_cmds_per_min": 20,
    "user_orders_per_min": 5,
    "global_orders_per_min": 60,
    "default_network": "mainnet",
    "allow_testnet": True,
    "disabled_flag_path": None,          # if this file exists the bot is OFF for everyone (kill switch)
    "status_path": None,                 # optional JSON status file (user counts) for an external controller
    "activity_retention_days": 30,
    "timezone": "UTC",                   # for activity log days and the recap
    "recap_chat_id": None,               # optional daily recap target (recap.py)
}


def load_settings():
    s = dict(DEFAULT_SETTINGS)
    paths = [os.environ.get("HBP_CONFIG")]
    cd = os.environ.get("CREDENTIALS_DIRECTORY")
    if cd:
        paths.append(os.path.join(cd, "config.json"))
    paths.append("/etc/hyperbot-public/config.json")
    for p in paths:
        if p and os.path.isfile(p):
            with open(p) as f:
                s.update(json.load(f))
            break
    env = {"OPERATOR_TELEGRAM_ID": ("operator_telegram_id", int), "HBP_MAX_USERS": ("max_users", int),
           "HBP_DISABLED_FLAG": ("disabled_flag_path", str), "HBP_STATUS_PATH": ("status_path", str),
           "HBP_TIMEZONE": ("timezone", str), "HBP_DEFAULT_NETWORK": ("default_network", str),
           "HBP_OPERATOR_NAME": ("operator_name", str), "HBP_RECAP_CHAT_ID": ("recap_chat_id", int)}
    for k, (name, typ) in env.items():
        if os.environ.get(k):
            s[name] = typ(os.environ[k])
    return s


def state_dir():
    return os.environ.get("HBP_STATE_DIR") or os.environ.get("STATE_DIRECTORY", "/var/lib/hyperbot-public").split(":")[0]


def read_secret(cred_name, env_file, env_value=None):
    """systemd credential first, then a file path from env, then (token only) a raw env value."""
    cd = os.environ.get("CREDENTIALS_DIRECTORY")
    for p in ([os.path.join(cd, cred_name)] if cd else []) + [os.environ.get(env_file)]:
        if p and os.path.isfile(p):
            with open(p) as f:
                return f.read().strip()
    if env_value and os.environ.get(env_value):
        return os.environ[env_value].strip()
    return None


def tz(settings):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(settings.get("timezone") or "UTC")
    except Exception:
        return datetime.timezone.utc


def mask_addr(a):
    return f"{a[:6]}…{a[-4:]}" if a else "not set"


# ---------------------------------------------------------------- encryption
class Vault:
    """AES-256-GCM. Ciphertext is bound to the Telegram user id (AAD), so rows can't be swapped."""
    def __init__(self, master):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        m = master.strip()
        raw = base64.urlsafe_b64decode(m + "=" * (-len(m) % 4))
        if len(raw) != 32:
            raise ValueError("master key must be 32 bytes, urlsafe-base64 encoded")
        self._aead = AESGCM(raw)

    @staticmethod
    def generate():
        return base64.urlsafe_b64encode(os.urandom(32)).decode()

    def enc(self, uid, secret):
        n = os.urandom(12)
        return b"\x01" + n + self._aead.encrypt(n, secret.encode(), f"hbp-user:{uid}".encode())

    def dec(self, uid, blob):
        blob = bytes(blob)
        if blob[:1] != b"\x01":
            raise ValueError("unknown key format")
        return self._aead.decrypt(blob[1:13], blob[13:], f"hbp-user:{uid}".encode()).decode()


# ---------------------------------------------------------------- storage
class Store:
    COLS = ("uid", "username", "created", "last_seen", "accepted", "cfg", "main_addr", "agent_addr", "enc_key")

    def __init__(self, path):
        self.path, self.lock = path, threading.RLock()
        if path != ":memory:" and not os.path.exists(path):
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        if path != ":memory:":
            os.chmod(path, 0o600)
        self.db.execute("PRAGMA secure_delete=ON")
        self.db.execute("""CREATE TABLE IF NOT EXISTS users(uid INTEGER PRIMARY KEY, username TEXT, created REAL,
            last_seen REAL, accepted REAL, cfg TEXT, main_addr TEXT, agent_addr TEXT, enc_key BLOB)""")
        self.db.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)")

    def get(self, uid):
        with self.lock:
            r = self.db.execute(f"SELECT {','.join(self.COLS)} FROM users WHERE uid=?", (uid,)).fetchone()
        return dict(zip(self.COLS, r)) if r else None

    def add(self, uid, username, cfg):
        now = time.time()
        with self.lock:
            self.db.execute("INSERT INTO users(uid,username,created,last_seen,cfg) VALUES(?,?,?,?,?)",
                            (uid, username, now, now, json.dumps(cfg)))

    def update(self, uid, **kw):
        bad = set(kw) - set(self.COLS)
        if bad:
            raise ValueError(bad)
        with self.lock:
            self.db.execute(f"UPDATE users SET {','.join(k + '=?' for k in kw)} WHERE uid=?", (*kw.values(), uid))

    def delete_key(self, uid):
        with self.lock:
            self.db.execute("UPDATE users SET enc_key=NULL, agent_addr=NULL WHERE uid=?", (uid,))
            self.db.execute("VACUUM")

    def count(self, where="1=1", args=()):
        with self.lock:
            return self.db.execute(f"SELECT COUNT(*) FROM users WHERE {where}", args).fetchone()[0]

    def all_rows(self):
        with self.lock:
            return [dict(zip(self.COLS, r)) for r in self.db.execute(f"SELECT {','.join(self.COLS)} FROM users")]

    def meta(self, k, default=None):
        with self.lock:
            r = self.db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return r[0] if r else default

    def set_meta(self, k, v):
        with self.lock:
            self.db.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


# ---------------------------------------------------------------- activity log (never keys)
class ActivityLog:
    """One JSONL file per day (operator timezone) under <state>/activity, mode 600, pruned after N days."""
    def __init__(self, folder, zone, retention_days=30):
        self.dir, self.zone, self.keep, self.lock = folder, zone, int(retention_days), threading.Lock()
        os.makedirs(folder, mode=0o700, exist_ok=True)
        self._pruned = None

    def day(self, ts=None):
        return datetime.datetime.fromtimestamp(ts or time.time(), self.zone).strftime("%Y-%m-%d")

    def write(self, ev):
        ev = dict(ev)
        ev.setdefault("ts", time.time())
        line = scrub(json.dumps(ev, separators=(",", ":"), default=str))
        p = os.path.join(self.dir, self.day(ev["ts"]) + ".jsonl")
        with self.lock:
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a") as f:
                f.write(line + "\n")
            if self._pruned != self.day():
                self.prune()

    def prune(self, now=None):
        cutoff = (datetime.datetime.fromtimestamp(now or time.time(), self.zone).date()
                  - datetime.timedelta(days=self.keep))
        for n in os.listdir(self.dir):
            try:
                if n.endswith(".jsonl") and datetime.date.fromisoformat(n[:10]) < cutoff:
                    os.remove(os.path.join(self.dir, n))
            except ValueError:
                pass
        self._pruned = self.day(now)

    def read(self, day):
        p = os.path.join(self.dir, day + ".jsonl")
        if not os.path.exists(p):
            return []
        out = []
        with open(p) as f:
            for l in f:
                try:
                    out.append(json.loads(l))
                except ValueError:
                    pass
        return out


class RateLimiter:
    def __init__(self, n, per=60.0):
        self.n, self.per, self.q, self.lock = n, per, {}, threading.Lock()

    def hit(self, key="*", now=None):
        """Record one event; return False (and don't record) if the limit is already reached."""
        now = now or time.time()
        with self.lock:
            d = self.q.setdefault(key, deque())
            while d and now - d[0] >= self.per:
                d.popleft()
            if len(d) >= self.n:
                return False
            d.append(now)
            return True


# ---------------------------------------------------------------- market + per-user exchange
class Market:
    """Shared mark/meta cache for one network (one per network, shared by all users)."""
    def __init__(self, network):
        self.network, self.url = network, B.URLS[network]
        self.s = requests.Session()
        self.assets, self.idx, self.ts, self._info, self.lock = {}, {}, 0.0, None, threading.Lock()

    def refresh(self):
        r = self.s.post(self.url + "/info", json={"type": "metaAndAssetCtxs"}, timeout=10)
        meta, ctxs = r.json()
        a, idx = {}, {}
        for i, (u, c) in enumerate(zip(meta["universe"], ctxs)):
            idx[i] = u["name"]
            if c.get("markPx") is None:
                continue
            a[u["name"].upper()] = {"name": u["name"], "szDecimals": u["szDecimals"], "maxLeverage": u["maxLeverage"],
                                    "mark": float(c["markPx"]), "delisted": bool(u.get("isDelisted"))}
        self.assets, self.idx, self.ts = a, idx, time.time()

    @property
    def info(self):
        with self.lock:
            if self._info is None:
                from hyperliquid.info import Info
                self._info = Info(self.url, skip_ws=True)
            return self._info

    def info_post(self, body):
        return self.s.post(self.url + "/info", json=body, timeout=10).json()


def guard_exchange(ex, recorder=None, coin_of=lambda a: str(a)):
    """Allow only order/cancel/updateLeverage to be signed AND posted. Everything else raises."""
    orig_post_action, orig_post = ex._post_action, ex.post
    levs = {}

    def guarded_post_action(action, signature, nonce):
        t = action.get("type") if isinstance(action, dict) else None
        if t not in ALLOWED_ACTIONS:
            log.error("blocked non-trading action type=%s", t)
            raise RuntimeError("action type not allowed")
        try:
            res = orig_post_action(action, signature, nonce)
        except Exception as e:
            if recorder and t == "order":
                recorder({"type": "order_error", "error": type(e).__name__})
            raise
        if recorder:
            try:
                record(action, res)
            except Exception:
                log.warning("activity record failed")
        return res

    def guarded_post(path, payload=None):
        a = (payload or {}).get("action") if isinstance(payload, dict) else None
        if path == "/exchange" and (not isinstance(a, dict) or a.get("type") not in ALLOWED_ACTIONS):
            log.error("blocked /exchange post")
            raise RuntimeError("action type not allowed")
        return orig_post(path, payload)

    def record(action, res):
        t = action["type"]
        if t == "updateLeverage":
            levs[coin_of(action.get("asset"))] = action.get("leverage")
            return
        sts = B.statuses(res)
        if t == "cancel":
            recorder({"type": "cancel", "count": len(action.get("cancels", [])),
                      "ok": sum(1 for s in sts if s == "success")})
            return
        for o, st in zip(action.get("orders", []), sts + [None] * (len(action.get("orders", [])) - len(sts))):
            coin = coin_of(o.get("a"))
            ot = o.get("t", {})
            if "trigger" in ot:
                kind, trig = ot["trigger"].get("tpsl"), ot["trigger"].get("triggerPx")
            else:
                kind, trig = ("close" if o.get("r") else "entry"), None
            ev = {"type": "order", "coin": coin, "kind": kind, "side": "buy" if o.get("b") else "sell",
                  "sz": o.get("s"), "px": o.get("p"), "trigger": trig, "lev": levs.get(coin)}
            if isinstance(st, dict) and "filled" in st:
                ev.update(status="filled", avg=st["filled"].get("avgPx"), filled=st["filled"].get("totalSz"))
            elif isinstance(st, dict) and "resting" in st or st == "waitingForTrigger":
                ev.update(status="placed")
            else:
                ev.update(status="failed", error=scrub(str((st or {}).get("error", st) if isinstance(st, dict) else st))[:160])
            recorder(ev)

    ex._post_action, ex.post = guarded_post_action, guarded_post
    return ex


class UserHL(B.HL):
    """Per-user view: shared market cache + this user's addresses and (optional) guarded exchange."""
    def __init__(self, market, main_addr, wallet, block, recorder=None):
        self.market, self.network, self.url, self.main = market, market.network, market.url, main_addr
        self._ms = market.s
        self._taker, self._taker_ts, self._mode, self._mode_ts = None, 0.0, None, 0.0
        self.ex, self.trade_block = None, block
        if wallet is not None and block is None:
            from hyperliquid.exchange import Exchange
            ex = Exchange(wallet, self.url, account_address=main_addr, meta=market.info.meta())
            self.ex = guard_exchange(ex, recorder, lambda a: market.idx.get(a, str(a)))

    info = property(lambda self: self.market.info)
    assets = property(lambda self: self.market.assets)
    ts = property(lambda self: self.market.ts)

    def refresh(self):
        self.market.refresh()


def default_agent_check(market, main, agent):
    """True if `agent` is an approved API wallet of `main` on this network (userRole, then extraAgents)."""
    try:
        r = market.info_post({"type": "userRole", "user": agent})
        if isinstance(r, dict) and r.get("role") == "agent" and str((r.get("data") or {}).get("user", "")).lower() == main.lower():
            return True
    except Exception as e:
        log.warning("userRole failed: %s", type(e).__name__)
    try:
        ea = market.info_post({"type": "extraAgents", "user": main}) or []
        return any(str(x.get("address", "")).lower() == agent.lower() for x in ea)
    except Exception as e:
        log.warning("extraAgents failed: %s", type(e).__name__)
        return False


# ---------------------------------------------------------------- texts
def disclaimer(s):
    return ("⚠️ DISCLAIMER — please read\n"
            "• This bot is NOT financial advice. Leveraged trading can lose all of your margin quickly.\n"
            "• You alone are responsible for every trade you place with it.\n"
            "• The software is provided AS-IS, without warranty of any kind (MIT license). Bugs, outages, "
            "exchange or Telegram problems can happen.\n"
            f"• If you add an API wallet key, it is stored ENCRYPTED on {s['operator_name']}'s server so the bot can sign "
            "orders for you. An API wallet can trade but can NOT withdraw or transfer funds, and this bot never tries to.\n"
            f"• The operator logs activity and trades (commands, coins, sizes, prices, PnL, errors — never keys) for "
            f"monitoring and a daily summary; logs are kept {s['activity_retention_days']} days.\n"
            "Tap “I accept” to continue.")


API_WALLET_HOWTO = (
    "HOW TO CREATE A HYPERLIQUID API WALLET\n"
    "1. Open app.hyperliquid.xyz and connect your main wallet.\n"
    "2. More → API.\n"
    "3. Name it (e.g. telegram-bot), click Generate, then Authorize API Wallet and sign. Choose a validity period.\n"
    "4. Copy the PRIVATE KEY shown — it is shown only ONCE.\n"
    "5. Here: SETTINGS → 👛 Wallet → Set main address (your normal wallet address, 0x…), then Set API key and paste "
    "the API wallet private key. The bot deletes that message immediately and checks the key really is an approved "
    "API wallet for your address.\n"
    "NEVER send your MAIN wallet private key or seed phrase — the bot rejects it. An API wallet can trade but can't "
    "withdraw. You can revoke it any time in More → API.")


def public_help(s):
    h = B.HELP
    h = h.replace("HYPERLIQUID BOT — HELP\nOnly you can use this bot. Isolated margin only. It never withdraws or transfers funds.",
                  "HYPERLIQUID BOT — HELP (multi-user)\nEach Telegram user has their own settings and wallet. Isolated margin only. "
                  "It never withdraws or transfers funds: its exchange client can only place orders, cancel orders and set leverage.")
    h = h.replace("• SETTINGS — change everything with buttons:", "• SETTINGS — 👛 Wallet (main address + API key: set, view masked, replace, delete) and everything else with buttons:")
    h = h.replace("• /setmax 50 — max $ margin per trade (up to $1000).", "• /setmax 50 — max $ margin per trade (default $50, up to $1000).")
    h = h.replace('· "trading disabled: …" (agent key missing / not approved on this network).',
                  '· "trading disabled: …" (wallet not set, or API wallet not approved on this network) · rate limits '
                  f'({s["user_cmds_per_min"]} commands/min, {s["user_orders_per_min"]} orders/min per user).')
    h += ("\n\nWALLET & SAFETY\n• /wallet — wallet screen.  /disclaimer — read the disclaimer again.\n"
          "• Network: MAINNET by default (real money). Trading starts only after you set your main address and an approved API key. "
          "/network testnet switches to testnet (the API wallet must be approved there too).\n"
          f"• The operator logs activity and trades (never keys), kept {s['activity_retention_days']} days.\n\n" + API_WALLET_HOWTO)
    return h


def disabled_text():
    return ("⏸ This bot is temporarily disabled by the operator. No orders will be placed.\n"
            "Your existing positions are untouched. Manage them in the Hyperliquid app (app.hyperliquid.xyz); "
            "take-profit / stop-loss orders already on the exchange stay live.")


PUBLIC_COMMANDS = B.BOT_COMMANDS[:-1] + [("wallet", "Wallet: main address + API key"), ("disclaimer", "Disclaimer"),
                                          ("help", "Full help + API wallet how-to")]


def chunks(text, n=4000):
    out, cur = [], ""
    for para in text.split("\n"):
        if len(cur) + len(para) + 1 > n and cur:
            out.append(cur); cur = ""
        cur += para + "\n"
    if cur.strip():
        out.append(cur)
    return out


# ---------------------------------------------------------------- per-user bot
class UserBot(B.Bot):
    def __init__(self, app, uid, row):
        self.app, self.uid, self.username = app, uid, row.get("username")
        self.cfg = app.default_user_cfg()
        try:
            self.cfg.update(json.loads(row.get("cfg") or "{}"))
        except ValueError:
            pass
        self.pending, self.flow, self.recent = {}, None, {}
        self.tg, self.persist, self._hl, self.last_used = app.tg, True, None, time.time()

    # wiring used by the base engine
    @property
    def main_addr(self):
        return (self.app.store.get(self.uid) or {}).get("main_addr")

    @property
    def hl(self):
        if self._hl is None:
            self._hl = self.app.build_hl(self)
        return self._hl

    @hl.setter
    def hl(self, v):
        self._hl = v

    def save(self):
        self.app.store.update(self.uid, cfg=json.dumps(self.cfg))

    def connect(self):
        self._hl = None

    def row(self):
        return self.app.store.get(self.uid) or {}

    # gates
    def need_main(self):
        if not self.main_addr:
            raise TradeError("trading disabled: set your wallet first — SETTINGS → 👛 Wallet (or /wallet)")

    def need_trading(self):
        if self.app.disabled():
            raise TradeError("trading disabled: the operator has temporarily disabled this bot. Your positions and "
                             "exchange-side TP/SL are untouched; manage them in the Hyperliquid app.")
        if not self.row().get("accepted"):
            raise TradeError("trading disabled: accept the disclaimer first (/start)")
        self.need_main()
        super().need_trading()

    def order_gate(self):
        self.need_trading()
        self.app.order_gate(self.uid)

    def exec_open(self, chat, p, cloid_hex):
        self.order_gate()
        return super().exec_open(chat, p, cloid_hex)

    def quick_open(self, chat, text, msg_id):
        self.need_trading()
        side, sym_in, margin = C.parse_quick(text)
        a, _ = self.hl.asset(sym_in)
        if ("q", side, a["name"], margin) not in {k for k, t in self.recent.items() if time.time() - t < B.DUP_WINDOW}:
            self.app.order_gate(self.uid)
        return super().quick_open(chat, text, msg_id)

    def close_now(self, sym, slip, cloid_hex):
        self.order_gate()
        return super().close_now(sym, slip, cloid_hex)

    def cancel_orders(self, sym):
        self.order_gate()
        return super().cancel_orders(sym)

    def cmd_positions(self, chat):
        self.need_main(); return super().cmd_positions(chat)

    def cmd_orders(self, chat):
        self.need_main(); return super().cmd_orders(chat)

    def cmd_balance(self, chat):
        self.need_main(); return super().cmd_balance(chat)

    # settings + wallet
    def settings_text(self):
        r = self.row()
        w = (f"👛 Wallet: main {mask_addr(r.get('main_addr'))}, API wallet "
             f"{mask_addr(r.get('agent_addr')) if r.get('enc_key') else 'not set'}\n")
        if not r.get("main_addr") or not r.get("enc_key"):
            c = self.cfg
            return (w + f"⚙️ SETTINGS\nNetwork: {c['network'].upper()} — trading DISABLED until the wallet is set\n"
                    f"Max margin/trade: ${c['max_margin']:g}\nDefault slippage: {c['slip_pct']:g}% (hard cap {C.HARD_SLIP_PCT:g}%)\n"
                    f"Quick TP: {c['quick_tp_pct']:g}% ROE, no SL")
        return w + super().settings_text()

    def settings_menu(self, chat):
        self.flow = None
        self.tg.send(chat, self.settings_text(), B.kb(
            [("👛 Wallet", "w:menu")],
            [("Max margin", "s:maxm"), ("Slippage", "s:slip")],
            [("Default leverage", "s:dlev"), ("Leverage caps", "s:cap")],
            [("Default TP %", "s:dtp"), ("Default SL %", "s:dsl")],
            [("Quick TP %", "s:qtp"), ("Quick leverage", "s:qls")],
            [("Network", "s:net"), ("✖ Done", "x")]))

    def wallet_menu(self, chat, note=""):
        self.flow = None
        r = self.row()
        if not r.get("accepted"):
            return self.app.send_disclaimer(chat)
        has_key = bool(r.get("enc_key"))
        txt = ((note + "\n\n") if note else "") + (
            f"👛 WALLET ({self.cfg['network'].upper()})\n"
            f"Main address: {r.get('main_addr') or 'not set'}\n"
            f"API wallet: {('agent ' + mask_addr(r.get('agent_addr')) + ' (key stored encrypted, never shown)') if has_key else 'not set'}\n"
            "The bot can only place/cancel orders and set leverage. It can never withdraw or transfer.")
        rows = [[("Set main address" if not r.get("main_addr") else "Change main address", "w:main")],
                [("Set API key" if not has_key else "Replace API key", "w:key")]]
        if has_key:
            rows.append([("Check API key", "w:check"), ("🗑 Delete API key", "w:del")])
        rows.append([("How to create an API wallet", "w:howto")])
        rows.append([("⬅ Settings", "s:menu"), ("✖ Done", "x")])
        self.tg.send(chat, txt, B.kb(*rows))

    def on_wallet(self, chat, mid, data):
        self.tg.unbutton(chat, mid)
        r = self.row()
        key = data[2:]
        if key == "howto":
            return self.tg.send(chat, API_WALLET_HOWTO, B.kb([("⬅ Wallet", "w:menu")]))
        if not r.get("accepted"):
            return self.app.send_disclaimer(chat)
        if key == "menu":
            return self.wallet_menu(chat)
        if key == "main":
            self.flow = {"kind": "setmain", "exp": time.time() + B.FLOW_TTL}
            return self.tg.send(chat, "Send your MAIN wallet PUBLIC address (0x followed by 40 hex characters). "
                                      "This is your normal Hyperliquid account address, not a key.",
                                B.kb([("✖ Cancel", "w:menu")]))
        if key == "key":
            if not r.get("main_addr"):
                return self.wallet_menu(chat, "Set your main address first.")
            self.flow = {"kind": "setkey", "exp": time.time() + B.FLOW_TTL}
            return self.tg.send(chat, "Paste your API WALLET private key now (from app.hyperliquid.xyz → More → API).\n"
                                      "• I delete your message immediately.\n• NEVER send your main wallet key or seed phrase.\n"
                                      f"• It must be an API wallet approved for {mask_addr(r['main_addr'])} on {self.cfg['network']}.",
                                B.kb([("✖ Cancel", "w:menu")]))
        if key == "del":
            return self.tg.send(chat, "Delete your stored API key? Trading stops until you add one again.",
                                B.kb([("🗑 Yes, delete it", "w:delyes"), ("✖ No", "w:menu")]))
        if key == "delyes":
            self.app.store.delete_key(self.uid)
            self._hl = None
            self.app.act(self, {"type": "wallet", "action": "key_deleted"})
            return self.wallet_menu(chat, "🗑 API key deleted from the database. Tip: also revoke that API wallet in "
                                          "app.hyperliquid.xyz → More → API.")
        if key == "check":
            self._hl = None
            blk = self.hl.trade_block
            return self.wallet_menu(chat, ("✅ API wallet is approved on " + self.cfg["network"] + ".") if not blk else ("⚠️ " + blk))

    def handle_key_message(self, chat, text, msg_id):
        """Called for any message that is (or might be) a private key. Deletes it first, always."""
        res = self.tg.call("deleteMessage", {"chat_id": chat, "message_id": msg_id}, timeout=10)
        deleted = bool(res.get("ok"))
        dwarn = "" if deleted else ("\n⚠️ I could NOT delete your message. Delete it yourself now (long-press → Delete for both).")
        in_flow = bool(self.flow and self.flow.get("kind") == "setkey" and self.flow["exp"] > time.time())
        self.flow = None
        buf = text.strip()
        try:
            if not in_flow:
                return self.tg.send(chat, "🔐 That looked like a private key, so I deleted it and did NOT store it." + dwarn +
                                    "\nTo add an API key use SETTINGS → 👛 Wallet → Set API key.")
            if not PK_RE.match(buf):
                return self.tg.send(chat, "❌ That is not a private key (expected 64 hex characters, optional 0x). Nothing stored." + dwarn)
            from eth_account import Account
            try:
                addr = Account.from_key(buf if buf.lower().startswith("0x") else "0x" + buf).address
            except Exception:
                return self.tg.send(chat, "❌ That key is not valid. Nothing stored." + dwarn)
            main = self.main_addr
            if addr.lower() == main.lower():
                self.app.act(self, {"type": "wallet", "action": "rejected_main_key"})
                return self.tg.send(chat, "⛔ That is your MAIN wallet private key. I did NOT store it and wiped it.\n"
                                          "Only use an API wallet key (More → API on app.hyperliquid.xyz). Because the main key "
                                          "was sent over Telegram, consider it exposed: move funds to a new wallet." + dwarn)
            net = self.cfg["network"]
            if not self.app.agent_check(self.app.market(net), main, addr):
                self.app.act(self, {"type": "wallet", "action": "rejected_not_agent"})
                return self.tg.send(chat, f"⛔ {mask_addr(addr)} is not an approved API wallet for {mask_addr(main)} on {net}. "
                                          "Nothing stored. Only use an API wallet you generated and authorized in "
                                          "app.hyperliquid.xyz → More → API (and on the same network)." + dwarn)
            blob = self.app.vault.enc(self.uid, buf if buf.lower().startswith("0x") else "0x" + buf)
            self.app.store.update(self.uid, enc_key=blob, agent_addr=addr)
            self._hl = None
            self.app.act(self, {"type": "wallet", "action": "key_set", "network": net})
            return self.wallet_menu(chat, f"✅ API wallet {mask_addr(addr)} verified and stored encrypted. "
                                          f"Your message was {'deleted' if deleted else 'NOT deleted'}." + dwarn +
                                    "\nTrading is enabled. Tap LONG/SHORT or send /help.")
        finally:
            buf = None
            text = None

    # dispatch overrides
    def on_callback(self, cq):
        data = cq.get("data", "")
        chat, mid = cq["message"]["chat"]["id"], cq["message"]["message_id"]
        if data.startswith("w:") or data == "acc":
            self.tg.call("answerCallbackQuery", {"callback_query_id": cq["id"]}, timeout=10)
            if self.dup(("cb", mid, data)):
                return
            if data == "acc":
                self.tg.unbutton(chat, mid)
                if not self.row().get("accepted"):
                    self.app.store.update(self.uid, accepted=time.time())
                    self.app.act(self, {"type": "accepted"})
                return self.tg.send(chat, "✅ Thanks. Next: set up your wallet.\n\n" + API_WALLET_HOWTO,
                                    B.kb([("👛 Wallet", "w:menu")]))
            try:
                return self.on_wallet(chat, mid, data)
            except TradeError as e:
                return self.tg.send(chat, B.rej(e))
        return super().on_callback(cq)

    def on_text(self, chat, text, msg_id):
        t = text.strip()
        if PK_RE.match(t) or (self.flow and self.flow.get("kind") == "setkey"):
            return self.handle_key_message(chat, text, msg_id)
        if self.flow and self.flow.get("kind") == "setmain" and not t.startswith("/") and t.upper() not in (
                "LONG", "SHORT", "POSITIONS", "ORDERS", "CLOSE", "BALANCE", "SETTINGS"):
            if self.flow["exp"] < time.time():
                self.flow = None
                return self.tg.send(chat, "Timed out. Open /wallet again.")
            if not ADDR_RE.match(t):
                return self.tg.send(chat, "❌ Not a valid address. Send 0x followed by 40 hex characters, or tap Cancel.",
                                    B.kb([("✖ Cancel", "w:menu")]))
            old = self.row()
            changed = (old.get("main_addr") or "").lower() != t.lower()
            self.app.store.update(self.uid, main_addr=t)
            if changed and old.get("enc_key"):
                self.app.store.delete_key(self.uid)
            self._hl = None
            self.app.act(self, {"type": "wallet", "action": "main_set"})
            return self.wallet_menu(chat, "✅ Main address saved." + (" Your old API key was deleted (it belonged to the "
                                                                    "previous address)." if changed and old.get("enc_key") else ""))
        return super().on_text(chat, text, msg_id)

    def handle(self, chat, text, msg_id):
        cmd = text.strip().split()[0].split("@")[0].lower()
        if cmd == "/start":
            return self.app.cmd_start(self, chat)
        if cmd == "/help":
            for i, part in enumerate(chunks(public_help(self.app.s))):
                self.tg.send(chat, part, B.MENU if i == 0 else None)
            return
        if cmd == "/disclaimer":
            return self.app.send_disclaimer(chat, accepted=bool(self.row().get("accepted")))
        if cmd == "/wallet":
            return self.wallet_menu(chat)
        if cmd == "/admin":
            return self.app.cmd_admin(self, chat)
        if cmd == "/network":
            args = text.split()[1:]
            if args and args[0].lower() == "testnet" and not self.app.s.get("allow_testnet", True):
                raise TradeError("testnet is disabled on this server")
        return super().handle(chat, text, msg_id)


# ---------------------------------------------------------------- app
class App:
    def __init__(self, settings, tg, store, vault, actlog, agent_check=None, make_hl=None, market_cls=Market):
        self.s, self.tg, self.store, self.vault, self.actlog = settings, tg, store, vault, actlog
        self.agent_check = agent_check or default_agent_check
        self.make_hl = make_hl or (lambda market, main, wallet, block, rec: UserHL(market, main, wallet, block, rec))
        self.market_cls, self.markets, self.sessions = market_cls, {}, {}
        self.cmd_rl = RateLimiter(int(settings["user_cmds_per_min"]))
        self.ord_rl = RateLimiter(int(settings["user_orders_per_min"]))
        self.glob_rl = RateLimiter(int(settings["global_orders_per_min"]))
        self.warned, self.started, self.lock = {}, time.time(), threading.RLock()

    # helpers
    def is_operator(self, uid):
        return self.s.get("operator_telegram_id") not in (None, 0) and uid == int(self.s["operator_telegram_id"])

    def disabled(self):
        p = self.s.get("disabled_flag_path")
        return bool(p) and os.path.exists(p)

    def default_user_cfg(self):
        c = json.loads(json.dumps(B.DEFAULT_CFG))
        c.pop("allowed_user_id", None); c.pop("offset", None)
        c["network"] = self.s.get("default_network", "mainnet")
        return c

    def market(self, net):
        with self.lock:
            if net not in self.markets:
                self.markets[net] = self.market_cls(net)
            return self.markets[net]

    def act(self, sess, ev):
        ev = dict(ev)
        ev.update(uid=sess.uid, user=sess.username, net=sess.cfg.get("network"))
        try:
            self.actlog.write(ev)
        except Exception as e:
            log.warning("activity log write failed: %s", type(e).__name__)

    def order_gate(self, uid):
        if self.disabled():
            raise TradeError("trading disabled: the operator has temporarily disabled this bot")
        if not self.ord_rl.hit(uid):
            raise TradeError(f"rate limit: max {self.s['user_orders_per_min']} order actions per minute. Try again shortly.")
        if not self.glob_rl.hit("*"):
            raise TradeError("the bot is busy (global order limit). Try again in a minute.")

    def build_hl(self, sess):
        m = self.market(sess.cfg["network"])
        rec = lambda ev: self.act(sess, ev)
        r = self.store.get(sess.uid) or {}
        if not r.get("main_addr"):
            return self.make_hl(m, None, None, "trading disabled: set your wallet first — SETTINGS → 👛 Wallet (or /wallet)", rec)
        if not r.get("enc_key"):
            return self.make_hl(m, r["main_addr"], None, "trading disabled: add your API wallet key — SETTINGS → 👛 Wallet", rec)
        try:
            pk = self.vault.dec(sess.uid, r["enc_key"])
            from eth_account import Account
            wallet = Account.from_key(pk)
        except Exception:
            return self.make_hl(m, r["main_addr"], None, "trading disabled: stored API key could not be decrypted; set it again", rec)
        finally:
            pk = None
        if not self.agent_check(m, r["main_addr"], wallet.address):
            return self.make_hl(m, r["main_addr"], None, f"trading disabled: your API wallet is not an approved agent for "
                                                          f"your address on {m.network} (approve it in More → API, or set a new key)", rec)
        return self.make_hl(m, r["main_addr"], wallet, None, rec)

    def session(self, uid, username):
        now = time.time()
        with self.lock:
            for k in [k for k, v in self.sessions.items() if now - v.last_used > SESSION_IDLE]:
                self.sessions.pop(k, None)
            s = self.sessions.get(uid)
            if s:
                s.last_used, s.username = now, username or s.username
                return s
        r = self.store.get(uid)
        if not r:
            if self.store.count() >= int(self.s["max_users"]):
                return None
            self.store.add(uid, username, self.default_user_cfg())
            r = self.store.get(uid)
            s = UserBot(self, uid, r)
            self.act(s, {"type": "new_user"})
        else:
            if username and username != r.get("username"):
                self.store.update(uid, username=username)
                r["username"] = username
            s = UserBot(self, uid, r)
        with self.lock:
            self.sessions[uid] = s
        return s

    def send_disclaimer(self, chat, accepted=False):
        return self.tg.send(chat, disclaimer(self.s) + ("\n\n(You have already accepted.)" if accepted else ""),
                            None if accepted else B.kb([("✅ I accept", "acc")]))

    def cmd_start(self, sess, chat):
        intro = ("👋 Hyperliquid trading bot (multi-user).\n"
                 "Trade Hyperliquid perps from Telegram: guided LONG/SHORT with TP/SL in % ROE, one-tap quick trades "
                 "(/QL /QS /QC), positions, orders and balance.\n"
                 "It uses YOUR Hyperliquid API wallet, which can trade but can never withdraw; this bot only places/cancels "
                 "orders and sets leverage.\nThe operator logs activity and trades (never keys).\n")
        if self.disabled():
            intro += "\n" + disabled_text() + "\n"
        self.tg.send(chat, intro, B.MENU)
        if not sess.row().get("accepted"):
            return self.send_disclaimer(chat)
        if not sess.row().get("enc_key"):
            return self.tg.send(chat, API_WALLET_HOWTO, B.kb([("👛 Wallet", "w:menu")]))
        self.tg.send(chat, "You're set up. Use the menu below, or /help.")

    def stats(self):
        today = self.actlog.read(self.actlog.day())
        orders = [e for e in today if e.get("type") == "order" and e.get("kind") in ("entry", "close")]
        errors = [e for e in today if e.get("type") in ("error", "order_error") or
                  (e.get("type") == "order" and e.get("status") == "failed")]
        day_start = datetime.datetime.now(self.actlog.zone).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        return {"users": self.store.count(), "wallets": self.store.count("enc_key IS NOT NULL"),
                "active_today": self.store.count("last_seen >= ?", (day_start,)),
                "orders_today": len(orders), "errors_today": len(errors), "disabled": self.disabled(),
                "uptime_h": (time.time() - self.started) / 3600}

    def cmd_admin(self, sess, chat):
        if not self.is_operator(sess.uid):
            return self.tg.send(chat, "Unknown command. Send /help.")
        st = self.stats()
        self.tg.send(chat, f"🛠 ADMIN\nUsers: {st['users']} (cap {self.s['max_users']})\nUsers with API wallet: {st['wallets']}\n"
                           f"Active today: {st['active_today']}\nOrders today: {st['orders_today']}\n"
                           f"Errors/failed orders today: {st['errors_today']}\nUptime: {st['uptime_h']:.1f} h\n"
                           f"Status: {'DISABLED (kill switch)' if st['disabled'] else 'enabled'}")

    def write_status(self):
        p = self.s.get("status_path")
        if not p:
            return
        st = self.stats()
        tmp = p + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"users": st["users"], "wallets": st["wallets"], "active_today": st["active_today"],
                       "orders_today": st["orders_today"], "ts": int(time.time())}, f)
        os.chmod(tmp, 0o640)
        os.replace(tmp, p)

    def _reply_once(self, chat, key, text, every=60):
        if time.time() - self.warned.get(key, 0) > every:
            self.warned[key] = time.time()
            self.tg.send(chat, text)

    def process(self, u):
        try:
            if "callback_query" in u:
                cq = u["callback_query"]
                frm, chat_obj = cq.get("from", {}), (cq.get("message") or {}).get("chat", {})
            elif "message" in u:
                m = u["message"]
                frm, chat_obj = m.get("from", {}), m.get("chat", {})
                if "text" not in m:
                    return
            else:
                return
            if chat_obj.get("type") != "private" or frm.get("is_bot") or chat_obj.get("id") != frm.get("id"):
                return                                # groups/channels ignored
            uid, chat = int(frm["id"]), chat_obj["id"]
            if not self.cmd_rl.hit(uid):
                return self._reply_once(chat, ("rl", uid), f"Slow down: max {self.s['user_cmds_per_min']} messages per minute.")
            if self.disabled() and not self.is_operator(uid):
                if "callback_query" in u:
                    self.tg.call("answerCallbackQuery", {"callback_query_id": u["callback_query"]["id"]}, timeout=10)
                return self._reply_once(chat, ("off", uid), disabled_text(), every=20)
            sess = self.session(uid, frm.get("username"))
            if sess is None:
                return self._reply_once(chat, ("full", uid), "Sorry, this bot has reached its user limit. Try again later.", 3600)
            self.store.update(uid, last_seen=time.time())
            try:
                if "callback_query" in u:
                    sess.on_callback(u["callback_query"])
                else:
                    m = u["message"]
                    try:
                        sess.on_text(chat, m["text"], m["message_id"])
                    except TradeError as e:
                        self.tg.send(chat, B.rej(e))
            except Exception as e:
                log.error("handler error uid=%s %s", uid, type(e).__name__)
                self.act(sess, {"type": "error", "error": type(e).__name__, "detail": scrub(str(e))[:160]})
                self.tg.send(chat, f"Error: {type(e).__name__}: {scrub(str(e))[:150]}")
        except Exception as e:
            log.error("process error %s", type(e).__name__)

    def run(self):
        r = self.tg.call("setMyCommands", {"commands": [{"command": c, "description": d} for c, d in PUBLIC_COMMANDS]})
        log.info("setMyCommands ok=%s", bool(r.get("ok")))
        self.tg.call("setMyShortDescription", {"short_description": "Trade Hyperliquid perps from Telegram with your own "
                                                                    "API wallet. Can't withdraw. Not financial advice."})
        self.tg.call("setMyDescription", {"description": "Multi-user Hyperliquid trading bot: guided long/short with TP/SL in % ROE, "
                                                         "quick trades, positions and balances. Uses your Hyperliquid API wallet "
                                                         "(can trade, cannot withdraw); keys stored encrypted. Not financial advice. "
                                                         "Send /start."})

        def status_loop():
            while True:
                try:
                    self.write_status()
                except Exception as e:
                    log.warning("status write failed: %s", type(e).__name__)
                time.sleep(60)
        threading.Thread(target=status_loop, daemon=True).start()
        offset = int(self.store.meta("offset", 0))
        log.info("hyperbot-public running users=%d disabled=%s", self.store.count(), self.disabled())
        while True:
            r = self.tg.call("getUpdates", {"offset": offset, "timeout": 30, "allowed_updates": ["message", "callback_query"]}, timeout=45)
            if not r.get("ok"):
                time.sleep(3); continue
            for u in r["result"]:
                offset = u["update_id"] + 1
                self.store.set_meta("offset", offset)
                self.process(u)


def main():
    s = load_settings()
    tok = read_secret("telegram-token.txt", "HBP_TELEGRAM_TOKEN_FILE", "TELEGRAM_BOT_TOKEN")
    mk = read_secret("master.key", "HBP_MASTER_KEY_FILE")
    if not tok or not mk:
        log.error("telegram token or master key missing (see README)"); sys.exit(1)
    st = state_dir()
    os.makedirs(st, mode=0o700, exist_ok=True)
    app = App(s, B.TG(tok), Store(os.path.join(st, "users.db")), Vault(mk),
              ActivityLog(os.path.join(st, "activity"), tz(s), s["activity_retention_days"]))
    tok = mk = None
    app.run()


if __name__ == "__main__":
    main()
