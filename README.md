# nse-carry: cash-and-carry screener for NSE stock futures

The trade: **buy a stock in the cash market and sell its future at the same time.** At expiry
the future settles at the stock's closing price, so the price moves cancel and you keep the
futures premium (F − S). It works like a fixed-income trade. The question is whether that
premium, after every charge, beats what the same money earns in a T-bill.

This tool answers that question every day for every stock future on NSE, using NSE's free
end-of-day files.

> **New: the trading system.** `python -m trader` runs carry rotation, monthly momentum with a
> NIFTY trend filter and a portfolio tracker on Angel One SmartAPI, starting in paper mode.
> See **TRADER_README.md**.

## What it found on real data: the closing auction inflates carry

The first real run (1 Dec 2026) read 651 stock-futures contracts and kept 349 after the
liquidity filters. The top of the list looked too good: IOC showed an **18% gross annual
carry**, roughly double what cash-and-carry normally earns.

The futures curve showed why. Two futures contracts are priced the same way, so the calendar
spread between them is a clean read of the market's carry rate, and it implies what the
near-month premium over cash should be:

| IOC, 1 Dec 2026 | |
|---|---|
| Near future over the cash close (28 days to expiry) | 1.40% |
| Next future over near future (27 days apart) | 0.57% |
| Near premium the curve implies (0.57% × 28/27) | ~0.59% |
| **Gap** | **+0.81%** |

Many of the top names had the same gap (HINDALCO +0.53%, UPL +0.40%, CANBK +0.32%): the cash
close was printing low against futures across the market.

**Cause.** Since 3 August 2026, NSE sets the cash closing price of F&O stocks in a Closing
Auction Session instead of the earlier VWAP method. The cash close and the futures close are no
longer taken at the same moment, so a late move shows up as a premium nobody could have traded.

**Fix: the curve check (v0.2).** For each liquid stock the screen works out the near premium the
calendar spread implies and the spot price that would put the near premium on the curve. It
computes the yield both ways and ranks on the **lower** of the two, so a stock can't reach the top
just because its cash close printed low. Stocks with a dividend before the next expiry are left out
of the check (a dividend bends the curve), and the screen prints a warning when the market-wide
gap is large. On the curve reading IOC's carry drops to about 8% gross, in line with the rest of
the market, and on 1 Dec only 66 contracts beat the T-bill on both readings.

## Setup

Python 3.9+.

```bash
cd nse-carry
python -m venv .venv
# Windows: .venv\Scripts\activate     macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
```

`config.toml` is set up for Angel One's charges (Dec 2026). If you change broker, edit the **[broker]** section.
Also update `risk_free_rate` to the current 91-day T-bill yield.

## Run it automatically every evening (Windows)

Double-click `install_schedule.bat` once. From then on the screen runs every weekday at 8:30 pm,
or as soon as the PC is back on if it was off or asleep then. Open `output\latest.html` for the
newest report; the console output goes to `output\daily_log.txt`. `uninstall_schedule.bat` removes it.

## Your positions

`positions.csv` (copy `positions.example.csv` to start; it is git-ignored) lists your hedged holdings: shares in your demat and how many futures lots you're
short (0 when you've booked the short). Keep it up to date. The top of every report then shows,
per stock: the carry your open short is earning per day, what booking and re-selling the short
costs, whether next month's lot size still matches your shares, how many days to expiry, and
whether this month's roll beats the T-bill.

## Commands

```bash
# 1. Today's screen: ranked fresh entries + rolls of positions you already hold
python -m carry screen
python -m carry screen --date 2026-12-01 --symbols RELIANCE,INFY,SBIN,HINDALCO

# 2. History study: how carry behaved over a period
python -m carry history --start 2026-09-01 --end 2026-11-30

# 3. Live check before you trade: use the ASK you'd buy shares at and the BID you'd sell the future at
python -m carry quote --symbol VOLTAS --spot 1617.7 --fut 1630.2 --expiry 2026-12-29
```

Each command writes a CSV and a self-contained HTML report (sortable columns) to `output/`.
Downloads are cached in `data/raw/`, so a day is only fetched once. Run the screen after about
7 pm IST, once NSE has published the day's files. Before that it falls back to the previous
trading day.

**Try it without the internet:** `python tests/make_sample_data.py`, then
`python -m carry --config sample/config.toml --offline screen --date 2026-12-01`.
The sample data is synthetic.

## Reading the screen

| Column | Meaning |
|---|---|
| Premium | (F − S) / S |
| Gross yield | premium annualised: the "implied repo rate" before costs and dividends |
| Costs | full round trip as % of position (entry + exit, both legs) |
| Net yield | net profit ÷ capital locked up × 365 / days |
| **Over risk-free** | net yield − T-bill rate. **Positive = worth doing.** |
| Curve gap | how far the near premium sits above what the calendar spread implies (see above) |
| **Over rf (curve)** | excess yield if spot were where the futures curve puts it. The list is sorted on the lower of this and Over risk-free. |
| Capital | shares + entry charges + cash margin on the short future |

**Rolling a position you already hold**: if you already have the shares plus a short near-month
future, you roll by buying back the near future and selling the next one. You keep the shares,
so you skip the 0.1% delivery STT on selling and re-buying them. This table shows the net yield
of the calendar spread for that roll.

## What the costs mean in practice

Since 1 April 2026 the statutory charges on a fresh round trip are roughly:

| Leg | STT |
|---|---|
| Buy shares (delivery) | 0.10% |
| Sell future | 0.05% |
| Sell shares at exit | 0.10% |
| **Total** | **~0.25% of position**, plus ~0.04% exchange/stamp/GST/brokerage |

So a **fresh 1-month entry needs about 0.29% premium just to cover charges**, which is
~3.8% a year on a 28-day trade, before it earns a rupee over the T-bill. That is why:

1. **Rolling beats re-entering.** A roll only pays the futures legs (~0.06%). Once you hold the
   shares, every month after the first is much cheaper. This is how arbitrage funds typically
   run it.
2. **Longer contracts annualise better** because the fixed STT is spread over more days. The next-month
   contract can rank above the near month even with a lower premium per day.
3. **The last 1-2 weeks before expiry are almost never worth a fresh entry.** Check the
   `history` report's days-to-expiry table to see this on real data.

## Things the model simplifies (read before risking money)

- **Closing prices aren't tradable prices,** and the cash and futures closes aren't taken at the
  same moment (see the closing-auction finding above). Real entries happen at the ask (shares) and bid (future). The spread on both legs can eat a large
  part of a thin premium. Always confirm with `quote` using live bid/ask.
- **Margin**: set by `futures_margin_pct` and `cash_margin_fraction`. Real margins vary by stock
  and day, and brokers raise them in expiry week for physically settled contracts. Check yours.
- **Dividends**: an ordinary dividend going ex before expiry is paid to you and is already priced
  into a lower future. The tool adds it back after your tax rate. Large dividends (≥5% of price
  by default) are adjusted in the contract by NSE, so they're not added. The NSE corporate
  actions feed is used if reachable; add or correct entries in `dividends.csv`.
- **F&O ban**: stocks in the ban list can't take fresh positions and are filtered out.
- **Early exit**: if the future trades at a discount before expiry, closing both legs early
  pays more than holding. The `history` report measures how often that happened.
- **Tax (talk to a CA)**: for most individuals the share leg is a capital gain/loss and the
  futures leg is business income. A capital loss can't be set off against business income, so
  in a falling market you can owe tax on the futures profit while the share loss sits unused.
  This can wipe out a thin carry.

## Project layout

```
carry/nse.py      download + cache + parse NSE files (UDiFF bhavcopy, ban list, corporate actions)
carry/costs.py    every charge, per leg
carry/engine.py   carry, roll, and history maths
carry/report.py   CSV + HTML output
carry/cli.py      the three commands
tests/            unit tests (python tests/test_engine.py, python tests/test_trader.py) + synthetic data generator
config.toml       all the knobs
trader/           the trading system (see TRADER_README.md); settings in trader.toml
```

## Ideas for v2

- Live bid/ask from your broker's API (Kite, Upstox, Angel SmartAPI) instead of closing prices
- Roll-timing study: on which day before expiry is the calendar spread richest?
- Index arbitrage via NIFTY futures vs a NIFTYBEES/ETF leg
- Alert (Telegram/email) when any stock's excess yield crosses a threshold
