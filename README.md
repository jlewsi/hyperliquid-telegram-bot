# Hyperliquid Telegram Trading Bot (self-hosted, multi-user)

A Telegram bot for trading [Hyperliquid](https://hyperliquid.xyz) perpetuals. Run it on **your own server with your
own Telegram bot token**. Each Telegram user who starts your bot gets their own settings and connects their own
Hyperliquid **API wallet** (an agent key that can trade but can never withdraw).

> **Not financial advice.** Leveraged trading can lose your entire margin very quickly. This software is provided
> "as is", without warranty of any kind (see [LICENSE](LICENSE)). You and your users are solely responsible for every
> trade. Test on testnet first.

## Features

- Button menu: LONG, SHORT, POSITIONS, ORDERS, CLOSE, BALANCE, SETTINGS.
- Guided trade flow: coin → $ margin → leverage → TP % → SL % → summary (size, entry, est. liquidation, fees,
  slippage) → Confirm. Back/Cancel at every step.
- TP/SL in **% ROE** (gain/loss on margin; price move % = ROE % ÷ leverage). SL presets at or beyond liquidation are
  hidden and typed ones are rejected; TPs below round-trip fees get a warning. Price targets also accepted.
- Quick commands with no confirmation: `/QL BTC 20`, `/QS ETH 15` (default leverage, one TP at the quick-TP % ROE),
  `/QC` (tap a position to close it at market).
- `/long`, `/short`, `/close`, `/cancel` with a 60-second single-use confirm screen.
- Isolated margin only; IOC limit orders at mark ± slippage (hard cap 5%); reduce-only market triggers for TP/SL;
  client order IDs so a tap can never execute twice; 3-second duplicate guard for quick orders.
- Unified / portfolio / standard account modes (uses Hyperliquid's "Available to trade").
- Per-user settings: max margin per trade (default $50, ceiling $1000), default and capped leverage per coin,
  default TP/SL, slippage, quick TP, network (mainnet by default; trading only after a wallet is set up; testnet optional).
- Wallet screen: set main address, set / view (masked) / replace / delete API key.
- Disclaimer that each user must accept before adding a wallet.
- Abuse protection: private chats only, user cap, per-user command and order rate limits, global order rate limit.
- Optional operator features (all off unless configured): `/admin` stats, a kill switch flag file, a status file,
  and a daily recap message.

## Security model

- **No withdrawals or transfers, ever.** The Hyperliquid SDK exchange client is wrapped: only `order`, `cancel` and
  `updateLeverage` actions can be signed or posted (`guard_exchange` in `hyperbot_public.py`). Withdraw, transfer,
  `approveAgent`, vault and sub-account actions raise before anything is signed. On top of that, users only give the
  bot an **API wallet**, which Hyperliquid itself does not allow to withdraw.
- **Agent-role check.** When a user pastes a key, the bot derives its address and accepts it only if Hyperliquid
  reports it as an approved agent of the user's main address on the selected network (`userRole`, falling back to
  `extraAgents`). A key whose address equals the main address (i.e. a main wallet key) is rejected and the user is
  told to treat it as exposed. The check runs again whenever a session is built, so revoked agents stop trading.
- **Key messages are deleted.** The Telegram message containing a key is deleted immediately (the bot confirms the
  delete and warns the user if it failed). Any message that looks like a private key is deleted even outside the
  set-key step, and is not stored.
- **Encrypted at rest.** Keys are encrypted with AES-256-GCM using a per-install master key; ciphertexts are bound to
  the Telegram user id. The SQLite DB is mode 600 with `secure_delete` on; deleting a key also runs `VACUUM`.
- **No secrets in logs.** Log output and the activity log pass through a scrubber that redacts 64-hex keys and bot
  tokens; keys are never logged and are not included in error messages.
- **Sandboxed service.** The sample systemd unit runs as an unprivileged user with `ProtectSystem=strict`, no
  capabilities, a syscall filter, and secrets delivered via `LoadCredential` (never in env vars or on the command line).
- **Long polling only**: no inbound port.

What the operator *can* still do: whoever controls the server and the master key can decrypt users' API keys and
place trades with them (not withdrawals). Tell your users that, and only run it for people who trust you.

## 1. Create your Telegram bot

1. In Telegram, open [@BotFather](https://t.me/BotFather) → `/newbot`, choose a name and a username.
2. Copy the token it gives you. Keep it secret.
3. Optional: `/setprivacy` → Enable (the bot ignores groups anyway).

The bot sets its own command list and description at startup.

## 2. How users create a Hyperliquid API wallet

1. Open app.hyperliquid.xyz and connect the main wallet.
2. **More → API**.
3. Name it, click **Generate**, then **Authorize API Wallet** and sign (choose a validity period).
4. Copy the private key shown — it is shown only once.
5. In the bot: `/start` → accept the disclaimer → **SETTINGS → 👛 Wallet** → *Set main address* (the normal
   wallet address) → *Set API key* (paste the API wallet key). The message is deleted and the key is verified.

Users can revoke the API wallet any time in **More → API**. Testnet API wallets are created the same way on the
testnet app and only work on testnet.

## 3. Self-hosting

Requirements: Linux, Python 3.10+.

```bash
sudo useradd --system --no-create-home --shell /usr/sbin/nologin hyperbot-public
sudo install -d -m 755 /opt/hyperbot-public
sudo cp *.py requirements.txt /opt/hyperbot-public/
sudo python3 -m venv /opt/hyperbot-public/venv
sudo /opt/hyperbot-public/venv/bin/pip install -r /opt/hyperbot-public/requirements.txt

# secrets + config: root-only, read by systemd and handed to the service via LoadCredential
sudo install -d -m 700 /etc/hyperbot-public
sudo sh -c 'umask 077; cat > /etc/hyperbot-public/telegram-token.txt'      # paste the BotFather token, then Ctrl-D
sudo sh -c 'umask 077; /opt/hyperbot-public/venv/bin/python -c "import os,base64;print(base64.urlsafe_b64encode(os.urandom(32)).decode())" > /etc/hyperbot-public/master.key'
sudo install -m 600 config.example.json /etc/hyperbot-public/config.json   # then edit it

# optional kill-switch/status dir (only if you set disabled_flag_path / status_path)
sudo groupadd --system hbpubctl && sudo usermod -aG hbpubctl hyperbot-public
sudo install -d -o hyperbot-public -g hbpubctl -m 2770 /var/lib/hyperbot-public-ctl

sudo cp deploy/hyperbot-public.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now hyperbot-public
journalctl -u hyperbot-public -f
```

**Back up `/etc/hyperbot-public/master.key`** somewhere safe: without it, stored keys can't be decrypted (users
would have to add them again). Never commit it.

If you don't use the kill-switch dir, remove the `SupplementaryGroups=` and `ReadWritePaths=` lines from the unit.

### Without systemd (env vars)

```bash
export HBP_TELEGRAM_TOKEN_FILE=/path/to/telegram-token.txt   # or TELEGRAM_BOT_TOKEN=... (less safe)
export HBP_MASTER_KEY_FILE=/path/to/master.key
export HBP_CONFIG=/path/to/config.json
export HBP_STATE_DIR=/path/to/state                          # users.db + activity logs
python hyperbot_public.py
```

Config values can also be set with env vars: `OPERATOR_TELEGRAM_ID`, `HBP_MAX_USERS`, `HBP_DISABLED_FLAG`,
`HBP_STATUS_PATH`, `HBP_TIMEZONE`, `HBP_DEFAULT_NETWORK`, `HBP_OPERATOR_NAME`, `HBP_RECAP_CHAT_ID`.

### Configuration (`config.json`)

| key | meaning |
|---|---|
| `operator_telegram_id` | Your numeric Telegram user id: enables `/admin` (counts only — never keys or addresses). `null` = no admin. |
| `operator_name` | Shown in the disclaimer ("stored encrypted on NAME's server"). |
| `max_users` | User cap. |
| `user_cmds_per_min`, `user_orders_per_min`, `global_orders_per_min` | Rate limits. |
| `default_network`, `allow_testnet` | New users' network and whether `/network testnet` is allowed. |
| `disabled_flag_path` | Kill switch: while this file exists, everyone gets "temporarily disabled" and no orders are placed (existing positions and exchange-side TP/SL are untouched). `touch` it to turn the bot off, `rm` it to turn it back on. |
| `status_path` | Optional JSON file with user/wallet counts, refreshed every minute (for an external operator tool). |
| `activity_retention_days` | Days of activity logs to keep (`<state>/activity/YYYY-MM-DD.jsonl`, mode 600, never keys). |
| `timezone` | IANA zone for log days and the recap. |
| `recap_chat_id` | Where `recap.py` sends the daily recap (defaults to `operator_telegram_id`). |

### Optional daily recap

`recap.py` summarizes the previous day (active/new/total users, every trade with time, user, coin, side, margin,
leverage, fill, TP/SL, realized PnL from Hyperliquid fills, failed orders and errors) and sends it to
`recap_chat_id`. It sends nothing on days with no activity. Put the token of the bot that should send it in
`/etc/hyperbot-public/recap-telegram-token.txt` (it can be the same token or a separate private bot), then:

```bash
sudo cp deploy/hyperbot-public-recap.service deploy/hyperbot-public-recap.timer /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now hyperbot-public-recap.timer
```

Users are told in `/start` and the disclaimer that the operator logs activity and trades.

## Tests

```bash
pip install -r requirements.txt
python -m unittest test_public test_flows      # offline stubs: no network, no orders
python -m unittest test_hbcore                 # trading math; reads public testnet market data
```

`test_public.py` covers multi-user isolation, encryption round trip, main-key rejection, agent validation, key
message deletion, rate limits, admin gating, the kill switch, and the no-withdraw wrapper. Test keys are generated
at runtime.

## Files

- `hyperbot_public.py` — multi-user bot: users DB, encryption, wallet flow, rate limits, admin, kill switch.
- `hbbase.py` — the single-user trading engine (menus, guided flow, quick trades) that each user session extends.
- `hbcore.py` — pure trading math (sizing, rounding, liquidation, ROE).
- `recap.py` — optional daily recap.
- `deploy/` — sample systemd units.

## License

MIT © 2026 J Lewis
