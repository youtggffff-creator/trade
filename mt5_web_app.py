"""
Gold Trading Web App — Backend
================================
Runs on YOUR computer. Connects to your real, already-logged-in Investizo
MT5 terminal and serves a browser UI (open http://127.0.0.1:5000 after
running this) with live market data, an explained signal engine, manual
buy/sell/close-all, and a configurable auto-trade loop.

SETUP (Windows PC, terminal already open + logged in):
    pip install MetaTrader5 pandas numpy flask
    python mt5_web_app.py
Then open http://127.0.0.1:5000 in your browser.

SAFETY DEFAULTS: DRY_RUN=True and auto_trade_enabled=False out of the box.
Nothing places a real order until you flip BOTH off/on from the UI.
"""

import threading
import time
import csv
import os
from datetime import datetime

import numpy as np
import pandas as pd
import MetaTrader5 as mt5
from flask import Flask, jsonify, request, render_template

# =============================================================================
# CONFIG
# =============================================================================
TERMINAL_PATH = r"C:\Program Files\Investizo MT5 Terminal\terminal64.exe"
SYMBOL = "XAUUSD"  # confirm exact symbol name printed at startup for your cent account
MAGIC = 20260811
LOG_FILE = "signal_log.csv"

TIMEFRAME_MAP = {
    "1m": mt5.TIMEFRAME_M1, "5m": mt5.TIMEFRAME_M5, "15m": mt5.TIMEFRAME_M15,
    "30m": mt5.TIMEFRAME_M30, "1h": mt5.TIMEFRAME_H1,
}

CONFIG = {
    "lot_size": 0.01,
    "max_hold_minutes": 120,
    "min_confidence": 70,
    "daily_loss_limit": 50.0,
    "daily_win_target": 100.0,
    "auto_tf": "5m",
    "auto_trade_enabled": False,
    "dry_run": True,
    "scan_interval_sec": 5,
}

STATE = {
    "activity_log": [],   # list of {t, msg}
    "last_signal": {},    # per timeframe
    "open_times": {},     # ticket -> datetime (for max-hold tracking)
    "connected": False,
}

mt5_lock = threading.Lock()

NEWS_EVENTS = [
    {"label": "US Non-Farm Payrolls", "offset_sec": 240, "impact": "high"},
    {"label": "Fed rate statement", "offset_sec": 600, "impact": "high"},
    {"label": "US CPI y/y", "offset_sec": 900, "impact": "medium"},
    {"label": "US retail sales m/m", "offset_sec": 1320, "impact": "medium"},
]
SERVER_START = time.time()

app = Flask(__name__)


# -----------------------------------------------------------------------------
# MT5 connection
# -----------------------------------------------------------------------------

def connect():
    with mt5_lock:
        ok = mt5.initialize(path=TERMINAL_PATH)
    if not ok:
        print("Failed to connect:", mt5.last_error())
        STATE["connected"] = False
        return False
    STATE["connected"] = True
    with mt5_lock:
        account = mt5.account_info()
        symbols = [s.name for s in mt5.symbols_get() if "XAU" in s.name.upper()]
    if account:
        print(f"Connected -> account #{account.login} | balance {account.balance} {account.currency} | server {account.server}")
    print("Gold symbols found:", symbols)
    print(f"Using SYMBOL = '{SYMBOL}'\n")
    return True


def log_event(msg):
    STATE["activity_log"].insert(0, {"t": time.time(), "msg": msg})
    STATE["activity_log"] = STATE["activity_log"][:50]
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")


# -----------------------------------------------------------------------------
# Indicators + explained signal
# -----------------------------------------------------------------------------

def fetch_candles(tf_key, n=200):
    tf = TIMEFRAME_MAP.get(tf_key, mt5.TIMEFRAME_M5)
    with mt5_lock:
        rates = mt5.copy_rates_from_pos(SYMBOL, tf, 0, n)
    if rates is None or len(rates) == 0:
        return None
    df = pd.DataFrame(rates)
    df["time"] = pd.to_datetime(df["time"], unit="s")
    return df


def ema(series, span):
    return series.ewm(span=span, adjust=False).mean()


def rsi(series, period=14):
    delta = series.diff()
    gain, loss = delta.clip(lower=0), -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    return (100 - 100 / (1 + rs)).fillna(50)


def atr(df, period=14):
    high, low, close = df["high"], df["low"], df["close"]
    prev_close = close.shift(1)
    tr = pd.concat([high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / period, adjust=False).mean()


def generate_signal(df):
    closes = df["close"]
    e9, e21 = ema(closes, 9).iloc[-1], ema(closes, 21).iloc[-1]
    r = rsi(closes, 14).iloc[-1]
    a = atr(df, 14).iloc[-1]
    price = float(closes.iloc[-1])

    reasons = []
    trend = 0
    if e9 > e21:
        trend = 1; reasons.append(f"EMA9 ({e9:.2f}) above EMA21 ({e21:.2f}) -> short-term uptrend")
    elif e9 < e21:
        trend = -1; reasons.append(f"EMA9 ({e9:.2f}) below EMA21 ({e21:.2f}) -> short-term downtrend")
    else:
        reasons.append("EMA9/EMA21 flat -> no clear trend")

    momentum = 0
    if r > 55:
        momentum = 1; reasons.append(f"RSI14 at {r:.1f} -> bullish momentum")
    elif r < 45:
        momentum = -1; reasons.append(f"RSI14 at {r:.1f} -> bearish momentum")
    else:
        reasons.append(f"RSI14 at {r:.1f} -> neutral")

    gate = 1
    if r > 80 or r < 20:
        gate = 0; reasons.append(f"RSI14 at {r:.1f} in exhaustion zone -> signal suppressed")

    net = trend + momentum
    if not gate or net == 0:
        return {"signal": "WAIT", "confidence": 0, "reasons": reasons, "entry": price, "sl": None, "tp": None}

    side = "BUY" if net > 0 else "SELL"
    agree = trend == momentum and trend != 0
    confidence = min(100, round(50 + (30 if agree else 0) + min(20, abs(e9 - e21) * 8)))
    if agree:
        reasons.append("Trend and momentum agree -> higher confidence")
    sl = price - a if side == "BUY" else price + a
    tp = price + 2 * a if side == "BUY" else price - 2 * a
    reasons.append(f"ATR14 = {a:.2f} -> stop {a:.2f} away, target {2*a:.2f} away (1:2 R:R)")

    return {"signal": side, "confidence": confidence, "reasons": reasons, "entry": round(price, 2), "sl": round(float(sl), 2), "tp": round(float(tp), 2)}


# -----------------------------------------------------------------------------
# Orders
# -----------------------------------------------------------------------------

def place_market_order(side, lot, sl=None, tp=None, comment="manual"):
    with mt5_lock:
        mt5.symbol_select(SYMBOL, True)
        tick = mt5.symbol_info_tick(SYMBOL)
        if tick is None:
            return None, "no tick data"
        price = tick.ask if side == "BUY" else tick.bid
        request_ = {
            "action": mt5.TRADE_ACTION_DEAL, "symbol": SYMBOL, "volume": lot,
            "type": mt5.ORDER_TYPE_BUY if side == "BUY" else mt5.ORDER_TYPE_SELL,
            "price": price, "deviation": 20, "magic": MAGIC, "comment": comment,
            "type_time": mt5.ORDER_TIME_GTC, "type_filling": mt5.ORDER_FILLING_IOC,
        }
        if sl: request_["sl"] = sl
        if tp: request_["tp"] = tp
        result = mt5.order_send(request_)
    if result.retcode != mt5.TRADE_RETCODE_DONE:
        return None, f"retcode={result.retcode} {result.comment}"
    return result.order, None


def place_limit_order(side, lot, limit_price, sl=None, tp=None):
    with mt5_lock:
        mt5.symbol_select(SYMBOL, True)
        order_type = mt5.ORDER_TYPE_BUY_LIMIT if side == "BUY" else mt5.ORDER_TYPE_SELL_LIMIT
        request_ = {
            "action": mt5.TRADE_ACTION_PENDING, "symbol": SYMBOL, "volume": lot,
            "type": order_type, "price": limit_price, "deviation": 20, "magic": MAGIC,
            "comment": "manual-limit", "type_time": mt5.ORDER_TIME_GTC, "type_filling": mt5.ORDER_FILLING_RETURN,
        }
        if sl: request_["sl"] = sl
        if tp: request_["tp"] = tp
        result = mt5.order_send(request_)
    if result.retcode != mt5.TRADE_RETCODE_DONE:
        return None, f"retcode={result.retcode} {result.comment}"
    return result.order, None


def close_position(pos):
    with mt5_lock:
        tick = mt5.symbol_info_tick(pos.symbol)
        close_type = mt5.ORDER_TYPE_SELL if pos.type == mt5.ORDER_TYPE_BUY else mt5.ORDER_TYPE_BUY
        price = tick.bid if close_type == mt5.ORDER_TYPE_SELL else tick.ask
        request_ = {
            "action": mt5.TRADE_ACTION_DEAL, "symbol": pos.symbol, "volume": pos.volume,
            "type": close_type, "position": pos.ticket, "price": price, "deviation": 20,
            "magic": MAGIC, "comment": "close", "type_time": mt5.ORDER_TIME_GTC, "type_filling": mt5.ORDER_FILLING_IOC,
        }
        result = mt5.order_send(request_)
    return result.retcode == mt5.TRADE_RETCODE_DONE


def my_positions():
    with mt5_lock:
        positions = mt5.positions_get(symbol=SYMBOL)
    if not positions:
        return []
    return [p for p in positions if p.magic == MAGIC]


def realized_pnl_today():
    today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    with mt5_lock:
        deals = mt5.history_deals_get(today_start, datetime.now())
    if not deals:
        return 0.0, []
    mine = [d for d in deals if d.magic == MAGIC and d.entry == 1]  # entry==1 -> DEAL_ENTRY_OUT (closing deal)
    total = sum(d.profit for d in mine)
    return total, mine


def log_signal_csv(sig, action):
    new_file = not os.path.exists(LOG_FILE)
    with open(LOG_FILE, "a", newline="") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["time", "signal", "confidence", "entry", "sl", "tp", "action", "reasons"])
        w.writerow([datetime.now().isoformat(timespec="seconds"), sig["signal"], sig["confidence"],
                    sig["entry"], sig["sl"], sig["tp"], action, " | ".join(sig["reasons"])])


# -----------------------------------------------------------------------------
# Background auto-trade loop
# -----------------------------------------------------------------------------

def auto_loop():
    while True:
        try:
            if STATE["connected"]:
                df = fetch_candles(CONFIG["auto_tf"])
                if df is not None:
                    sig = generate_signal(df)
                    STATE["last_signal"][CONFIG["auto_tf"]] = sig

                    for pos in my_positions():
                        opened = STATE["open_times"].get(pos.ticket, datetime.fromtimestamp(pos.time))
                        held_min = (datetime.now() - opened).total_seconds() / 60
                        if held_min >= CONFIG["max_hold_minutes"]:
                            if not CONFIG["dry_run"]:
                                close_position(pos)
                                log_event(f"Auto-closed #{pos.ticket} (max hold {CONFIG['max_hold_minutes']}m reached), pnl {pos.profit:.2f}")
                            else:
                                log_event(f"(dry run) would close #{pos.ticket} — max hold reached")

                    pnl_today, _ = realized_pnl_today() if not CONFIG["dry_run"] else (0.0, [])
                    locked = (CONFIG["daily_loss_limit"] > 0 and pnl_today <= -CONFIG["daily_loss_limit"]) or \
                             (CONFIG["daily_win_target"] > 0 and pnl_today >= CONFIG["daily_win_target"])

                    if CONFIG["auto_trade_enabled"] and not locked and sig["signal"] != "WAIT" and sig["confidence"] >= CONFIG["min_confidence"]:
                        same_side_open = any(p.type == (mt5.ORDER_TYPE_BUY if sig["signal"] == "BUY" else mt5.ORDER_TYPE_SELL) for p in my_positions())
                        if not same_side_open:
                            if CONFIG["dry_run"]:
                                log_event(f"(dry run) would {sig['signal']} {CONFIG['lot_size']} lot @ {sig['entry']} sl={sig['sl']} tp={sig['tp']} conf={sig['confidence']}%")
                                log_signal_csv(sig, "dry_run_signal")
                            else:
                                ticket, err = place_market_order(sig["signal"], CONFIG["lot_size"], sig["sl"], sig["tp"], comment=f"auto conf{sig['confidence']}")
                                if ticket:
                                    STATE["open_times"][ticket] = datetime.now()
                                    log_event(f"AUTO {sig['signal']} {CONFIG['lot_size']} lot @ {sig['entry']} sl={sig['sl']} tp={sig['tp']} (#{ticket})")
                                    log_signal_csv(sig, "order_placed")
                                else:
                                    log_event(f"Auto order failed: {err}")
                    elif locked and CONFIG["auto_trade_enabled"]:
                        pass  # stays quiet in log to avoid spam; UI shows lock state directly
            else:
                connect()
        except Exception as e:
            log_event(f"Auto-loop error: {e}")
        time.sleep(CONFIG["scan_interval_sec"])


# -----------------------------------------------------------------------------
# API routes
# -----------------------------------------------------------------------------

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/status")
def api_status():
    with mt5_lock:
        tick = mt5.symbol_info_tick(SYMBOL) if STATE["connected"] else None
        account = mt5.account_info() if STATE["connected"] else None
    price = tick.bid if tick else None
    pnl_today, _ = realized_pnl_today() if STATE["connected"] and not CONFIG["dry_run"] else (0.0, [])
    positions = my_positions() if STATE["connected"] else []
    floating = sum(p.profit for p in positions)
    return jsonify({
        "connected": STATE["connected"],
        "price": price,
        "balance": account.balance if account else None,
        "equity": (account.balance + floating) if account else None,
        "pnl_today": pnl_today,
        "open_count": len(positions),
        "config": CONFIG,
    })


@app.route("/api/candles")
def api_candles():
    tf = request.args.get("tf", "5m")
    df = fetch_candles(tf, n=100)
    if df is None:
        return jsonify([])
    out = [{"t": r.time.isoformat(), "o": r.open, "h": r.high, "l": r.low, "c": r.close} for r in df.itertuples()]
    return jsonify(out)


@app.route("/api/signal")
def api_signal():
    tf = request.args.get("tf", "5m")
    df = fetch_candles(tf, n=200)
    if df is None:
        return jsonify({"signal": "WAIT", "confidence": 0, "reasons": ["no data"], "entry": None, "sl": None, "tp": None})
    return jsonify(generate_signal(df))


@app.route("/api/signals_all")
def api_signals_all():
    out = {}
    for tf in TIMEFRAME_MAP:
        df = fetch_candles(tf, n=200)
        out[tf] = generate_signal(df) if df is not None else {"signal": "WAIT", "confidence": 0, "reasons": [], "entry": None, "sl": None, "tp": None}
    return jsonify(out)


@app.route("/api/positions")
def api_positions():
    positions = my_positions()
    out = []
    for p in positions:
        opened = STATE["open_times"].get(p.ticket, datetime.fromtimestamp(p.time))
        out.append({
            "ticket": p.ticket, "side": "BUY" if p.type == mt5.ORDER_TYPE_BUY else "SELL",
            "lot": p.volume, "entry": p.price_open, "sl": p.sl, "tp": p.tp, "pnl": p.profit,
            "open_time": opened.isoformat(), "held_min": round((datetime.now() - opened).total_seconds() / 60, 1),
        })
    return jsonify(out)


@app.route("/api/history")
def api_history():
    _, deals = realized_pnl_today() if not CONFIG["dry_run"] else (0.0, [])
    out = [{"time": datetime.fromtimestamp(d.time).isoformat(), "side": "BUY" if d.type == 0 else "SELL", "profit": d.profit, "price": d.price} for d in deals]
    return jsonify(out)


@app.route("/api/log")
def api_log():
    return jsonify(STATE["activity_log"])


@app.route("/api/news")
def api_news():
    elapsed = time.time() - SERVER_START
    out = []
    for e in NEWS_EVENTS:
        remaining = e["offset_sec"] - elapsed
        if remaining > -60:
            out.append({**e, "remaining_sec": remaining})
    return jsonify(sorted(out, key=lambda x: x["remaining_sec"]))


@app.route("/api/order", methods=["POST"])
def api_order():
    data = request.json
    side = data["side"]
    lot = float(data.get("lot", CONFIG["lot_size"]))
    sl = float(data["sl"]) if data.get("sl") else None
    tp = float(data["tp"]) if data.get("tp") else None
    if CONFIG["dry_run"]:
        log_event(f"(dry run) manual {side} {lot} lot -- not sent (dry run is ON)")
        return jsonify({"ok": True, "dry_run": True})
    if data.get("type") == "LIMIT" and data.get("limit_price"):
        ticket, err = place_limit_order(side, lot, float(data["limit_price"]), sl, tp)
    else:
        ticket, err = place_market_order(side, lot, sl, tp, comment="manual")
        if ticket:
            STATE["open_times"][ticket] = datetime.now()
    if err:
        log_event(f"Manual order failed: {err}")
        return jsonify({"ok": False, "error": err}), 400
    log_event(f"Manual {side} {lot} lot placed (#{ticket})")
    return jsonify({"ok": True, "ticket": ticket})


@app.route("/api/close/<int:ticket>", methods=["POST"])
def api_close(ticket):
    positions = my_positions()
    pos = next((p for p in positions if p.ticket == ticket), None)
    if not pos:
        return jsonify({"ok": False, "error": "not found"}), 404
    if CONFIG["dry_run"]:
        log_event(f"(dry run) would close #{ticket}")
        return jsonify({"ok": True, "dry_run": True})
    ok = close_position(pos)
    if ok:
        log_event(f"Closed #{ticket}, pnl was {pos.profit:.2f}")
    return jsonify({"ok": ok})


@app.route("/api/closeall", methods=["POST"])
def api_closeall():
    positions = my_positions()
    if CONFIG["dry_run"]:
        log_event(f"(dry run) would close all ({len(positions)} positions)")
        return jsonify({"ok": True, "dry_run": True, "count": len(positions)})
    closed = 0
    for p in positions:
        if close_position(p):
            closed += 1
    log_event(f"Closed all: {closed}/{len(positions)}")
    return jsonify({"ok": True, "count": closed})


@app.route("/api/settings", methods=["POST"])
def api_settings():
    data = request.json
    for key in ["lot_size", "max_hold_minutes", "min_confidence", "daily_loss_limit", "daily_win_target", "auto_tf"]:
        if key in data:
            CONFIG[key] = data[key]
    log_event(f"Settings updated: {data}")
    return jsonify({"ok": True, "config": CONFIG})


@app.route("/api/autotrade", methods=["POST"])
def api_autotrade():
    data = request.json
    CONFIG["auto_trade_enabled"] = bool(data.get("enabled", False))
    log_event(f"Auto-trade {'ENABLED' if CONFIG['auto_trade_enabled'] else 'disabled'}")
    return jsonify({"ok": True, "config": CONFIG})


@app.route("/api/dryrun", methods=["POST"])
def api_dryrun():
    data = request.json
    CONFIG["dry_run"] = bool(data.get("dry_run", True))
    log_event(f"Dry run {'ON (no real orders)' if CONFIG['dry_run'] else 'OFF -- LIVE ORDERS WILL BE PLACED'}")
    return jsonify({"ok": True, "config": CONFIG})


if __name__ == "__main__":
    connect()
    t = threading.Thread(target=auto_loop, daemon=True)
    t.start()
    app.run(host="127.0.0.1", port=5000, debug=False, threaded=True)
