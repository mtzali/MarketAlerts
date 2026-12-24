"""
Dividend ETF Rotation - weekly MACD + 40-week MA on the underlying markets.

Signals come from the liquid underlying index (QQQ, XEG, TLT...), NOT from the
income ETF: covered-call funds pay most of their return out, so their own price
charts drift down and give bad trend signals.

Rules, evaluated on COMPLETED weeks only:
  ENTER : MACD above its signal line AND price above the 40-week MA
  EXIT  : MACD below its signal line AND price below the 40-week MA
  HOLD  : anything in between (this is what keeps turnover down)
  Up to MAX_POSITIONS equal slots, free slots filled by strongest 26-week return.
  Unfilled slots sit in the cash ETF.

Usage:
  python dividend_rotation.py                 # report + Telegram + log
  python dividend_rotation.py --no-telegram   # report + log only
  python dividend_rotation.py --backtest      # history of the rules, no log/send
  python dividend_rotation.py --no-telegram --save-charts DIR   # look at the images
"""

import argparse
import io
import json
import logging
import os
import sys
import warnings
from datetime import datetime, time
from zoneinfo import ZoneInfo

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import requests
import yfinance as yf

warnings.filterwarnings("ignore")
logging.getLogger("yfinance").setLevel(logging.CRITICAL)
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")  # emojis on a Windows console

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN_MAIN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID_MAIN", "")

# sleeve: (signal ticker, income ETF to hold, long-history covered-call fund for backtest)
SLEEVES = {
    "Tech":         ("QQQ",    "QDAY.NE", "QQCC.TO"),
    "US dividend":  ("NOBL",   "SDAY.NE", "ZWH.TO"),
    "Canada":       ("XIU.TO", "CDAY.NE", "ZWC.TO"),
    "Banks":        ("ZEB.TO", "BANK.TO", "ZWB.TO"),
    "Energy":       ("XEG.TO", "ENCL.TO", "ENCC.TO"),
    "Healthcare":   ("XLV",    "HHLE.TO", "HHL.TO"),
    "Utilities":    ("XUT.TO", "UTES.TO", "ZWU.TO"),
    "REITs":        ("XRE.TO", "RMAX.TO", "RMAX.TO"),
    "Bonds":        ("TLT",    "HPYT.TO", "HPYT.TO"),
    "Gold miners":  ("XGD.TO", "GLCC.TO", "GLCC.TO"),
    "Crypto":       ("BLOK",   "HBTE.NE", "HBTE.NE"),  # HBTE holds crypto stocks, so BLOK fits better than BTC
}
CASH_ETF = "CASH.TO"
MAX_POSITIONS = 4
MACD_FAST, MACD_SLOW, MACD_SIGNAL = 12, 26, 9
MA_WEEKS = 40
RANK_WEEKS = 26
MIN_YIELD = 13.0          # % - funds paying less are flagged in the report
HISTORY_START = "2010-01-01"  # fixed, so replaying history always gives the same positions
MAX_STALE_DAYS = 7

LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rotation_log.csv")
ET = ZoneInfo("America/Toronto")


def download_closes(tickers):
    """Dividend-adjusted daily closes. Raises if any ticker is missing."""
    tickers = sorted(set(tickers))
    px = yf.download(tickers, start=HISTORY_START, auto_adjust=True, progress=False)["Close"]
    for t in tickers:  # Yahoo occasionally drops one ticker from a batch: retry it alone
        if t not in px or px[t].dropna().empty:
            px[t] = yf.Ticker(t).history(start=HISTORY_START)["Close"].pipe(
                lambda s: s.set_axis(s.index.tz_localize(None)))
    missing = [t for t in tickers if px[t].dropna().empty]
    if missing:
        raise RuntimeError(f"No price data for {missing}")
    return px


def check_fresh(px, tickers):
    """A stale series would silently freeze a signal, so refuse to run on one."""
    today = pd.Timestamp(datetime.now(ET).date())
    stale = {t: str(px[t].last_valid_index().date()) for t in tickers
             if (today - px[t].last_valid_index()).days > MAX_STALE_DAYS}
    if stale:
        raise RuntimeError(f"Stale price data: {stale}")


def last_completed_friday(now=None):
    now = now or datetime.now(ET)
    friday = pd.Timestamp(now.date()) - pd.Timedelta(days=(now.weekday() - 4) % 7)
    if now.weekday() == 4 and now.time() < time(16, 15):
        friday -= pd.Timedelta(days=7)
    return friday


def indicators(weekly):
    macd = (weekly.ewm(span=MACD_FAST, adjust=False).mean()
            - weekly.ewm(span=MACD_SLOW, adjust=False).mean())
    hist = macd - macd.ewm(span=MACD_SIGNAL, adjust=False).mean()
    ma = weekly.rolling(MA_WEEKS).mean()
    return {"hist": hist, "ma": ma, "dist": (weekly / ma - 1) * 100,
            "mom": weekly.pct_change(RANK_WEEKS, fill_method=None) * 100}


def select_positions(weekly, available=None, max_positions=MAX_POSITIONS):
    """
    Replay the rules week by week. `weekly` has one column per sleeve.
    `available` (optional bool frame) marks when a sleeve could be bought.
    Returns a list of held sleeves per week.
    """
    ind = indicators(weekly)
    enter = (ind["hist"] > 0) & (weekly > ind["ma"])
    leave = (ind["hist"] < 0) & (weekly < ind["ma"])
    if available is not None:
        enter &= available
    held, path = [], []
    for wk in weekly.index:
        held = [s for s in held if not leave.at[wk, s]]
        ranked = ind["mom"].loc[wk][enter.loc[wk]].dropna().sort_values(ascending=False)
        for s in ranked.index:
            if len(held) >= max_positions:
                break
            if s not in held:
                held.append(s)
        path.append(list(held))
    return pd.Series(path, index=weekly.index)


def signal_frame(px):
    w = px[[v[0] for v in SLEEVES.values()]].ffill(limit=5).resample("W-FRI").last()
    w.columns = list(SLEEVES)
    return w


def fund_facts(ticker):
    """Run-rate yield (latest payout annualised) and 1-year price change, unadjusted."""
    h = yf.Ticker(ticker).history(period="1y", auto_adjust=False)
    if h.empty:
        return None
    px, div = float(h["Close"].iloc[-1]), h["Dividends"][h["Dividends"] > 0]
    if len(div) < 2:
        run_rate = float("nan")
    else:
        gap = np.median(np.diff(div.index.values).astype("timedelta64[D]").astype(int))
        run_rate = float(div.iloc[-1]) * (24 if gap < 22 else 12) / px * 100
    return {"price": px, "yield": run_rate, "px_1y": (px / float(h["Close"].iloc[0]) - 1) * 100}


def short(ticker):
    return ticker.split(".")[0]


def market_regime(weekly_sig, spy_weekly):
    """Risk gauge from SPY, QQQ and bonds: context for the report, not a trade rule."""
    frame = pd.DataFrame({"SPY": spy_weekly, "QQQ": weekly_sig["Tech"], "TLT": weekly_sig["Bonds"]})
    ind = indicators(frame)
    state = {}
    for t in frame:
        up_ma, up_macd = ind["dist"][t].iloc[-1] > 0, ind["hist"][t].iloc[-1] > 0
        state[t] = "UP" if up_ma and up_macd else "DOWN" if not up_ma and not up_macd else "MIXED"
    eq = [state["SPY"], state["QQQ"]]
    label = ("RISK-ON" if eq == ["UP", "UP"] else "RISK-OFF" if eq == ["DOWN", "DOWN"] else "NEUTRAL")
    return label, state


def build_report():
    signals = [v[0] for v in SLEEVES.values()] + ["SPY"]
    px = download_closes(signals)
    check_fresh(px, signals)
    weekly = signal_frame(px)
    spy = px["SPY"].ffill(limit=5).resample("W-FRI").last()
    cutoff = last_completed_friday()
    done = weekly.loc[:cutoff]

    path = select_positions(done)
    now, before = path.iloc[-1], path.iloc[-2]
    ind = indicators(done)
    regime, states = market_regime(done, spy.loc[:cutoff])
    forming = select_positions(weekly).iloc[-1] if weekly.index[-1] > cutoff else None

    log = pd.read_csv(LOG_FILE) if os.path.exists(LOG_FILE) else pd.DataFrame()
    week = str(done.index[-1].date())
    is_new = log.empty or week not in set(log["week_ending"].astype(str))

    etf = {s: v[1] for s, v in SLEEVES.items()}
    facts = {}
    for s in now:
        try:
            facts[s] = fund_facts(etf[s])
        except Exception as e:  # yield is informational, never block the signal on it
            print(f"[WARN] no fund data for {etf[s]}: {type(e).__name__}")
            facts[s] = None

    sells = [s for s in before if s not in now]
    buys = [s for s in now if s not in before]
    icon = {"RISK-ON": "🟢", "NEUTRAL": "🟡", "RISK-OFF": "🔴"}[regime]
    L = ["💵 DIVIDEND ETF ROTATION (weekly)",
         f"Signals from week ending {week}", "",
         f"{icon} Market: {regime}  (" + ", ".join(f"{k} {v}" for k, v in states.items()) + ")", ""]
    if sells or buys:
        L.append("🔔 ROTATE - new this week" if is_new else "🔁 Rotation from last Friday's close")
        L += [f"  SELL {short(etf[s])} ({s})" for s in sells]
        L += [f"  BUY {short(etf[s])} ({s})" for s in buys]
    else:
        L.append("✅ No change - keep holding")

    L += ["", f"TARGET ({MAX_POSITIONS} equal slots of {100 / MAX_POSITIONS:.0f}%)"]
    for s in now:
        f = facts[s]
        info = ""
        if f:
            info = f": yield {f['yield']:.1f}%, 1y price {f['px_1y']:+.1f}%"
            if f["yield"] < MIN_YIELD:
                info += f" ⚠️ under {MIN_YIELD:.0f}%"
        L.append(f"  {short(etf[s])} ({s}){info}")
    if len(now) < MAX_POSITIONS:
        L.append(f"  {short(CASH_ETF)}: {MAX_POSITIONS - len(now)} empty slot(s)")

    L += ["", "ALL SLEEVES (MACD / vs 40-week MA)"]
    for s in ind["mom"].iloc[-1].sort_values(ascending=False).index:
        h, h0, d = ind["hist"][s].iloc[-1], ind["hist"][s].iloc[-2], ind["dist"][s].iloc[-1]
        cross = " ⬆ crossed up" if h > 0 >= h0 else " ⬇ crossed down" if h < 0 <= h0 else ""
        dot = "🟢" if h > 0 and d > 0 else "🔴" if h < 0 and d < 0 else "🟡"
        L.append(f"{dot} {s} [{short(SLEEVES[s][0])}]: MACD {'+' if h > 0 else '-'}, {d:+.1f}%{cross}")

    if forming is not None and set(forming) != set(now):
        out = [short(etf[s]) for s in now if s not in forming]
        inn = [short(etf[s]) for s in forming if s not in now]
        L += ["", "👀 If this week closed today: " + "; ".join(
            x for x in (f"sell {', '.join(out)}" if out else "",
                        f"buy {', '.join(inn)}" if inn else "") if x) + " (not confirmed)"]
    L += ["", "Rule-based signal, not advice. Yield is the latest payout annualised, "
              "and can include return of capital."]

    row = {"week_ending": week, "regime": regime, "holdings": "|".join(short(etf[s]) for s in now),
           "sells": "|".join(short(etf[s]) for s in sells), "buys": "|".join(short(etf[s]) for s in buys)}
    charts = None
    try:  # a drawing problem must not stop the text signal
        charts = draw_charts(weekly.assign(SPY=spy, **bitcoin_weekly(weekly.index)), cutoff, now)
    except Exception as e:
        print(f"::warning::charts not drawn: {type(e).__name__}: {e}")
    return "\n".join(L), row, is_new, log, charts or []


# ------------------------------------------------------------------ charts

CHART_WEEKS = 78
CHARTS_PER_IMAGE = 4
BLUE, ORANGE, INK, INK2, GRID, BAR = "#257de0", "#f47230", "#191919", "#666666", "#e7e7e7", "#b8b8b8"
STATUS = {"up": ("#0aac23", "BUY ZONE"), "mixed": ("#fbb315", "MIXED"), "down": ("#dc3c3d", "SELL ZONE")}


def bitcoin_weekly(index):
    """Bitcoin for the charts only: HBTE trades on the BLOK signal. Optional, so never raises."""
    try:
        btc = download_closes(["BTC-USD"])["BTC-USD"].dropna()
        # Yahoo's bitcoin day ends at midnight UTC, after our Friday run. Use the previous
        # day's close so a completed week can't change after it is reported.
        return {"Bitcoin": btc.shift(1).resample("W-FRI").last().reindex(index)}
    except Exception as e:
        print(f"::warning::no bitcoin chart: {type(e).__name__}")
        return {}


def draw_charts(weekly, cutoff, held):
    """PNG images, 4 markets each: weekly price + 40-week MA, with MACD underneath.
    The status label uses completed weeks, like the text; a week in progress is a hollow dot."""
    ind = indicators(weekly)
    macd = (weekly.ewm(span=MACD_FAST, adjust=False).mean()
            - weekly.ewm(span=MACD_SLOW, adjust=False).mean())
    forming = weekly.index[-1] > cutoff

    def status(s):
        up_macd, up_ma = ind["hist"].at[cutoff, s] > 0, ind["dist"].at[cutoff, s] > 0
        return "up" if up_macd and up_ma else "down" if not up_macd and not up_ma else "mixed"

    info = {"SPY": "SPY - whole market", "Bitcoin": "BTC - Bitcoin (info only)"}
    order = sorted(weekly.columns, key=lambda s: (s in info, s not in held,
                                                  ["up", "mixed", "down"].index(status(s))))
    pages = [order[i:i + CHARTS_PER_IMAGE] for i in range(0, len(order), CHARTS_PER_IMAGE)]
    if len(pages) > 1 and len(pages[-1]) <= 2:  # a taller last image beats a nearly empty one
        pages[-2:] = [pages[-2] + pages[-1]]
    images = []
    for n, page in enumerate(pages, 1):
        rows = (len(page) + 1) // 2
        height = 1.96 + 4.52 * rows

        def from_top(inches):
            return 1 - inches / height

        fig = plt.figure(figsize=(10, height), dpi=130, facecolor="white")
        outer = fig.add_gridspec(rows, 2, left=.07, right=.975, top=from_top(1.52), bottom=.44 / height,
                                 hspace=.2, wspace=.17)
        for k, s in enumerate(page):
            inner = outer[k // 2, k % 2].subgridspec(2, 1, height_ratios=[2.1, 1], hspace=.08)
            ax, mx = fig.add_subplot(inner[0]), fig.add_subplot(inner[1])
            t = weekly.index[-CHART_WEEKS:]
            price, ma, m = weekly[s][t], ind["ma"][s][t], macd[s][t]
            ax.plot(t, price, color=BLUE, lw=2)
            ax.plot(t, ma, color=ORANGE, lw=2)
            mx.bar(t, ind["hist"][s][t], width=4.5, color=BAR)
            mx.plot(t, m, color=BLUE, lw=1.6)
            mx.plot(t, m - ind["hist"][s][t], color=ORANGE, lw=1.6)
            mx.axhline(0, color=INK2, lw=.8)
            for a, y in ((ax, price), (mx, m)):
                a.plot(t[-1], y.iloc[-1], "o", ms=7, mec=BLUE if forming else "white",
                       mfc="white" if forming else BLUE, mew=1.6, zorder=5)
                a.grid(axis="y", color=GRID, lw=.8)
                a.set_axisbelow(True)
                a.spines[["top", "right", "left"]].set_visible(False)
                a.spines["bottom"].set_color("#c2c2c2")
                a.tick_params(colors=INK2, labelsize=9, length=0)
                a.set_xlim(t[0], t[-1] + pd.Timedelta(days=14))
                a.yaxis.set_major_locator(plt.MaxNLocator(5 if a is ax else 3))
            ax.tick_params(labelbottom=False)
            mx.xaxis.set_major_locator(mdates.MonthLocator(bymonth=(1, 5, 9)))
            mx.xaxis.set_major_formatter(mdates.DateFormatter("%b %Y"))
            mx.text(.01, .97, "MACD", transform=mx.transAxes, fontsize=8, color=INK2, va="top")
            color, word = STATUS[status(s)]
            if s in info:
                head = info[s]
            else:
                head = f"{short(SLEEVES[s][0])} - {s} > {short(SLEEVES[s][1])}"
            ax.text(0, 1.105, head, transform=ax.transAxes, fontsize=12.5, weight="bold", color=INK)
            ax.plot(.012, 1.05, "o", ms=8, color=color, transform=ax.transAxes, clip_on=False)
            ax.text(.035, 1.05, f"{word}{', HOLDING' if s in held else ''}   "
                    f"{ind['dist'].at[cutoff, s]:+.1f}% vs MA", transform=ax.transAxes,
                    fontsize=10, color=INK2, va="center")
        fig.text(.07, from_top(.35), f"Weekly MA and MACD ({n} of {len(pages)})", fontsize=16, weight="bold", color=INK)
        note = f"Status from week ending {cutoff:%b %d, %Y}"
        fig.text(.07, from_top(.59), note + (". Hollow dot = this week, not finished" if forming else ""),
                 fontsize=10, color=INK2)
        keys = [plt.Line2D([], [], color=BLUE, lw=2, label="Price / MACD line"),
                plt.Line2D([], [], color=ORANGE, lw=2, label=f"{MA_WEEKS}-week MA / signal line"),
                plt.Rectangle((0, 0), 1, 1, color=BAR, label="MACD minus signal")]
        fig.legend(handles=keys, loc="upper left", bbox_to_anchor=(.062, from_top(.64)), ncol=3, frameon=False,
                   fontsize=10, labelcolor=INK2)
        buf = io.BytesIO()
        fig.savefig(buf, format="png")
        plt.close(fig)
        images.append(buf.getvalue())
    return images


def telegram_post(method, **kwargs):
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        raise RuntimeError("Telegram secrets are not set")
    try:
        r = requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}", timeout=60, **kwargs)
    except requests.RequestException as e:  # str(e) contains the token URL: don't print it
        raise RuntimeError(f"Telegram request failed: {type(e).__name__}") from None
    if not r.ok:
        raise RuntimeError(f"Telegram returned HTTP {r.status_code}")
    print(f"[OK] Telegram {method}")


def send_telegram(text):
    telegram_post("sendMessage", json={"chat_id": TELEGRAM_CHAT_ID, "text": text})


def send_charts(images):
    """All images as one album, so there is a single notification."""
    media = [{"type": "photo", "media": f"attach://c{i}"} for i in range(len(images))]
    telegram_post("sendMediaGroup", data={"chat_id": TELEGRAM_CHAT_ID, "media": json.dumps(media)},
                  files={f"c{i}": (f"c{i}.png", img, "image/png") for i, img in enumerate(images)})


# ------------------------------------------------------------------ backtest

def stats(r):
    eq = (1 + r).cumprod()
    return {"CAGR%": 100 * (eq.iloc[-1] ** (52 / len(r)) - 1), "Vol%": 100 * r.std() * 52 ** .5,
            "Ret/Vol": r.mean() / r.std() * 52 ** .5, "MaxDD%": 100 * (eq / eq.cummax() - 1).min()}


def simulate(weekly, fund_ret, start, max_positions=MAX_POSITIONS, cost=0.0015, cash_yield=0.02):
    """Friday signal earns the FOLLOWING week's fund return. cost = per side, per dollar traded."""
    path = select_positions(weekly, fund_ret.notna(), max_positions)
    w = pd.DataFrame(0.0, index=weekly.index, columns=weekly.columns)
    for wk, held in path.items():
        w.loc[wk, held] = 1 / max_positions
    w = w.shift(1).fillna(0).loc[start:]
    trades = w.diff().abs().fillna(0)
    r = ((w * fund_ret.loc[start:].fillna(0)).sum(axis=1)
         + (1 - w.sum(axis=1)) * cash_yield / 52 - trades.sum(axis=1) * cost)
    entries = (w.diff() > 0).sum().sum() / (len(w) / 52)
    held_weeks = (w > 0).sum().sum() / max((w.diff() > 0).sum().sum(), 1)
    return r, {"Buys/yr": entries, "AvgHoldWks": held_weeks, "Cash%": 100 * (1 - w.sum(axis=1)).mean()}


def backtest():
    px = download_closes([t for v in SLEEVES.values() for t in v] + ["SPY"])
    weekly = signal_frame(px).loc[:last_completed_friday()]
    allw = px.ffill(limit=5).resample("W-FRI").last().loc[:weekly.index[-1]]
    ret = allw.pct_change(fill_method=None)
    for title, i, start in [("Covered-call funds with long history", 2, "2015-01-01"),
                            ("Underlying index ETFs (no covered calls)", 0, "2014-12-01"),
                            ("The actual ETFs traded (short sample)", 1, "2025-08-01")]:
        fr = pd.DataFrame({s: ret[v[i]] for s, v in SLEEVES.items()})
        rows = {}
        for n in (3, 4, 5):
            r, extra = simulate(weekly, fr, start, n)
            rows[f"Rotation, {n} slots"] = {**stats(r), **extra}
            if n == MAX_POSITIONS and i != 1:
                mid = r.index[len(r) // 2]
                halves = {"1st half": slice(None, mid), "2nd half": slice(mid, None)}
        hold = fr.loc[start:].mean(axis=1)
        rows["Hold all sleeves equally"] = stats(hold)
        rows["Hold SPY"] = stats(ret["SPY"].loc[start:])
        print(f"\n=== {title}, from {start}")
        print(pd.DataFrame(rows).T.round(2).to_string(na_rep="-"))
        if i != 1:
            r, _ = simulate(weekly, fr, start)
            for k, sl in halves.items():
                a, b = stats(r.loc[sl]), stats(hold.loc[sl])
                print(f"  {k}: rotation {a['CAGR%']:.1f}% / DD {a['MaxDD%']:.1f}%"
                      f"  vs hold-all {b['CAGR%']:.1f}% / DD {b['MaxDD%']:.1f}%")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-telegram", action="store_true")
    ap.add_argument("--backtest", action="store_true")
    ap.add_argument("--save-charts", metavar="DIR")
    args = ap.parse_args()
    if args.backtest:
        return backtest()
    text, row, is_new, log, charts = build_report()
    print(text)
    if args.save_charts:
        os.makedirs(args.save_charts, exist_ok=True)
        for i, img in enumerate(charts, 1):
            with open(os.path.join(args.save_charts, f"rotation_{i}.png"), "wb") as f:
                f.write(img)
    if not args.no_telegram:
        send_telegram(text)
        if charts:
            try:
                send_charts(charts)
            except RuntimeError as e:  # the signal is already out: still log it
                print(f"::warning::charts not sent: {e}")
    if is_new:  # logged after sending, so a failed send still alerts as new next run
        pd.concat([log, pd.DataFrame([row])], ignore_index=True).to_csv(LOG_FILE, index=False)


if __name__ == "__main__":
    main()
