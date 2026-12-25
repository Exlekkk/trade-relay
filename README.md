# trade-relay

Broadcast the leader's Binance USD-M futures orders to a private Telegram group as one editable live trade card.

Friends read the card and place their own orders. This is a **signal broadcast**, not Binance copy trading, and the bot **never places, amends, or cancels orders** for anyone.

## What it is / is not

**Is**

- Watch a leader account with a **read-only** Binance API key
- Track working orders (new / amend / cancel), fills and position changes, reduce-only close limits, and TP/SL (including algo / conditional orders)
- Keep additions on one editable Telegram card per trade, with a separate notification for the final close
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
4. A confirmed same-direction increase edits α in place. No separate addition messages are sent. A missing card is created once. The main card shows current size and average entry, with BTC average entries displayed to two decimals. Calculations keep the original precision. Each confirmed size increase counts once, including partial fills. After multiple additions, α lists the total added, count, and up to ten recent timestamps and quantities. This history stays on α through reductions and the final close. β remains a separate close summary. Only live addition history is cached in the local state file. After restart, restoration requires a matching symbol, position side, signed size and exchange update timestamp. If the position event is missing after a same-direction fill, a read-only position check runs after one second. Cumulative order fills are never summed into the live size.
5. A full close updates α and sends one close notice (β). The close cards use verified account history for the total closed quantity, weighted average prices and net PnL. Finished trades are excluded from manual resends. Message ids, last status, open time and pause state persist in the local state file.
6. The authorized user can privately send `/stop` to pause broadcasts without disconnecting. `/update` resumes broadcasts and requests a fresh snapshot. It sends one new group card for the latest live position or pending entry, even when already running. If there is no live trade or the snapshot fails, only the private chat gets a reply. No paused or closed operations are replayed.

## Close accounting

For USDT contracts the relay matches the exchange close to one position cycle by symbol, position side, direction, time and order id when known. It counts every distinct trade id once across adds, reductions and partial fills. It reads [account trades](https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/Account-Trade-List) and [income](https://developers.binance.com/docs/derivatives/usds-margined-futures/account/rest-api/Get-Income-History) with the existing read-only key.

- Net PnL = gross realized PnL on exits − actual commissions on entries and exits + signed funding + attributable clearing adjustments. No fee rate is assumed. The income feed confirms booking of the final fill. Its realized PnL and commission rows are never counted twice.
- The first lookup has a 1.5-second budget. If history is incomplete, both cards show 待核对. When only gross PnL is known, it is labeled 毛盈亏. Up to five background retries can edit the original message ids without issuing another close notification or changing the next trade. Pausing or restarting can interrupt these retries.
- Without a known opening time, the lookup searches up to seven days before close. An unbalanced trade history, uncertain attribution between hedge legs, or commissions in another currency can leave the net amount pending.

### Check a past close locally

Run the following from the installation directory with the same environment as the service. Substitute the symbol, direction (`LONG` or `SHORT`), first opening time and final closing time from position history. The default timezone is `DISPLAY_TZ`. This command prints totals locally, sends no Telegram messages and leaves the live book and saved state alone.

```bash
venv/bin/python -m trade_relay.check_close BTCUSDT LONG "2026-01-01 09:00:00" "2026-01-01 10:45:00" --timezone Asia/Shanghai
```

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
