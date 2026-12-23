# trade-relay

Broadcast the leader's Binance USD-M futures orders to a private Telegram group as one editable live trade card.

Friends read the card and place their own orders. This is a **signal broadcast**, not Binance copy trading, and the bot **never places, amends, or cancels orders** for anyone.

## What it is / is not

**Is**

- Watch a leader account with a **read-only** Binance API key
- Track working orders (new / amend / cancel), fills and position changes, reduce-only close limits, and TP/SL (including algo / conditional orders)
- Keep one editable Telegram card per trade, with separate notifications for confirmed additions and the final close
- After 已撤单 or 已平仓, the next trade on the same symbol and side starts a new Telegram message

**Is not**

- One-click copy trading, or any kind of order placement on follower accounts
- A trading strategy, signal service, or chart/indicator bot
- A replacement for AlertBot (this repo is separate)

## Read-only key warning

Create a **dedicated** Binance API key for this bot:

- Enable reading. Do **not** enable withdrawals.
- If Binance requires a futures permission for the user-data stream, still never grant this project the right to trade — this code has no trading, cancel, transfer, or withdrawal endpoints.
- Restrict the key to trusted IPs when you can.
- Put the key, the Telegram bot token, the group chat id, and the control user id in a local `.env` only.

**Secrets must never be committed.** `.env` is gitignored. Only `.env.example` (placeholders, no real values) belongs in git.

## How it works

1. On start and reconnect the bot opens the USD-M user stream and takes a **silent** REST snapshot. Live positions and working entries form the baseline. Old message links for inactive trades are detached locally. Group history is left intact.
2. The bot follows `ORDER_TRADE_UPDATE`, `ACCOUNT_UPDATE` and `ALGO_UPDATE`. Stopping the service drops the local websocket and leaves the account listenKey in place.
3. A working entry limit creates 开单. Price changes, fills, reductions and changes to working exits update the same card (α). A leftover TP/SL or reduce-only order by itself cannot start a trade. Duplicate and stale events are ignored.
4. A confirmed same-direction size increase updates α with 已加仓, the increase, total size and new average entry. A separate short message alerts the group. If α itself has to be sent as a new message, it serves as the alert. Each distinct confirmed increase counts separately, including partial fills. If the position event is missing after a same-direction fill, a read-only position check runs after one second. Cumulative order fills are never summed into the live size.
5. A full close updates α and sends one close notice (β). A late fill from the same transaction can edit the close price and realized PnL in place. Finished trades are excluded from manual resends. Message ids, last status, open time and pause state persist in the local state file.
6. The authorized user can privately send `/stop` to pause broadcasts without disconnecting. `/update` resumes broadcasts and requests a fresh snapshot. It sends one new group card for the latest live position or pending entry, even when already running. If there is no live trade or the snapshot fails, only the private chat gets a reply. No paused or closed operations are replayed.

## Setup

Python 3.10 or newer.

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# edit .env with the read-only Binance key, Telegram bot token, group chat id, and control user id
```

Add the Telegram bot to the private group, then run:

```bash
python -m trade_relay
```

If required env vars are missing, the process exits with a short message and does nothing else.

A sample systemd unit is in `systemd/trade-relay.service` (uses `EnvironmentFile=`; no secrets in the unit file).

## Tests

The offline suite covers event ordering and replay, REST reconciliation, card rendering, Telegram routing and private control commands. Binance and Telegram calls are simulated.

```bash
pytest
```
