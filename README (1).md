# Gold Terminal — Live MT5 Web App

A real browser dashboard connected to your actual Investizo MT5 terminal.
Runs entirely on your PC.

## Folder structure (keep this exact layout)
```
gold_web_app/
  mt5_web_app.py
  templates/
    index.html
```

## Setup

1. Make sure the Investizo MT5 terminal is open and logged into your
   DEMO/CENT account.

2. Install dependencies:
   ```
   pip install MetaTrader5 pandas numpy flask
   ```

3. Run it:
   ```
   cd gold_web_app
   python mt5_web_app.py
   ```

4. Open your browser to: **http://127.0.0.1:5000**

## First things to check

- The console will print the gold-related symbols your account actually
  uses (e.g. `XAUUSD.c`). If it's not exactly `XAUUSD`, open
  `mt5_web_app.py` and change the `SYMBOL = "XAUUSD"` line near the top.
- The app starts in **DRY RUN** mode (top-left pill) — it connects, reads
  real live prices, shows real signals, but places **no real orders**.
  Manual buy/sell buttons will also just log what they *would* have done.
- Flip Dry Run off (Auto-Trade page) only once you've watched it for a
  while and trust what it's doing. It'll ask you to confirm.

## What's in the UI

- **Market** — live chart (1m/5m/15m/30m/1h), manual Buy/Sell/Limit ticket
- **Signals** — the engine's current call with full reasoning, plus all
  five timeframes side by side
- **Auto-Trade** — on/off switch, lot size, min confidence to fire, max
  hold time, daily loss limit / win target, live activity log of every
  decision it makes
- **News** — simulated economic calendar; auto-trade logic checks this
  before firing
- **Positions** — every open trade with live P&L, close individually or
  close all, plus today's trade history

## Stopping it

Ctrl+C in the terminal running `python mt5_web_app.py`. It disconnects
from MT5 cleanly on exit.
