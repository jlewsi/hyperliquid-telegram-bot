#!/usr/bin/env python3
"""Optional daily recap of the public bot for the operator (run once a day, e.g. by a systemd timer).

Reads yesterday's activity log (operator timezone) and sends a summary to `recap_chat_id` using the
Telegram bot token in credential `recap-telegram-token.txt` (or HBP_RECAP_TOKEN_FILE). Sends nothing
when there was no activity. Never reads or prints keys."""
import datetime, json, os, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import requests
import hyperbot_public as P

INFO_URLS = {"mainnet": "https://api.hyperliquid.xyz/info", "testnet": "https://api.hyperliquid-testnet.xyz/info"}


def who(ev, names):
    u = ev.get("user") or names.get(ev.get("uid"))
    return f"@{u}" if u else f"id {ev.get('uid')}"


def num(x, d=6):
    try:
        return f"{float(x):,.{d}g}"
    except (TypeError, ValueError):
        return str(x)


def closed_fills(rows, day_start, day_end, nets_by_uid, post=None):
    """Realized PnL fills (closedPnl != 0) for users who used the bot that day. Public info, no keys."""
    post = post or (lambda url, body: requests.post(url, json=body, timeout=15).json())
    out = []
    for r in rows:
        if r["uid"] not in nets_by_uid or not r.get("main_addr"):
            continue
        for net in sorted(nets_by_uid[r["uid"]]):
            try:
                fills = post(INFO_URLS[net], {"type": "userFillsByTime", "user": r["main_addr"],
                                              "startTime": int(day_start * 1000), "endTime": int(day_end * 1000)}) or []
            except Exception:
                continue
            for f in fills:
                pnl = float(f.get("closedPnl") or 0)
                if pnl != 0:
                    out.append({"uid": r["uid"], "user": r.get("username"), "t": f.get("time", 0) / 1000, "coin": f.get("coin"),
                                "dir": f.get("dir"), "px": f.get("px"), "sz": f.get("sz"), "pnl": pnl,
                                "fee": float(f.get("fee") or 0), "net": net})
    return sorted(out, key=lambda x: x["t"])


def build(settings, actlog, store, day=None, post=None, now=None):
    zone = actlog.zone
    now = now or time.time()
    if day is None:
        day = (datetime.datetime.fromtimestamp(now, zone).date() - datetime.timedelta(days=1)).isoformat()
    evs = actlog.read(day)
    if not evs:
        return day, None
    d0 = datetime.datetime.combine(datetime.date.fromisoformat(day), datetime.time(0), zone).timestamp()
    d1 = d0 + 86400
    rows = store.all_rows()
    names = {r["uid"]: r.get("username") for r in rows}
    hm = lambda ts: datetime.datetime.fromtimestamp(ts, zone).strftime("%H:%M")
    zl = datetime.datetime.fromtimestamp(d0, zone).strftime("%Z")
    active = {e["uid"] for e in evs if e.get("uid")}
    new = [e for e in evs if e.get("type") == "new_user"]
    lines = [f"📊 Public bot recap — {day} ({zl})",
             f"Active users: {len(active)} · New users: {len(new)} · Total users: {store.count()}"]
    if new:
        lines.append("New: " + ", ".join(who(e, names) for e in new))
    orders = [e for e in evs if e.get("type") == "order"]
    trades, used = [], set()
    for i, e in enumerate(orders):
        if e.get("kind") not in ("entry", "close") or e.get("status") != "filled":
            continue
        side = ("LONG" if e["side"] == "buy" else "SHORT") if e["kind"] == "entry" else ("CLOSE " + ("short" if e["side"] == "buy" else "long"))
        notional = float(e.get("filled") or 0) * float(e.get("avg") or 0)
        lev = e.get("lev")
        s = f"{hm(e['ts'])} {who(e, names)} {e['coin']} {side}"
        if e["kind"] == "entry":
            s += f" margin ${notional / lev:,.2f} {lev}x" if lev else f" ${notional:,.2f} notional"
        s += f" fill {num(e.get('avg'))} (size {e.get('filled')})"
        if e["kind"] == "entry":
            tpsl = []
            for j, t in enumerate(orders):
                if j > i and t.get("uid") == e.get("uid") and t.get("coin") == e["coin"] and t.get("kind") in ("tp", "sl") \
                        and 0 <= t["ts"] - e["ts"] < 30 and j not in used:
                    used.add(j)
                    tpsl.append(f"{t['kind'].upper()} {num(t.get('trigger'))}" + ("" if t.get("status") != "failed" else " FAILED"))
            s += " · " + (", ".join(tpsl) if tpsl else "no TP/SL")
        if e.get("net") == "testnet":
            s += " [testnet]"
        trades.append(s)
    lines.append(f"\nTrades ({len(trades)}):")
    lines += trades or ["none"]
    nets = {}
    for e in orders:
        nets.setdefault(e.get("uid"), set()).add(e.get("net") or "mainnet")
    fills = closed_fills(rows, d0, d1, nets, post)
    if fills:
        lines.append(f"\nClosed / realized PnL ({len(fills)} fills, incl. exchange-side TP/SL):")
        for f in fills:
            lines.append(f"{hm(f['t'])} {who(f, names)} {f['coin']} {f.get('dir') or ''} {f['sz']} @ {num(f['px'])} "
                         f"PnL ${f['pnl']:+,.2f} (fee ${f['fee']:.2f})" + (" [testnet]" if f["net"] == "testnet" else ""))
        lines.append(f"Total realized: ${sum(f['pnl'] for f in fills):+,.2f}")
    fails = [e for e in evs if e.get("type") == "order" and e.get("status") == "failed"]
    errs = [e for e in evs if e.get("type") in ("error", "order_error")]
    lines.append(f"\nFailed orders: {len(fails)} · Errors: {len(errs)}")
    for e in fails[:30]:
        lines.append(f"{hm(e['ts'])} {who(e, names)} {e.get('coin')} {e.get('kind')}: {e.get('error', '')[:120]}")
    for e in errs[:30]:
        lines.append(f"{hm(e['ts'])} {who(e, names)} {e.get('error')}: {e.get('detail', '')[:120]}")
    return day, P.scrub("\n".join(lines))


def main():
    s = P.load_settings()
    chat = s.get("recap_chat_id") or s.get("operator_telegram_id")
    tok = P.read_secret("recap-telegram-token.txt", "HBP_RECAP_TOKEN_FILE") or P.read_secret("telegram-token.txt", "HBP_TELEGRAM_TOKEN_FILE")
    if not chat or not tok:
        print("recap: no recap_chat_id/operator id or token configured; nothing to do"); return
    st = P.state_dir()
    actlog = P.ActivityLog(os.path.join(st, "activity"), P.tz(s), s["activity_retention_days"])
    actlog.prune()
    store = P.Store(os.path.join(st, "users.db"))
    day, text = build(s, actlog, store)
    if text is None:
        print(f"recap: no activity on {day}; skipped"); return
    tg = P.B.TG(tok)
    tok = None
    sent = 0
    for part in P.chunks(text):
        if tg.send(int(chat), part):
            sent += 1
    print(f"recap: {day} sent {sent} message(s)")
    if not sent:
        sys.exit(1)


if __name__ == "__main__":
    main()
