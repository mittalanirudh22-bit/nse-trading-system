# Trading system (python -m trader)

A small automated portfolio built on top of the nse-carry screener. The amounts below are the
example in `trader.toml` (₹20 lakh split 40/40/12/8); set your own before `init`.

| Sleeve | Money | What the system does |
|---|---|---|
| **Carry** | ₹8 lakh | Buys shares + sells the same stock's future when the curve-checked carry beats the T-bill by 2%+ a year. Rolls each position to next month before expiry if the roll still beats the T-bill, otherwise exits both legs. Up to 3 positions, one new entry per evening. |
| **Momentum** | ₹8 lakh | Once a month, ranks every F&O stock by 6- and 12-month return ÷ volatility and holds the top 20 (₹40,000 each), keeping a stock while it stays in the top 40. Sells everything whenever NIFTY closes below its 100-day average, and buys back when it closes above. |
| **Buffer** | ₹2.4 lakh | A liquid fund. Not traded; update its value with `set-value`. |
| **Intraday** | ₹1.6 lakh | Not traded by the system; update its value with `set-value`. |

**It never touches shares or futures it didn't buy itself.** Positions you already hold
outside the system stay yours to manage by hand.

## The daily cycle

| When | Step | What happens |
|---|---|---|
| 8:45 pm (weekdays) | `eod` | Downloads NSE's files and Angel One prices, runs the carry screen, updates momentum ranks and the trend filter, writes tomorrow's orders to `data\trader\pending_orders.json`, updates the dashboard. **Places nothing.** |
| 9:25 am (weekdays) | `execute` | Re-checks every order at live prices and places it: simulated in paper mode, real in live mode. Updates the dashboard. |

Open **`output\trader\dashboard.html`** to see values against the projection, positions,
tomorrow's orders and any alerts. You can read and even edit the pending orders file in
the evening before the morning run, or run `python -m trader stop` to block the morning.

## Setup (one time)

1. **Install the new packages** (in the project folder, with the .venv active):
   `pip install -r requirements.txt`
2. **Create a SmartAPI app** at smartapi.angelone.in with your Angel One login, and note the API key.
3. **Enable TOTP for SmartAPI** and copy the *secret text* (the long code behind the QR), not the 6-digit number.
4. **Get a static IP and register it with Angel One.** Since 1 April 2026 Angel One only accepts
   API orders from a registered static IP. Ask your internet provider for a static IP add-on (a few
   hundred rupees a month), then add it in your SmartAPI profile. Without it, orders are rejected
   (paper mode and price data still work).
5. **Sign NSE's undertaking.** Since 20 Nov 2026 brokers give API order access only to retail
   clients who write their own algorithms and sign an undertaking that they bear the losses from
   their algorithm's logic. Angel One will ask for it when you enable API trading.
6. **Copy `.env.example` to `.env`** and fill in the four `ANGEL_` lines. `.env` never leaves your PC.
7. **Start the ledger:** `python -m trader init` (reads the sleeve amounts from `trader.toml`).
8. **Test the login:** `python -m trader check-login` (logs in, reads funds and one quote; places nothing).
9. **First run by hand:** `python -m trader eod`, look at the dashboard, then `python -m trader execute`.
10. **Schedule it:** double-click `install_trader_schedule.bat`.

## Paper first, then live

`trader.toml` starts with `mode = "paper"`: everything runs, but fills are simulated on live
Angel One quotes, and the ledger and dashboard track the result as if it were real.

**Run paper for at least a month (one full momentum rebalance and one carry expiry)** before
switching. To go live:

1. In `trader.toml` set `mode = "live"`. Check the caps under `[trading]`.
2. Run the morning step yourself once: `python -m trader execute --live`. It lists every order and
   asks you to type `YES`.
3. Only if you want the 9:25 am task to place live orders unattended, also set
   `auto_confirm_live = true`. Otherwise the scheduled run stays in paper mode and you run
   `execute --live` yourself each morning.

Starting live: the ledger starts from the sleeve amounts. If you paper-traded first, delete
the `data\trader` folder and run `init` again so live starts clean.

## Safety built in

- **Kill switch:** `python -m trader stop` creates a `STOP` file; nothing is placed until `resume`.
- **Live needs two switches:** `mode = "live"` in trader.toml *and* `--live` (or `auto_confirm_live`).
- **Caps:** per order (₹12 lakh), orders per run (40), turnover per run (₹30 lakh).
- **Prices:** limit orders only, never more than 1% from the last price; skipped if the bid-ask
  spread is over 0.5%; re-priced up to 3 times, then cancelled.
- **Carry entries are re-checked at live bid/ask** with the screener's own cost model and skipped
  if the carry no longer beats the T-bill by 2%. In live mode it also checks you have the cash for
  the shares plus futures margin.
- **Two-leg trades go shares first, then the future.** If the future fails, the dashboard shows a
  red "needs attention" alert saying the position may be unhedged.
- **Never sells what it doesn't own:** sells and futures buy-backs are limited to the ledger, and in
  live mode also to what your demat actually shows.
- **Stale plans are refused:** orders planned more than 3 days earlier are not placed. A plan runs
  only once.
- **Throttled:** 2 orders a second, well under the 10-a-second retail algo limit.
- **Credentials** live only in `.env` and are never printed or logged.

## Commands

```
python -m trader init           start the ledger (once)
python -m trader check-login    test login, funds, quotes, history (no orders)
python -m trader eod            evening plan (add --offline to use cached files only)
python -m trader execute        morning orders: paper; --live for real (asks YES); --auto for the scheduler
python -m trader status         sleeves, positions, planned orders, recent events
python -m trader dashboard      rebuild output\trader\dashboard.html
python -m trader set-value buffer 305000     record the liquid fund's value
python -m trader stop / resume  kill switch
python tests\test_trader.py     run the tests (no network, no orders)
```

## Things to know

- **The tests behind this are backtests.** Momentum here runs on F&O stocks, while the 15-year
  test used the NIFTY 200; the two lists overlap heavily but results will differ. The carry
  numbers come from your screener, which already warns that closing prices aren't tradable
  prices; that's why entries are re-checked live.
- **Splits and bonuses** are detected from one-day price jumps and adjusted. Check the dashboard
  notes after a corporate action in a stock you hold.
- **The PC has to be on.** If it's asleep at 9:25 am the task runs when it wakes, at that day's
  prices. Orders planned more than 3 days earlier are refused.
- **Expiry:** carry positions are rolled or closed 4 or fewer days before expiry (`roll_window_days`),
  so nothing is left to physical settlement.
- **Tax (talk to a CA):** momentum gains are mostly short-term capital gains; futures P&L is business
  income; the carry share leg is a capital gain or loss.
- Not financial advice. Start in paper mode, and only switch on live trading with money you can
  afford to see fall.

## Files

```
trader/settings.py     trader.toml + .env loading
trader/instruments.py  Angel One instrument master (tokens, lots, ticks)
trader/broker.py       SmartAPI wrapper + paper broker
trader/marketdata.py   daily history cache, split adjustment, NIFTY series
trader/momentum.py     scores, trend filter, monthly plan
trader/carry_sleeve.py carry screen -> rolls, exits, new entries
trader/orders.py       pending orders file, safety checks, execution
trader/ledger.py       SQLite book: positions, cash, fills, events, daily values
trader/tracker.py      sleeve valuation + projection bands
trader/dashboard.py    dashboard.html + snapshot.json
trader/cli.py          the commands
trader.toml            all the knobs
```
