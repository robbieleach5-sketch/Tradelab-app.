#!/usr/bin/env python3
"""Alpaca IEX intraday educational paper engine. No broker orders."""
import json, os, urllib.request, urllib.parse
# Works both as python scripts/paper_engine.py in Actions and as
# a package import under unittest.
if __package__:
    from . import cfd_proxy_paper, alpaca_data
else:
    import cfd_proxy_paper, alpaca_data
from datetime import datetime, timezone
from pathlib import Path

SYMBOLS = {
    "TSLA": "tsla.us",
    "INO": "ino.us",
    "NVDA": "nvda.us",
    "AAPL": "aapl.us",
    "MSFT": "msft.us",
    "AMZN": "amzn.us",
    "GOOGL": "googl.us",
    "META": "meta.us",
    "AVGO": "avgo.us",
    "AMD": "amd.us",
    "NFLX": "nflx.us",
    "PLTR": "pltr.us",
    "CRWD": "crwd.us",
    "NET": "net.us",
    "ORCL": "orcl.us",
    "CRM": "crm.us",
    "ADBE": "adbe.us",
    "INTC": "intc.us",
    "MU": "mu.us",
    "QCOM": "qcom.us",
    "TXN": "txn.us",
    "AMAT": "amat.us",
    "LRCX": "lrcx.us",
    "KLAC": "klac.us",
    "PANW": "panw.us",
    "NOW": "now.us",
    "UBER": "uber.us",
    "SHOP": "shop.us",
    "COIN": "coin.us",
    "PYPL": "pypl.us",
    "SQ": "xyz.us",
    "JPM": "jpm.us",
    "BAC": "bac.us",
    "GS": "gs.us",
    "MS": "ms.us",
    "V": "v.us",
    "MA": "ma.us",
    "BRK.B": "brk-b.us",
    "UNH": "unh.us",
    "JNJ": "jnj.us",
    "LLY": "lly.us",
    "ABBV": "abbv.us",
    "XOM": "xom.us",
    "CVX": "cvx.us",
    "CAT": "cat.us",
    "DE": "de.us",
    "WMT": "wmt.us",
    "COST": "cost.us",
    "SPY": "spy.us",
    "QQQ": "qqq.us",
    "IWM": "iwm.us",
}
# A focused, diversified paper-trading watchlist is revisited much more
# often than the previous ~50-name full-universe rotation. These names are
# hypotheses to test, NOT proven winning stocks or live recommendations.
INO_PAPER_TICKER = "INO"
INO_PAPER_FIRST_DAY_US = "2026-11-02"
INO_PAPER_LAST_DAY_US = "2026-11-03"
# One-off educational paper request. Only scan / enter on verified US session bars;
# expiry prevents the bot treating an old biotech catalyst as an evergreen signal.
FOCUS_SYMBOLS = (
    "NVDA", "TSLA", "AMD", "META", "MSFT", "AAPL", "AMZN", "AVGO",
    "PLTR", "MU", "CRWD", "JPM", "XOM", "CAT", "UNH", "COST",
)
# UK large-caps are monitored only when a licensed intraday London feed
# is explicitly enabled. Twelve Data Basic does NOT offer live UK coverage.
UK_FOCUS_SYMBOLS = ("SHEL", "AZN", "HSBA", "ULVR", "BARC", "LLOY", "VOD", "BP.")
UK_CANDIDATES_PER_SCAN = 5
FOREX_SYMBOLS = ("GBP/USD", "EUR/USD")
FOREX_CANDIDATES_PER_SCAN = 2
FX_STOP_PCT = 0.0015
FX_TARGET_PCT = 0.0025
# Indicative FX mid prices are not executable; approximate round-trip spreads,
# slippage and fees via a 0.04% notional cost. No FX leverage is simulated.
FX_ROUND_TRIP_COST_RATE = 0.0004
CANDIDATES_PER_SCAN = 5
MAX_API_SYMBOLS_PER_SCAN = 8
MAX_OPEN_POSITIONS = 4
MAX_POSITION_GBP = 2500.0  # Paper-only exposure cap after the £10,000 virtual funding test.
MAX_POSITION_BALANCE_FRACTION = 0.25
MAX_ENTRIES_PER_SYMBOL = 2
REENTRY_COOLDOWN_MINUTES = 30
# Trim only oversized pre-existing positions, and only at a verified fresh
# completed market candle. Preserve their stop/target for the remaining qty.
LEGACY_POSITION_CAP_GBP = 200.0
MAX_DAILY_ENTRIES = 8  # Paper-only; do not bypass signal or data freshness filters.
DAILY_LOSS_LIMIT_GBP = 100.0  # Paper-only daily realised loss pause.
STATE = Path("data/paper_state.json")
RISK_GBP = 25.0  # Planned risk per paper entry; gaps and fees can exceed it.
START_GBP = 1000.0
STOP_PCT = 0.01
TARGET_PCT = 0.02  # Paper target >= 2x the fixed 1% stop; still not guaranteed.
# Early cash-out on a fresh completed 5-minute equity candle (+0.6% gross).
# Protective stop or original target always gets priority if touched first.
EQUITY_PROFIT_BANK_PCT = 0.006
# Fixed conversion assumption, NOT a live FX rate.
USD_PER_GBP = 1.33

def load_state():
    if STATE.exists():
        try:
            s = json.loads(STATE.read_text())
            if isinstance(s.get("positions"), dict) and isinstance(s.get("trades"), list):
                return s
        except (ValueError, OSError):
            pass
    return {"cash_gbp": START_GBP, "positions": {}, "trades": [], "last_processed": {}}

def mark_quote_freshness(quotes, now):
    """Flag cached market prices as current only within the 25-minute bar window.

    This flag describes the age of a quote, not an executable market price.
    Old cached quotes stay in history but must not appear current in the app.
    """
    for quote in quotes.values():
        try:
            stamp = datetime.fromisoformat(quote["date"])
            if stamp.tzinfo is None:
                quote["is_fresh"] = False
                continue
            age = (now - stamp.astimezone(timezone.utc)).total_seconds()
            quote["is_fresh"] = 0 <= age <= 25 * 60
        except (TypeError, ValueError, KeyError, AttributeError):
            quote["is_fresh"] = False


def us_data_provider():
    provider = os.environ.get("TRADELAB_US_DATA_PROVIDER", "").strip().lower() or "twelve"
    if provider not in ("twelve", "alpaca"):
        raise ValueError("TRADELAB_US_DATA_PROVIDER must be twelve or alpaca")
    return provider


def intraday_prices(ticker, market="US"):
    """Five-minute bars for US shares, or licensed LSE intraday UK shares.

    UK prices are normalized to GBP per share. UK prices in GBX are pence,
    which must be divided by 100; never treat GBX figures as pounds.
    Missing permissions, wrong venue, stale dates or missing volumes cannot
    open a virtual trade.
    """
    from zoneinfo import ZoneInfo
    if market == "US" and us_data_provider() == "alpaca":
        return alpaca_data.prices(ticker)
    key = os.environ.get("TWELVE_DATA_API_KEY")
    if not key:
        raise RuntimeError("Missing GitHub Actions secret TWELVE_DATA_API_KEY")
    if market not in ("US", "UK", "FX", "GOLD"):
        raise ValueError("Unsupported exchange")
    tz_name = "Europe/London" if market == "UK" else "UTC" if market in ("FX", "GOLD") else "America/New_York"
    params = {"symbol": ticker, "interval": "5min",
              "outputsize": 90, "timezone": tz_name}
    if market == "UK":
        params["exchange"] = "LSE"
    req = urllib.request.Request(
        "https://api.twelvedata.com/time_series?" + urllib.parse.urlencode(params),
        headers={"Authorization": "apikey " + key, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as response:
        payload = json.load(response)
    if payload.get("status") == "error" or "values" not in payload:
        raise ValueError("Twelve Data: " + str(payload.get("message", "No bars returned"))[:130])
    multiplier = 1.0
    if market in ("FX", "GOLD"):
        provider_symbol = str((payload.get("meta") or {}).get("symbol") or "")
        if (market == "GOLD" and not provider_symbol) or (provider_symbol and provider_symbol.upper() != ticker.upper()):
            raise ValueError("Provider returned a missing or different instrument symbol")
    if market == "UK":
        meta = payload.get("meta") or {}
        venue = str(meta.get("exchange") or "").lower()
        if str(meta.get("mic_code") or "").upper() != "XLON" and "london" not in venue and venue != "lse":
            raise ValueError("UK data rejected: provider did not confirm London Stock Exchange")
        raw_currency = str(meta.get("currency") or "")
        if raw_currency in ("GBX", "GBp", "GBpence", "GB PENCE"):
            multiplier = 0.01
        elif raw_currency != "GBP":
            raise ValueError("UK data rejected: unsupported or missing price currency")
    rows = []
    tz = ZoneInfo(tz_name)
    for item in payload["values"]:
        try:
            stamp = datetime.strptime(item["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz)
            o, h, low, close = (float(item[k]) * multiplier for k in ("open", "high", "low", "close"))
            from math import isfinite
            if all(isfinite(v) and v > 0 for v in (o, h, low, close)) and low <= min(o, close) <= max(o, close) <= h:
                rows.append({"timestamp": int(stamp.timestamp()), "open": o,
                             "high": h, "low": low, "close": close,
                             "volume": float(item.get("volume") or 0)})
        except (KeyError, ValueError, TypeError):
            continue
    rows.sort(key=lambda x: x["timestamp"])
    if not rows:
        raise ValueError("No valid Twelve Data bars")
    return rows


def selected_uk_candidates(now, positions):
    """Rotate a small LSE watchlist without ever requesting duplicate tickers."""
    slot = int(now.timestamp() // 900)
    start = (slot * UK_CANDIDATES_PER_SCAN) % len(UK_FOCUS_SYMBOLS)
    return [
        UK_FOCUS_SYMBOLS[(start + step) % len(UK_FOCUS_SYMBOLS)]
        for step in range(len(UK_FOCUS_SYMBOLS))
        if UK_FOCUS_SYMBOLS[(start + step) % len(UK_FOCUS_SYMBOLS)] not in positions
    ][:UK_CANDIDATES_PER_SCAN]


def ino_request_status(now, state):
    """No invented fills: derive the one-shot's status from actual virtual trades."""
    from zoneinfo import ZoneInfo
    session = now.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    if session < INO_PAPER_FIRST_DAY_US:
        return "awaiting_date"
    if INO_PAPER_TICKER in state.get("positions", {}):
        return "virtual_position_open"
    if any(
        t.get("ticker") == INO_PAPER_TICKER
        and (ny_trade_date(t.get("entry_date")) is not None)
        and INO_PAPER_FIRST_DAY_US <= ny_trade_date(t.get("entry_date")).isoformat() <= INO_PAPER_LAST_DAY_US
        for t in state.get("trades", [])
    ):
        return "paper_trade_completed"
    if session > INO_PAPER_LAST_DAY_US:
        return "expired_without_entry"
    return "queued_for_confirmed_us_breakout"


def assess_ino_opening_breakout(completed, now):
    """Require the first 15-minute US opening range before an INO long paper entry."""
    from zoneinfo import ZoneInfo
    ny = ZoneInfo("America/New_York")
    local_now = now.astimezone(ny)
    if (local_now.hour, local_now.minute) < (9, 50):
        return False, "ino_opening_range_wait"
    session_date = local_now.date()
    opening = {}
    for bar in completed:
        local = datetime.fromtimestamp(bar["timestamp"], timezone.utc).astimezone(ny)
        if local.date() == session_date and (local.hour, local.minute) in ((9, 30), (9, 35), (9, 40)):
            opening[(local.hour, local.minute)] = bar
    if len(opening) != 3:
        return False, "ino_opening_range_missing"
    last_local = datetime.fromtimestamp(completed[-1]["timestamp"], timezone.utc).astimezone(ny)
    if last_local.date() != session_date or (last_local.hour, last_local.minute) < (9, 45):
        return False, "ino_latest_bar_not_after_opening_range"
    eligible, reason = assess_breakout(completed)
    if not eligible:
        return False, reason
    if completed[-1]["close"] <= max(b["high"] for b in opening.values()):
        return False, "ino_below_opening_range_high"
    return True, "confirmed_ino_opening_range_breakout"


def select_active_watchlist(now, positions, us_active, uk_active, fx_active=False, scan_state=None):
    """Prioritize open positions, then rotate candidates within eight API credits.

    FX and US/UK equities are allocated slots fairly when their sessions overlap.
    """
    opened = [
        ticker for ticker, pos in positions.items()
        if (ticker in FOREX_SYMBOLS and fx_active)
        or (ticker in UK_FOCUS_SYMBOLS and uk_active)
        or (ticker not in FOREX_SYMBOLS and ticker not in UK_FOCUS_SYMBOLS and us_active)
    ]
    if len(opened) >= MAX_API_SYMBOLS_PER_SCAN:
        return opened[:MAX_API_SYMBOLS_PER_SCAN]
    remaining = MAX_API_SYMBOLS_PER_SCAN - len(opened)
    us_open = {k: v for k, v in positions.items()
               if k not in FOREX_SYMBOLS and k not in UK_FOCUS_SYMBOLS}
    # Use spare credit capacity for a wider rotating US sample. The default
    # selected_watchlist() behaviour remains unchanged for existing callers.
    us_candidates = [
        ticker for ticker in selected_watchlist(
            now, us_open, candidate_limit=MAX_API_SYMBOLS_PER_SCAN)
        if ticker not in positions
    ] if us_active else []
    uk_candidates = selected_uk_candidates(now, positions) if uk_active else []
    fx_candidates = [s for s in FOREX_SYMBOLS if s not in positions] if fx_active else []
    cfd = (scan_state or {}).get("cfd_paper", {})
    # An OPEN isolated CFD proxy must be checked at every scan so its stop
    # can be settled. Do not permanently pin unheld CFD symbols: they used
    # to consume two slots on every scan, crowding out other candidates.
    us_priority = [
        symbol for symbol in cfd.get("positions", {})
        if symbol in (*cfd_proxy_paper.PROXY_SYMBOLS, cfd_proxy_paper.GOLD_SYMBOL) and symbol not in positions
    ] if us_active else []
    # Check the ORB universe each opening-window scan within the same API budget.
    from zoneinfo import ZoneInfo
    ny_orb = now.astimezone(ZoneInfo("America/New_York"))
    if us_active and (9, 35) <= (ny_orb.hour, ny_orb.minute) < (11, 0):
        us_priority += [symbol for symbol in cfd_proxy_paper.PROXY_SYMBOLS
                        if symbol not in positions and symbol not in us_priority]
    # Ensure the user-requested one-shot is checked every US scan while pending.
    # It occupies a normal API slot: the eight-credit budget is unchanged.
    special = ([INO_PAPER_TICKER] if us_active
               and ino_request_status(now, scan_state or {}) == "queued_for_confirmed_us_breakout"
               and INO_PAPER_TICKER not in positions else [])
    # Monitor every FX pair when possible. Spare credits support other exchanges.
    # Gold and its dollar proxy share the existing eight-request budget.
    # Held demo positions precede new gold candidates and FX candidates.
    gold_candidates = ([cfd_proxy_paper.GOLD_SYMBOL, "EUR/USD"]
                       if us_active and os.environ.get("TWELVE_DATA_API_KEY") else [])
    held_demo = [s for s in us_priority if s in cfd.get("positions", {})]
    chosen = []
    for symbol in held_demo + gold_candidates + fx_candidates[:FOREX_CANDIDATES_PER_SCAN]:
        if symbol not in opened and symbol not in chosen and len(chosen) < remaining:
            chosen.append(symbol)
    for candidate_list, cap in ((special, MAX_API_SYMBOLS_PER_SCAN),
                                 (us_priority, MAX_API_SYMBOLS_PER_SCAN),
                                 (uk_candidates, 2 if us_active else UK_CANDIDATES_PER_SCAN),
                                 (us_candidates, MAX_API_SYMBOLS_PER_SCAN),
                                 (uk_candidates, UK_CANDIDATES_PER_SCAN)):
        for symbol in candidate_list[:cap]:
            if len(chosen) >= remaining:
                break
            if symbol not in chosen:
                chosen.append(symbol)
    return opened + chosen[:remaining]


def selected_watchlist(now, positions, candidate_limit=CANDIDATES_PER_SCAN):
    """Monitor open positions first, then rotate entry candidates.

    Normal callers get the usual five new names. Shared FX/US scheduling
    may request enough candidates to fill unused API slots, never >8 total.
    """
    universe = FOCUS_SYMBOLS
    slot = int(now.timestamp() // 900)
    start = (slot * CANDIDATES_PER_SCAN) % len(universe)
    opened = list(positions)[:MAX_OPEN_POSITIONS]
    candidates = []
    for step in range(len(universe)):
        ticker = universe[(start + step) % len(universe)]
        if ticker not in positions and ticker not in candidates:
            candidates.append(ticker)
        if len(candidates) >= min(candidate_limit, MAX_API_SYMBOLS_PER_SCAN - len(opened)):
            break
    return opened + candidates



def assess_early_warning(completed):
    """Research-only near-breakout setup on completed five-minute equity bars.

    Not a confirmed breakout, trade instruction, or automatic order signal.
    Requires 50 preceding closes and 20 valid prior volume bars.
    """
    if len(completed) < 51:
        return None
    previous, bar = completed[:-1], completed[-1]
    try:
        close = float(bar["close"])
        mean20 = sum(float(b["close"]) for b in previous[-20:]) / 20
        mean50 = sum(float(b["close"]) for b in previous[-50:]) / 50
        level = max(float(b["high"]) for b in previous[-15:])
        volumes = [float(b["volume"]) for b in previous[-20:]]
        volume = float(bar["volume"])
        tight_bars = previous[-6:] + [bar]
        recent_range = max(float(b["high"]) for b in tight_bars) - min(float(b["low"]) for b in tight_bars)
        higher_lows = min(float(b["low"]) for b in previous[-3:]) > min(
            float(b["low"]) for b in previous[-6:-3]
        )
    except (KeyError, ValueError, TypeError, ZeroDivisionError):
        return None
    if (min(close, level, mean20, mean50, volume, *volumes) <= 0
            or not (mean20 > mean50 and close > mean20)
            or not (0.995 * level <= close < level)
            or volume < 1.2 * (sum(volumes) / len(volumes))
            or recent_range > close * 0.02
            or not higher_lows):
        return None
    return {
        "status": "near_resistance_research_only",
        "trigger_price": round(level, 4),
        "distance_to_trigger_pct": round((level / close - 1) * 100, 3),
        "volume_multiple": round(volume / (sum(volumes) / len(volumes)), 2),
    }

def assess_breakout(completed, market="US"):
    """Conservative research-only confirmed breakout on completed five-minute bars.

    Requires a 15-bar high break, 2x relative volume, strong closing candle,
    price above session VWAP, and a 2:1 fixed target-to-stop ratio.
    These filters are hypotheses for forward paper testing, not a proven edge.
    """
    from zoneinfo import ZoneInfo
    previous = completed[:-1]
    if len(previous) < 50:
        return False, "insufficient_history"
    bar = completed[-1]
    last20 = sum(b["close"] for b in previous[-20:]) / 20
    last50 = sum(b["close"] for b in previous[-50:]) / 50
    breakout_level = max(b["high"] for b in previous[-15:])
    volumes = [b.get("volume", 0) for b in previous[-20:]]
    if len(volumes) != 20 or any(v <= 0 for v in volumes) or bar.get("volume", 0) <= 0:
        return False, "missing_volume"
    if not (last20 > last50 and bar["close"] > last20):
        return False, "trend_not_confirmed"
    if bar["close"] <= breakout_level:
        return False, "no_15bar_breakout"
    avg_volume = sum(volumes) / 20
    if bar["volume"] < 2.0 * avg_volume:
        return False, "insufficient_breakout_volume"
    if bar["close"] > breakout_level * 1.005:
        return False, "breakout_too_extended"
    candle_range = bar["high"] - bar["low"]
    if candle_range <= 0 or (bar["close"] - bar["low"]) / candle_range < 0.75:
        return False, "weak_breakout_candle"
    if TARGET_PCT < 2.0 * STOP_PCT:
        return False, "reward_risk_below_2"
    # A valid session VWAP must use same-day bars, not yesterday's prices.
    # US equities use NY trading dates; UK equities use London dates.
    ticker_tz = ZoneInfo("Europe/London" if market == "UK" else "America/New_York")
    try:
        session_date = datetime.fromtimestamp(bar["timestamp"], timezone.utc).astimezone(ticker_tz).date()
        session_bars = [
            b for b in completed
            if datetime.fromtimestamp(b["timestamp"], timezone.utc).astimezone(ticker_tz).date() == session_date
        ]
        # At least three completed bars after opening; no stale VWAP carry-over.
        if len(session_bars) < 3 or any(b.get("volume", 0) <= 0 for b in session_bars):
            return False, "insufficient_session_vwap"
        total_volume = sum(b["volume"] for b in session_bars)
        vwap = sum(((b["high"] + b["low"] + b["close"]) / 3) * b["volume"] for b in session_bars) / total_volume
    except (KeyError, TypeError, ValueError, ZeroDivisionError, OverflowError):
        return False, "invalid_session_vwap"
    if bar["close"] <= vwap:
        return False, "below_session_vwap"
    return True, "qualified_breakout_2x_volume_vwap_2r"

def assess_forex_breakout(completed):
    """Exploratory FX momentum breakout without fabricated spot-FX volume."""
    previous = completed[:-1]
    if len(previous) < 50:
        return False, "fx_insufficient_history"
    bar = completed[-1]
    mean20 = sum(x["close"] for x in previous[-20:]) / 20
    mean50 = sum(x["close"] for x in previous[-50:]) / 50
    level = max(x["high"] for x in previous[-12:])
    if not (mean20 > mean50 and bar["close"] > mean20):
        return False, "fx_trend_not_confirmed"
    if bar["close"] <= level:
        return False, "fx_no_breakout"
    if bar["close"] > level * 1.0015:
        return False, "fx_chase_filter"
    # Ignore flat/inactive markets; volume is not reliably available for spot FX.
    mean_range = sum((x["high"] - x["low"]) / x["close"] for x in previous[-10:]) / 10
    if mean_range < 0.00015:
        return False, "fx_low_volatility"
    return True, "qualified_fx_breakout"


def settle_open_position(state, ticker, completed):
    """Settle the FIRST stop/target touch across ALL newly observed 5m bars.

    Scheduled scans are around 15 minutes apart, so the latest bar alone
    cannot reliably tell whether an open position hit its stop in between.
    This replays completed bars oldest first; it never retroactively opens
    a new trade based on an intermediate candle.
    """
    position = state["positions"].get(ticker)
    if not position:
        return False

    previous_timestamp = state["last_processed_intraday"].get(ticker, 0)
    try:
        entry_time = datetime.fromisoformat(position["date"])
        if entry_time.tzinfo is None:
            entry_time = entry_time.replace(tzinfo=timezone.utc)
        entry_timestamp = int(entry_time.timestamp())
    except (ValueError, TypeError, KeyError):
        entry_timestamp = 0  # Legacy position without a parseable entry time.

    for candle in completed:
        if candle["timestamp"] <= max(previous_timestamp, entry_timestamp):
            continue
        stop_hit = candle["low"] <= position["stop_usd"]
        target_hit = candle["high"] >= position["target_usd"]
        if not stop_hit and not target_hit:
            # Bank small, confirmed equity profits instead of holding for
            # distant targets; never use this for spot forex positions.
            if position.get("asset_class", "equity") != "equity":
                continue
            if candle["close"] < position["entry_usd"] * (1 + EQUITY_PROFIT_BANK_PCT):
                continue
            exit_price, reason = candle["close"], "early_profit_bank"
        else:
            # If both touched, assume stop first. Account for adverse open gaps.
            reason = "stop" if stop_hit else "target"
            exit_price = position["stop_usd"] if stop_hit else position["target_usd"]
            if candle["open"] < position["stop_usd"]:
                exit_price, reason = candle["open"], "gap below stop"
            elif candle["open"] > position["target_usd"]:
                exit_price, reason = candle["open"], "gap above target"

        conversion = 1.0 if position.get("currency") == "GBP" else USD_PER_GBP
        pnl = (exit_price - position["entry_usd"]) * position["qty"] / conversion
        if position.get("asset_class") == "forex":
            # The quote is a mid, not an executable bid/ask; penalize round trip.
            costs = position["entry_usd"] * position["qty"] / conversion * FX_ROUND_TRIP_COST_RATE
        else:
            costs = (exit_price + position["entry_usd"]) * position["qty"] / conversion * 0.001
        if position.get("currency") == "GBP" and position.get("asset_class") != "forex":
            # Conservative approximation of UK share stamp duty on purchases.
            costs += position["entry_usd"] * position["qty"] * 0.005
        pnl = round(pnl - costs, 2)
        state["cash_gbp"] = round(state["cash_gbp"] + pnl, 2)
        exit_time = datetime.fromtimestamp(candle["timestamp"], timezone.utc).isoformat()
        state["trades"].append({
            "ticker": ticker, "entry_date": position["date"],
            "exit_date": exit_time, "entry_usd": position["entry_usd"],
            "exit_usd": exit_price, "qty": position["qty"],
            "pnl_gbp": pnl, "reason": reason,
            "currency": position.get("currency", "USD"),
            "asset_class": position.get("asset_class", "equity"),
        })
        del state["positions"][ticker]
        state["events"].append(exit_time + " " + ticker + " closed " + reason)
        return True
    return False

def rebalance_legacy_position(state, ticker, completed, now):
    """Partially close oversized historical US paper positions at a fresh bar.

    Do not manufacture cash by rewriting old entry sizes, sell at yesterday's
    close, or claim any realised P/L until a fresh completed candle exists.
    The existing stop/target must be checked before this optional trim.
    """
    position = state["positions"].get(ticker)
    if not position or position.get("currency", "USD") != "USD":
        return False
    if position.get("asset_class") == "forex" or position.get("rebalance_done"):
        return False
    original_qty = position["qty"]
    entry = position["entry_usd"]
    allocated = entry * original_qty / USD_PER_GBP
    if allocated <= MAX_POSITION_GBP:
        return False
    remaining_qty = round(LEGACY_POSITION_CAP_GBP * USD_PER_GBP / entry, 5)
    sale_qty = round(original_qty - remaining_qty, 5)
    if sale_qty <= 0 or not completed:
        return False
    bar = completed[-1]
    from datetime import timedelta
    if not timedelta(minutes=5) <= now - datetime.fromtimestamp(bar["timestamp"], timezone.utc) <= timedelta(minutes=25):
        return False
    exit_price = bar["close"]
    cost = (entry + exit_price) * sale_qty / USD_PER_GBP * 0.001
    pnl = round((exit_price - entry) * sale_qty / USD_PER_GBP - cost, 2)
    exit_date = datetime.fromtimestamp(bar["timestamp"], timezone.utc).isoformat()
    position["qty"] = remaining_qty
    position["rebalance_done"] = True
    state["cash_gbp"] = round(state["cash_gbp"] + pnl, 2)
    state["trades"].append({
        "ticker": ticker, "entry_date": position["date"],
        "exit_date": exit_date, "entry_usd": entry,
        "exit_usd": exit_price, "qty": sale_qty,
        "pnl_gbp": pnl, "reason": "legacy_position_partial_trim",
        "currency": "USD", "asset_class": "equity",
    })
    state["events"].append(exit_date + " " + ticker + " reduced to free virtual capital")
    return True


def ny_trade_date(value):
    """Resolve ISO timestamps to the US stock-market session day."""
    from zoneinfo import ZoneInfo
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(ZoneInfo("America/New_York")).date()
    except (TypeError, ValueError):
        return None


def daily_limits(state, session_day):
    """Count today's simulated entries and realized P/L, including older holds."""
    trades = state.get("trades", [])
    positions = state.get("positions", {})
    today_closed_entries = [t for t in trades if ny_trade_date(t.get("entry_date")) == session_day]
    today_open_entries = [
        ticker for ticker, position in positions.items()
        if ny_trade_date(position.get("date")) == session_day
    ]
    traded_today = {t.get("ticker") for t in today_closed_entries} | set(today_open_entries)
    realized = sum(
        float(t.get("pnl_gbp") or 0) for t in trades
        if ny_trade_date(t.get("exit_date")) == session_day
    )
    return len(today_closed_entries) + len(today_open_entries), round(realized, 2), traded_today


def reentry_block_reason(state, ticker, bar_time):
    """Allow a fresh signal after cooldown; never replay a pre-exit candle."""
    closed = [t for t in state.get("trades", []) if t.get("ticker") == ticker]
    entries = {t.get("entry_date") for t in closed
               if ny_trade_date(t.get("entry_date")) == ny_trade_date(bar_time.isoformat())}
    if len(entries) >= MAX_ENTRIES_PER_SYMBOL:
        return "symbol_daily_entry_limit"
    for trade in closed:
        try:
            exited = datetime.fromisoformat(trade["exit_date"])
            if exited.tzinfo is None:
                exited = exited.replace(tzinfo=timezone.utc)
            if (bar_time - exited).total_seconds() < REENTRY_COOLDOWN_MINUTES * 60:
                return "reentry_cooldown"
        except (ValueError, TypeError, KeyError):
            return "unverified_previous_exit"
    return None



def publish_capital_summary(state):
    """Separate virtual deposits from actual historical simulated trade P/L."""
    deposits = state.get("virtual_deposits", [])
    if not isinstance(deposits, list):
        deposits = []
    amounts = [float(d.get("amount_gbp", 0)) for d in deposits if isinstance(d, dict)]
    topups = round(sum(amounts), 2)
    realized = round(sum(float(t.get("pnl_gbp") or 0) for t in state.get("trades", [])), 2)
    initial = float(state.get("starting_balance_gbp", START_GBP))
    cash = round(float(state["cash_gbp"]), 2)
    state["capital_summary"] = {
        "initial_virtual_funding_gbp": round(initial, 2),
        "additional_virtual_deposits_gbp": topups,
        "total_virtual_funding_gbp": round(initial + topups, 2),
        "realized_trading_pnl_gbp": realized,
        "cash_balance_gbp": cash,
        "reconciliation_difference_gbp": round(cash - (initial + topups + realized), 2),
        "account_type": "SIMULATED_PAPER_ONLY_NO_REAL_MONEY",
    }

def publish_risk_status(state, session_day):
    """Expose reasons the paper engine cannot open trades today."""
    publish_capital_summary(state)
    entries, realized, _ = daily_limits(state, session_day)
    committed = sum(
        p["entry_usd"] * p["qty"] /
        (1.0 if p.get("currency") == "GBP" else USD_PER_GBP)
        for p in state.get("positions", {}).values()
    )
    available = round(max(0.0, state["cash_gbp"] - committed), 2)
    hit_daily_stop = realized <= -DAILY_LOSS_LIMIT_GBP
    hit_entry_cap = entries >= MAX_DAILY_ENTRIES
    state["risk_status"] = {
        "date_us": session_day.isoformat(),
        "daily_realized_pnl_gbp": realized,
        "entries_today": entries,
        "daily_loss_halt": hit_daily_stop,
        "daily_entry_cap_reached": hit_entry_cap,
        "available_virtual_cash_gbp": available,
        "entry_pause_reason": (
            "daily_loss_limit" if hit_daily_stop else
            "daily_entry_limit" if hit_entry_cap else
            "all_cash_reserved" if available < 1.0 else
            "none"
        ),
    }


def main(now=None):
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    now = now if now is not None else datetime.now(timezone.utc)
    ny = now.astimezone(ZoneInfo("America/New_York"))
    uk = now.astimezone(ZoneInfo("Europe/London"))
    # NY and London sessions are independent across daylight saving changes.
    regular = ny.weekday() < 5 and (9, 35) <= (ny.hour, ny.minute) < (16, 0)
    uk_hours = uk.weekday() < 5 and (8, 5) <= (uk.hour, uk.minute) < (16, 30)
    uk_enabled = os.environ.get("TRADELAB_UK_INTRADAY_ENABLED", "").lower() == "true"
    uk_active = uk_hours and uk_enabled
    # Default-on for free Twelve Data Basic forex; separate opt-out available.
    fx_enabled = os.environ.get("TRADELAB_FX_ENABLED", "").lower() not in ("false", "0", "off")
    fx_active = fx_enabled and uk.weekday() < 5 and (8, 5) <= (uk.hour, uk.minute) < (21, 0)
    allow_entry = regular and (ny.hour, ny.minute) < (15, 45)
    state = load_state()
    for key, default in (("last_processed_intraday", {}), ("errors", {}), ("quotes", {}),
                         ("events", []), ("positions", {}), ("trades", [])):
        state.setdefault(key, default)
    mark_quote_freshness(state["quotes"], now)
    state["user_paper_request"] = {
        "ticker": INO_PAPER_TICKER, "side": "long", "first_day_us": INO_PAPER_FIRST_DAY_US,
        "last_day_us": INO_PAPER_LAST_DAY_US,
        "status": ino_request_status(now, state),
        "execution": "SIMULATED_ONLY_CONDITIONAL_FRESH_DATA",
    }
    # Always clear old alerts, even when the scanner is in standby or has no feed.
    state["early_watchlist"] = []
    cfd_book = cfd_proxy_paper.initialize(state)
    try:
        provider = us_data_provider()
        configured = (bool(os.environ.get("APCA_API_KEY_ID") and os.environ.get("APCA_API_SECRET_KEY"))
                      if provider == "alpaca" else bool(os.environ.get("TWELVE_DATA_API_KEY")))
        config_error = ("Missing APCA_API_KEY_ID or APCA_API_SECRET_KEY" if provider == "alpaca"
                        else "Missing GitHub Actions secret TWELVE_DATA_API_KEY")
    except ValueError as exc:
        configured, config_error = False, str(exc)
    if not configured:
        state["errors"]["DATA_CONFIG"] = config_error
        state["updated_utc"] = now.isoformat()
        state["model"] = "Market data configuration required; trading paused"
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(state, indent=2)+"\n")
        print("Market data not configured; no simulated trades placed")
        return
    state["errors"].pop("DATA_CONFIG", None)
    state["us_data_provider"] = provider
    if not os.environ.get("TWELVE_DATA_API_KEY"):
        fx_active = uk_active = False
    state["us_feed_coverage"] = "IEX_ONLY" if provider == "alpaca" else "LIMITED_VENUE"

    state["uk_feed_status"] = ("active_market_hours" if uk_active else
                               "awaiting_live_uk_data_entitlement" if uk_hours and not uk_enabled else
                               "outside_uk_session")
    # Standby until at least one eligible exchange opens. The default UK
    # status heartbeat does NOT make paid UK requests using a Basic plan.
    if not regular and not uk_active and not fx_active:
        publish_risk_status(state, ny.date())
        state["updated_utc"] = now.isoformat()
        state["run_event"] = os.environ.get("TRADELAB_TRIGGER") or os.environ.get("GITHUB_EVENT_NAME", "local")
        state["run_id"] = os.environ.get("GITHUB_RUN_ID", "")
        state["market_session_open"] = False
        state["us_market_session_open"] = False
        state["uk_market_session_open"] = False
        state["forex_session_open"] = False
        cfd_book["gold_status"] = "outside_us_session_or_no_data_key"
        state["model"] = ("TradeLab paper simulator on standby. US shares require the US open; "
                          "UK entries require an explicitly enabled licensed live UK feed.")
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(state, indent=2) + "\n")
        print("US market closed: TradeLab standing by, no provider requests")
        return
    # UK and US share one eight-credit request budget and the same virtual cash.
    # The separate UK session is opt-in until an intraday LSE entitlement exists.
    watchlist = select_active_watchlist(now, state["positions"], regular, uk_active, fx_active, state)
    # UK names stay visible for research, never trading via unlicensed/delayed sources.
    state["uk_research_watchlist"] = list(UK_FOCUS_SYMBOLS)
    state["uk_research_status"] = "watchlist_only_no_verified_free_live_intraday_feed"
    report = {"utc": now.isoformat(), "universe_size": len(FOCUS_SYMBOLS) + (len(UK_FOCUS_SYMBOLS) if uk_active else 0) + (len(FOREX_SYMBOLS) if fx_active else 0),
              "us_market_hours": regular, "uk_market_hours": uk_hours, "forex_market_hours": fx_active,
              "uk_feed_status": state["uk_feed_status"],
              "checked": list(watchlist), "outcomes": {}, "new_paper_entries": [],
              "cfd_proxy_outcomes": {}, "early_watch": []}
    scan_bars = {}
    for ticker in watchlist:
        try:
            market = "GOLD" if ticker == cfd_proxy_paper.GOLD_SYMBOL else "FX" if ticker in FOREX_SYMBOLS else "UK" if ticker in UK_FOCUS_SYMBOLS else "US"
            rows = intraday_prices(ticker, market=market) if market != "US" else intraday_prices(ticker)
            # Only fully completed candles; provider may include an unfinished current candle.
            completed = [b for b in rows if b["timestamp"] + 300 <= int(now.timestamp()) - 30]
            if not completed:
                raise ValueError("No completed 5-minute candles")
            scan_bars[ticker] = completed
            bar = completed[-1]
            bar_time = datetime.fromtimestamp(bar["timestamp"], timezone.utc)
            local_bar = bar_time.astimezone(ZoneInfo("Europe/London") if market in ("UK", "FX") else ZoneInfo("America/New_York"))
            today_local = uk.date() if market in ("UK", "FX") else ny.date()
            state["quotes"][ticker] = {"date": bar_time.isoformat(), "close_usd": round(bar["close"], 6 if market == "FX" else 4),
                                       "currency": "GBP" if market == "UK" else "USD",
                                       "asset_class": "commodity" if market == "GOLD" else "forex" if market == "FX" else "equity",
                                       "source": "Twelve Data spot gold (indicative, not broker CFD)" if market == "GOLD"
                                                 else "Twelve Data 5-minute forex (indicative mid)" if market == "FX"
                                                 else "Twelve Data 5-minute bars (LSE live entitlement)" if market == "UK"
                                                 else "Alpaca IEX 5-minute bars (single exchange)" if provider == "alpaca"
                                                 else "Twelve Data 5-minute bars (limited-venue US feed)"}
            state["quotes"][ticker]["is_fresh"] = (
                local_bar.date() == today_local and
                timedelta(0) <= now - bar_time <= timedelta(minutes=25))
            # Gold belongs only to the CFD demo ledger, evaluated after EUR/USD.
            if market == "GOLD":
                state["errors"].pop(ticker, None)
                continue
            # Never trade old candles or repeat a previously processed candle.
            if local_bar.date() != today_local or not timedelta(0) <= (now - bar_time) <= timedelta(minutes=25):
                report["outcomes"][ticker] = "stale_or_outside_session"
                state["errors"].pop(ticker, None)
                continue
            if bar["timestamp"] <= state["last_processed_intraday"].get(ticker, 0):
                report["outcomes"][ticker] = "already_processed"
                state["errors"].pop(ticker, None)
                continue
            if market != "FX" and ticker not in state["positions"]:
                early = assess_early_warning(completed)
                if early:
                    report["early_watch"].append({
                        "ticker": ticker, "bar_time_utc": bar_time.isoformat(),
                        "currency": "GBP" if market == "UK" else "USD",
                        **early,
                    })
            position = state["positions"].get(ticker)
            if position:
                closed = settle_open_position(state, ticker, completed)
                trimmed = (
                    not closed and market == "US" and
                    rebalance_legacy_position(state, ticker, completed, now)
                )
                report["outcomes"][ticker] = (
                    "position_closed" if closed else
                    "legacy_position_trimmed" if trimmed else "position_monitored"
                )
            elif not ((uk_active and (uk.hour, uk.minute) < (16, 15)) if market == "UK" else
                      (fx_active and (uk.hour, uk.minute) < (20, 45)) if market == "FX" else allow_entry):
                report["outcomes"][ticker] = "new_entries_closed"
            else:
                eligible, reason = (
                    assess_forex_breakout(completed) if market == "FX"
                    else assess_ino_opening_breakout(completed, now) if ticker == INO_PAPER_TICKER
                    else assess_breakout(completed, market=market)
                )
                # Re-check limits after every entry/exit in this scan.
                entries_today, realized_today, traded_today = daily_limits(state, ny.date())
                if eligible and len(state["positions"]) >= MAX_OPEN_POSITIONS:
                    reason = "portfolio_full"
                elif eligible and entries_today >= MAX_DAILY_ENTRIES:
                    reason = "daily_entry_limit"
                elif eligible and realized_today <= -DAILY_LOSS_LIMIT_GBP:
                    reason = "daily_loss_limit"
                elif eligible and reentry_block_reason(state, ticker, bar_time):
                    reason = reentry_block_reason(state, ticker, bar_time)
                elif eligible:
                    entry = bar["close"]
                    stop_pct = FX_STOP_PCT if market == "FX" else STOP_PCT
                    target_pct = FX_TARGET_PCT if market == "FX" else TARGET_PCT
                    stop, target = entry*(1-stop_pct), entry*(1+target_pct)
                    fx = 1.0 if market == "UK" else USD_PER_GBP
                    risk_qty = RISK_GBP * fx / (entry-stop)
                    reserved = sum(
                        p["entry_usd"] * p["qty"] / (1.0 if p.get("currency") == "GBP" else USD_PER_GBP)
                        for p in state["positions"].values())
                    available = max(0, state["cash_gbp"] - reserved)
                    position_cap = min(MAX_POSITION_GBP,
                                       state["cash_gbp"] * MAX_POSITION_BALANCE_FRACTION)
                    # Round down so sizing cannot reserve more than available cash.
                    from math import floor
                    qty = floor(max(0, min(risk_qty, min(available, position_cap)*fx/entry)) * 100000) / 100000
                    if qty > 0:
                        state["positions"][ticker] = {"date": bar_time.isoformat(),
                            "entry_usd": entry, "stop_usd": round(stop, 5 if market == "FX" else 4),
                            "target_usd": round(target, 5 if market == "FX" else 4), "qty": qty,
                            "currency": "GBP" if market == "UK" else "USD",
                            "asset_class": "forex" if market == "FX" else "equity"}
                        state["events"].append(bar_time.isoformat()+" "+ticker+" opened virtual long (5m)")
                        report["new_paper_entries"].append(ticker)
                        reason = "paper_entry_opened"
                    else:
                        reason = "insufficient_unreserved_cash"
                report["outcomes"][ticker] = reason
            # Secondary, clearly labelled CFD-style demo ledger, never
            # actual broker-CFD quotes or orders.
            if market == "US" and ticker in cfd_proxy_paper.PROXY_SYMBOLS:
                _, primary_realized, _ = daily_limits(state, ny.date())
                cfd_allowed = primary_realized > -DAILY_LOSS_LIMIT_GBP
                report["cfd_proxy_outcomes"][ticker] = cfd_proxy_paper.evaluate(
                    cfd_book, ticker, completed, now, allow_new=cfd_allowed
                )
            state["last_processed_intraday"][ticker] = bar["timestamp"]
            state["errors"].pop(ticker, None)
        except Exception as exc:
            report["outcomes"][ticker] = "provider_error"
            state["errors"][ticker] = str(exc)[:200]
    if cfd_proxy_paper.GOLD_SYMBOL in watchlist:
        _, primary_realized, _ = daily_limits(state, ny.date())
        outcome = (cfd_proxy_paper.evaluate(
            cfd_book, cfd_proxy_paper.GOLD_SYMBOL, scan_bars[cfd_proxy_paper.GOLD_SYMBOL], now,
            allow_new=primary_realized > -DAILY_LOSS_LIMIT_GBP,
            dollar_bars=scan_bars.get("EUR/USD", []))
            if cfd_proxy_paper.GOLD_SYMBOL in scan_bars else "gold_feed_unavailable")
        report["cfd_proxy_outcomes"][cfd_proxy_paper.GOLD_SYMBOL] = outcome
        report["outcomes"][cfd_proxy_paper.GOLD_SYMBOL] = outcome
        cfd_book["gold_status"] = outcome
    else:
        cfd_book["gold_status"] = "outside_us_session_or_no_data_key"
    entries_today, realized_today, _ = daily_limits(state, ny.date())
    # Ranked research alerts only; these never alter paper position decisions.
    report["early_watch"].sort(key=lambda item: (item["distance_to_trigger_pct"], -item["volume_multiple"]))
    state["early_watchlist"] = report["early_watch"][:8]
    state["user_paper_request"]["status"] = ino_request_status(now, state)
    if state["user_paper_request"]["status"] == "queued_for_confirmed_us_breakout":
        if not regular:
            state["user_paper_request"]["status"] = "awaiting_us_market"
        elif "INO" in report["outcomes"]:
            state["user_paper_request"]["latest_scan_result"] = report["outcomes"]["INO"]
        else:
            state["user_paper_request"]["status"] = "not_scanned_in_this_cycle"
    report["entries_today"] = entries_today
    report["realized_pnl_today_gbp"] = realized_today
    report["fresh_checked"] = [
        symbol for symbol in watchlist
        if state["quotes"].get(symbol, {}).get("is_fresh")
        and report["outcomes"].get(symbol) != "provider_error"
    ]
    report["stale_or_unavailable_checked"] = [
        symbol for symbol in watchlist if symbol not in report["fresh_checked"]
    ]
    cfd_book["latest_scan_utc"] = now.isoformat()
    report["cfd_proxy_balance_gbp"] = cfd_book["cash_gbp"]
    report["cfd_proxy_open_positions"] = len(cfd_book["positions"])
    publish_risk_status(state, ny.date())
    state["scan_diagnostics"] = report
    history = state.get("scan_history", [])
    if not isinstance(history, list):
        history = []
    state["scan_history"] = (history + [report])[-80:]
    state["updated_utc"] = now.isoformat()
    state["run_event"] = os.environ.get("TRADELAB_TRIGGER") or os.environ.get("GITHUB_EVENT_NAME", "local")
    state["run_id"] = os.environ.get("GITHUB_RUN_ID", "")
    state["market_session_open"] = regular or uk_active or fx_active
    state["us_market_session_open"] = regular
    state["uk_market_session_open"] = uk_active
    state["forex_session_open"] = fx_active
    state["model"] = ("Educational intraday 5-minute paper simulator; "
                      + ("Alpaca IEX US feed " if provider == "alpaca" else "Twelve Data US limited-venue feed ") +
                      "and optional licensed UK intraday feed, plus indicative forex mid prices. Proxy fills at observed candle closes; "
                      "no live broker execution.")
    state["assumptions"] = {"usd_per_gbp_fixed": USD_PER_GBP, "max_risk_gbp": RISK_GBP,
                            "stop_pct": STOP_PCT*100, "target_pct": TARGET_PCT*100,
                            "max_position_gbp": MAX_POSITION_GBP,
                            "max_position_balance_pct": MAX_POSITION_BALANCE_FRACTION * 100,
                            "max_entries_per_symbol": MAX_ENTRIES_PER_SYMBOL,
                            "reentry_cooldown_minutes": REENTRY_COOLDOWN_MINUTES,
                            "legacy_position_trim_cap_gbp": LEGACY_POSITION_CAP_GBP,
                            "max_open_positions": MAX_OPEN_POSITIONS,
                            "max_daily_entries": MAX_DAILY_ENTRIES,
                            "daily_loss_limit_gbp": DAILY_LOSS_LIMIT_GBP,
                            "breakout_bars": 15, "min_breakout_volume_multiple": 1.35,
                            "round_trip_cost_pct": 0.2,
                            "uk_share_purchase_stamp_duty_pct": 0.5,
                            "uk_intraday_enabled": uk_enabled,
                            "forex_enabled": fx_enabled,
                            "equity_early_profit_bank_pct": EQUITY_PROFIT_BANK_PCT * 100,
                            "cfd_proxy_isolated_demo": True,
                            "forex_stop_pct": FX_STOP_PCT*100,
                            "forex_target_pct": FX_TARGET_PCT*100,
                            "forex_cost_rate_pct": FX_ROUND_TRIP_COST_RATE*100}
    state["events"] = state["events"][-40:]
    state["trades"] = state["trades"][-500:]
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, indent=2)+"\n")
    print("Updated", state["updated_utc"], "positions", len(state["positions"]), "errors", len(state["errors"]))

if __name__ == "__main__":
    main()



