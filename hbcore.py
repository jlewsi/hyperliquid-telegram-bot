"""Pure trading math (no network, no secrets). Unit-tested."""
import math

HARD_SLIP_PCT = 5.0          # absolute slippage ceiling, cannot be overridden
HARD_MAX_MARGIN = 1000.0     # sanity ceiling for /setmax
MIN_ORDER_USD = 10.0         # Hyperliquid minimum order value
DEFAULT_TAKER = 0.00045      # fallback taker fee rate
DEFAULT_SL_PCT = 2.0         # default SL price move %, or half way to liq if closer
TP1_R, TP2_R = 1.5, 3.0      # default TPs as multiples of SL distance
DEFAULT_PARTIAL = 50.0       # % of size closed at TP1
# ROE change (2026-12-09): every TP/SL "%" is ROE = % gain/loss on margin.
# price move % = ROE % / leverage.  Price values (e.g. tp=105000) stay prices.
FEE_PER_SIDE = 0.000432      # taker fee per side (0.0432%) used for the TP fee warning
ROE_PRESETS = (10, 25, 50, 100)


class TradeError(Exception):
    pass


def round_sz_down(sz, sz_dec):
    f = 10 ** sz_dec
    return math.floor(sz * f + 1e-9) / f


def round_px(px, sz_dec):
    """Perp price rule: <=5 significant figures and <= 6-szDecimals decimals."""
    if px <= 0:
        raise TradeError("price must be positive")
    if px >= 100000 and abs(px - round(px)) < 1e-9:
        return float(round(px))
    return round(float(f"{px:.5g}"), 6 - sz_dec)


def lev_cap(symbol, caps, asset_max):
    c = caps.get(symbol, caps.get("default", 10))
    return int(min(c, asset_max))


def liq_price(entry, sz, side, margin, max_lev):
    """Estimated isolated liquidation price. side=+1 long, -1 short."""
    l = 1.0 / (2 * max_lev)                 # maintenance margin rate
    notional = entry * sz
    margin_avail = margin - notional * l
    return entry - side * margin_avail / sz / (1 - l * side)


def parse_level(tok, entry):
    """'2%' -> ROE pct (returned as ('pct', 2.0)); '98000' -> ('px', 98000)."""
    tok = tok.strip()
    try:
        if tok.endswith("%"):
            v = float(tok[:-1])
            if v <= 0:
                raise ValueError
            return ("pct", v)
        v = float(tok)
        if v <= 0:
            raise ValueError
        return ("px", v)
    except ValueError:
        raise TradeError(f"bad level '{tok}' (use a price like 98000 or a move like 2%)")


def parse_trade_args(args):
    """args after the command: SYM MARGIN LEVx [tp=a[,b]] [sl=x] [partial=N] [slip=N]"""
    if len(args) < 3:
        raise TradeError("usage: /long BTC 20 10x  (symbol, $ margin, leverage)")
    sym = args[0].upper()
    try:
        margin = float(args[1].lstrip("$"))
    except ValueError:
        raise TradeError("margin must be a number of dollars, e.g. 20")
    levs = args[2].lower().rstrip("x")
    try:
        lev = int(levs)
    except ValueError:
        raise TradeError("leverage must be a whole number like 10x")
    opts = {}
    for a in args[3:]:
        if "=" not in a:
            raise TradeError(f"unknown argument '{a}' (expected tp=, sl=, partial=, slip=)")
        k, v = a.split("=", 1)
        k = k.lower()
        if k not in ("tp", "sl", "partial", "slip"):
            raise TradeError(f"unknown option '{k}'")
        opts[k] = v
    if margin <= 0:
        raise TradeError("margin must be > 0")
    if lev < 1:
        raise TradeError("leverage must be >= 1")
    return sym, margin, lev, opts


def roe_to_price_pct(roe_pct, lev):
    """ROE % (on margin) -> coin price move %."""
    return float(roe_pct) / float(lev)


def price_pct_to_roe(price_pct, lev):
    return float(price_pct) * float(lev)


def roe_at(px, entry, side, lev):
    """ROE % of an exit price px relative to entry (positive = profit direction)."""
    return side * (px / entry - 1) * 100 * lev


def liq_roe(entry, side, lev, max_lev):
    """Liquidation distance in ROE % for isolated margin at this leverage (positive number)."""
    liq = liq_price(entry, 1.0, side, entry / lev, max_lev)
    return abs(entry - liq) / entry * 100 * lev


def round_trip_fee_roe(lev, fee_per_side=FEE_PER_SIDE):
    """Open + close taker fees in ROE % terms: fee/side x 2 x leverage."""
    return fee_per_side * 100 * 2 * lev


def sl_preset_ok(roe_pct, entry, side, lev, max_lev):
    """False if an SL preset is at or beyond liquidation for this leverage."""
    return roe_pct < liq_roe(entry, side, lev, max_lev) - 1e-9


def _lvl_to_px(kind_val, entry, side, is_tp, lev=1):
    kind, v = kind_val
    if kind == "px":
        return v
    move = roe_to_price_pct(v, lev) / 100.0
    up = (side == 1) == is_tp
    return entry * (1 + move) if up else entry * (1 - move)


def plan_open(sym, side, margin, lev, opts, asset, mark, cfg, taker=DEFAULT_TAKER):
    """asset: dict(szDecimals, maxLeverage). cfg: max_margin, lev_caps, slip_pct.
    Returns a plan dict or raises TradeError with the reason."""
    sz_dec = int(asset["szDecimals"])
    amax = int(asset["maxLeverage"])
    if margin > cfg["max_margin"]:
        raise TradeError(f"margin ${margin:g} is over your max ${cfg['max_margin']:g} per trade (/setmax to change)")
    cap = lev_cap(sym, cfg["lev_caps"], amax)
    if lev > cap:
        why = f"asset max {amax}x" if cap == amax else f"your cap for {sym} (/setlev to change)"
        raise TradeError(f"leverage {lev}x is over {cap}x ({why})")
    slip = float(opts["slip"]) if "slip" in opts else cfg["slip_pct"]
    if not (0 < slip <= HARD_SLIP_PCT):
        raise TradeError(f"slippage must be > 0 and <= {HARD_SLIP_PCT}% (hard cap)")
    sz = round_sz_down(margin * lev / mark, sz_dec)
    notional = sz * mark
    if sz <= 0 or notional < MIN_ORDER_USD:
        raise TradeError(f"position ${notional:.2f} is under the ${MIN_ORDER_USD:g} minimum; raise margin or leverage")
    used_margin = notional / lev
    limit_px = round_px(mark * (1 + side * slip / 100), sz_dec)
    liq = liq_price(mark, sz, side, used_margin, amax)
    # stop loss ("none" = no SL)
    sl_none = str(opts.get("sl", "")).lower() == "none"
    if sl_none:
        sl = None
    else:
        if "sl" in opts:
            sl = _lvl_to_px(parse_level(opts["sl"], mark), mark, side, False, lev)
        else:
            dist = min(DEFAULT_SL_PCT / 100 * mark, abs(mark - liq) / 2)
            sl = mark - side * dist
        sl = round_px(sl, sz_dec)
        if side * (sl - mark) >= 0:
            raise TradeError("SL must be below entry for a long / above entry for a short")
        if side * (sl - liq) <= 0:
            raise TradeError(f"SL {sl:g} ({abs(sl / mark - 1) * 100 * lev:.1f}% ROE) is at or beyond the estimated "
                             f"liquidation price {liq:.6g} ({liq_roe(mark, side, lev, amax):.1f}% ROE at {lev}x)")
    # take profits ("none" = no TP)
    dist = abs(mark - sl) if sl is not None else min(DEFAULT_SL_PCT / 100 * mark, abs(mark - liq) / 2)
    partial = float(opts.get("partial", DEFAULT_PARTIAL))
    if not (0 <= partial <= 100):
        raise TradeError("partial must be 0-100 (% closed at the first TP)")
    if str(opts.get("tp", "")).lower() == "none":
        tps = []
    elif "tp" in opts:
        parts = [p for p in opts["tp"].split(",") if p]
        if not 1 <= len(parts) <= 2:
            raise TradeError("tp takes one or two levels, e.g. tp=2%,4% or tp=105000")
        tps = [_lvl_to_px(parse_level(p, mark), mark, side, True, lev) for p in parts]
    else:
        tps = [mark + side * dist * TP1_R, mark + side * dist * TP2_R]
    tps = [round_px(t, sz_dec) for t in tps]
    for t in tps:
        if side * (t - mark) <= 0:
            raise TradeError("TP must be above entry for a long / below entry for a short")
    if len(tps) == 2 and side * (tps[1] - tps[0]) < 0:
        tps = [tps[1], tps[0]]
    tp_legs, note = split_tps(sz, sz_dec, tps, partial) if tps else ([], "no TP")
    fee_open = notional * taker
    fee_exit = notional * taker
    warnings = []
    fee_rt = round_trip_fee_roe(lev)
    for i, t in enumerate(tps):
        troe = roe_at(t, mark, side, lev)
        if troe < fee_rt:
            lab = f"TP{i + 1}" if len(tps) > 1 else "TP"
            warnings.append(f"⚠️ {lab} +{troe:.2f}% ROE is below round-trip fees (about {fee_rt:.2f}% ROE at {lev}x); "
                            "a TP hit there would still lose money after fees.")
    return dict(sym=sym, warnings=warnings, side=side, margin=used_margin, lev=lev, sz=sz, sz_dec=sz_dec,
                notional=notional, mark=mark, limit_px=limit_px, slip=slip, liq=liq,
                sl=sl, tp_legs=tp_legs, tp_note=note, fee_open=fee_open, fee_exit=fee_exit,
                taker=taker, max_lev=amax)


def split_tps(sz, sz_dec, tps, partial):
    """Return ([(px, sz), ...], note). Falls back to a single TP if a leg < $10."""
    if len(tps) == 1 or partial in (0, 100):
        px = tps[0] if (len(tps) == 1 or partial == 100) else tps[-1]
        return [(px, sz)], ("single TP" if len(tps) == 1 else f"partial={partial:g}: single TP")
    s1 = round_sz_down(sz * partial / 100, sz_dec)
    s2 = round(sz - s1, sz_dec)
    if s1 <= 0 or s2 <= 0 or s1 * tps[0] < MIN_ORDER_USD or s2 * tps[1] < MIN_ORDER_USD:
        return [(tps[1], sz)], "TP halves would be under $10 each, so one TP for the full size at the final level"
    return [(tps[0], s1), (tps[1], s2)], ""


def trigger_limit(px, is_buy, sz_dec, slip_pct=HARD_SLIP_PCT):
    """Worst acceptable fill for a market trigger order."""
    return round_px(px * (1 + slip_pct / 100) if is_buy else px * (1 - slip_pct / 100), sz_dec)


# ---------------- quick trades / buttons ----------------
import re as _re
LEV_BUTTONS = (1, 3, 5, 10, 20, 40)
_QRE = _re.compile(r"^/(ql|qs)(?:@\w+)?\s+([A-Za-z0-9]+)\s+\$?\s*([0-9]*\.?[0-9]+)\s*\$?\s*$", _re.I)


def parse_quick(text):
    """'/ql btc 2$' -> (1, 'BTC', 2.0); '/QS ETH $2' -> (-1, 'ETH', 2.0)."""
    m = _QRE.match(text.strip())
    if not m:
        raise TradeError("usage: /QL BTC 20  or  /QS ETH $15  (coin, $ margin)")
    amt = float(m.group(3))
    if amt <= 0:
        raise TradeError("amount must be > 0")
    return (1 if m.group(1).lower() == "ql" else -1), m.group(2).upper(), amt


def parse_amount(text):
    t = text.strip().replace("$", "").replace(",", "").strip()
    try:
        v = float(t)
    except ValueError:
        raise TradeError(f"'{text}' is not an amount; type a number like 20")
    if v <= 0:
        raise TradeError("amount must be > 0")
    return v


def lev_buttons(symbol, caps, asset_max):
    cap = lev_cap(symbol, caps, asset_max)
    return [b for b in LEV_BUTTONS if b <= cap]


def default_lev(symbol, cfg, asset_max):
    d = cfg.get("default_lev", {})
    return max(1, min(int(d.get(symbol, d.get("default", 10))), lev_cap(symbol, cfg["lev_caps"], asset_max)))


def quick_lev(symbol, cfg, asset_max):
    if cfg.get("quick_lev_source", "default") == "cap":
        return lev_cap(symbol, cfg["lev_caps"], asset_max)
    return default_lev(symbol, cfg, asset_max)


def quick_tp_px(avg_px, side, roe_pct, sz_dec, lev):
    """Single TP at roe_pct % ROE from the fill price (price move % = ROE % / leverage)."""
    if not (0 < roe_pct):
        raise TradeError("quick TP % ROE must be > 0")
    pct = roe_to_price_pct(roe_pct, lev)
    if pct >= 100 and side == -1:
        raise TradeError("quick TP would be at or below price 0")
    return round_px(avg_px * (1 + side * pct / 100), sz_dec)


def plan_quick(sym, side, margin, asset, mark, cfg, taker=DEFAULT_TAKER):
    sz_dec = int(asset["szDecimals"])
    if margin > cfg["max_margin"]:
        raise TradeError(f"${margin:g} is over your max ${cfg['max_margin']:g} per trade (Settings to change)")
    lev = quick_lev(sym, cfg, int(asset["maxLeverage"]))
    slip = cfg["slip_pct"]
    if not (0 < slip <= HARD_SLIP_PCT):
        raise TradeError("bad slippage setting")
    sz = round_sz_down(margin * lev / mark, sz_dec)
    notional = sz * mark
    if sz <= 0 or notional < MIN_ORDER_USD:
        raise TradeError(f"${margin:g} x {lev}x = ${margin * lev:.2f} position, under the ${MIN_ORDER_USD:g} minimum order value")
    return dict(sym=sym, side=side, lev=lev, sz=sz, sz_dec=sz_dec, notional=notional, mark=mark,
                margin=notional / lev, limit_px=round_px(mark * (1 + side * slip / 100), sz_dec), slip=slip,
                fee_open=notional * taker, max_lev=int(asset["maxLeverage"]),
                liq=liq_price(mark, sz, side, notional / lev, int(asset["maxLeverage"])))


def check_balance(available, margin, fee, mode="standard"):
    need = margin + fee
    if available + 1e-9 < need:
        if mode in ("unified", "portfolio"):
            raise TradeError(f"not enough available to trade ({mode}): ${available:.2f} (this trade needs ${need:.2f})")
        raise TradeError(f"insufficient perps balance: need ${need:.2f}, available ${available:.2f}. "
                         "Move USDC from spot to perps in the Hyperliquid app first.")


def mode_name(abstraction):
    """userAbstraction result -> 'unified' | 'portfolio' | 'standard'."""
    a = str(abstraction or "").lower()
    if a == "unifiedaccount":
        return "unified"
    if a == "portfoliomargin":
        return "portfolio"
    return "standard"
