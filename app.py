"""
app.py  (v3.2 — AUTO + MANUAL, permanent backup SL, STOCK + COMMODITY support)
─────────────────────────────────────────────────────────────
Mahabali System — AngelOne Auto-Algo Bot

SUPPORTED UNDERLYINGS (option BUY):
  Index  : NIFTY, BANKNIFTY (NFO), SENSEX (BFO)
  MCX    : GOLD, GOLDM (gold mini), SILVER, SILVERM (silver mini),
           CRUDEOIL, CRUDEOILM (crude mini)         -> options on futures
  Stocks : STOCK_BUY (non-F&O cash stock, long only, INTRADAY)

WEBHOOKS (/tv-webhook):
  GOD SCALPER : ITM_CALL_BUY / ITM_PUT_BUY, T1..T5_HIT, SL_HIT_LONG / SL_HIT_SHORT
  Legacy S/R  : BUY / SELL
  STOCK_BUY, LEVEL_EXIT

SL LAYERS:
  1) TradingView trail SL (SL_HIT alert)
  2) PERMANENT backup SL (entry wala SL; underlying/stock price dekhkar, bot khud)
  3) Premium disaster stop (fixed points below entry)

SAFETY:
  * Har SELL se pehle broker ki position book se net qty check (naked short se bachav)
  * Entry/EOD time windows (live me), manual exit auto-detect, /control page

CHECK MODE (bina order ke, scrip master se verify):
      python app.py check

config.py optional (na ho to defaults):
    PREMIUM_SL_POINTS=25  GUARD_POLL_SECONDS=3  CONTROL_SECRET="..."
    RECONCILE_SECONDS=10  RECONCILE_GRACE_SECONDS=25  STOCK_RISK_PCT=1.0
    BACKUP_SL_BUFFER_PCT=0.0   BACKUP_SL_SANITY_PCT=3.0
    MCX_MIN_DAYS_TO_EXPIRY=2
    TRADE_WINDOWS={"NFO":("09:20","15:00"),"MCX":("09:05","23:00"),...}
    EOD_EXIT_TIMES={"NFO":"15:15","MCX":"23:15",...}
    ENFORCE_TIME_RULES_IN_PAPER=False
─────────────────────────────────────────────────────────────
"""

import sys
import hmac
import html
import time
import threading
import logging
from collections import Counter
from datetime import datetime, timedelta, timezone

import requests
from flask import Flask, request, jsonify

from config import (
    PAPER_TRADE, LOT_SIZE, STRIKE_STEP,
    SR_EXIT_BUFFER, HOST, PORT, WEBHOOK_SECRET, INDEX_SPOT,
    FUND_UTILIZATION_PCT, MAX_LOTS, MIN_LOTS, PAPER_CAPITAL,
)
import config as _cfg
from login import get_session

PREMIUM_SL_POINTS = float(getattr(_cfg, "PREMIUM_SL_POINTS", 25))
GUARD_POLL_SECONDS = float(getattr(_cfg, "GUARD_POLL_SECONDS", 3))
CONTROL_SECRET = getattr(_cfg, "CONTROL_SECRET", None) or WEBHOOK_SECRET
RECONCILE_SECONDS = float(getattr(_cfg, "RECONCILE_SECONDS", 10))
RECONCILE_GRACE_SECONDS = float(getattr(_cfg, "RECONCILE_GRACE_SECONDS", 25))
STOCK_RISK_PCT = float(getattr(_cfg, "STOCK_RISK_PCT", 1.0))
BACKUP_SL_BUFFER_PCT = float(getattr(_cfg, "BACKUP_SL_BUFFER_PCT", 0.0))
BACKUP_SL_SANITY_PCT = float(getattr(_cfg, "BACKUP_SL_SANITY_PCT", 3.0))
MCX_MIN_DAYS_TO_EXPIRY = int(getattr(_cfg, "MCX_MIN_DAYS_TO_EXPIRY", 2))
ENFORCE_TIME_RULES_IN_PAPER = bool(getattr(_cfg, "ENFORCE_TIME_RULES_IN_PAPER", False))

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("mahabali_bot")

app = Flask(__name__)

bot_state = {"entries_enabled": True}  # restart par AUTO

IST = timezone(timedelta(hours=5, minutes=30))

# ═══════════════════════════════════════════
# ===== SUPPORTED INSTRUMENTS =====
# value_per_qty = 1 rupee premium move par, order-quantity ki ek unit ka contract value
#   (MCX gold ka premium 10 gram ke hisaab se quote hota hai: Gold 1 kg lot => x100,
#    Gold Mini 100 g lot => x0.1 per gram-unit. Baaki sab me 1.)
# ═══════════════════════════════════════════
_MCX_SEG = ("MCX", "NCO")  # scrip master me kabhi kabhi MCX contracts ka exch_seg "NCO" dikha hai


def _idx(seg, order_exch, default_lot, index_exch):
    return {"kind": "index", "seg": (seg,), "order_exch": order_exch, "opt_types": ("OPTIDX",),
            "fut_types": (), "value_per_qty": 1.0, "min_days": 0,
            "default_lot": default_lot, "index_exch": index_exch}


def _mcx(default_lot, value_per_qty=1.0):
    return {"kind": "mcx", "seg": _MCX_SEG, "order_exch": "MCX", "opt_types": ("OPTFUT", "OPTCOM"),
            "fut_types": ("FUTCOM",), "value_per_qty": value_per_qty,
            "min_days": MCX_MIN_DAYS_TO_EXPIRY, "default_lot": default_lot, "index_exch": None}


SPECS = {
    "NIFTY": _idx("NFO", "NFO", 65, "NSE"),
    "BANKNIFTY": _idx("NFO", "NFO", 30, "NSE"),
    "SENSEX": _idx("BFO", "BFO", 20, "BSE"),
    "GOLD": _mcx(1, 100.0),        # 1 kg lot, premium per 10 g
    "GOLDM": _mcx(100, 0.1),       # 100 g lot, premium per 10 g
    "SILVER": _mcx(30),            # 30 kg lot, premium per kg
    "SILVERM": _mcx(5),            # 5 kg lot, premium per kg
    "CRUDEOIL": _mcx(100),         # 100 bbl lot, premium per bbl
    "CRUDEOILM": _mcx(10),         # 10 bbl lot, premium per bbl
}

# index spot ke liye last-resort tokens (sanity check ke saath hi use hote hain)
_INDEX_FALLBACK = {
    "NIFTY": ("NSE", "Nifty 50", "99926000"),
    "BANKNIFTY": ("NSE", "Nifty Bank", "99926009"),
    "SENSEX": ("BSE", "SENSEX", "99919000"),
}

DEFAULT_TRADE_WINDOWS = {"NFO": ("09:20", "15:00"), "BFO": ("09:20", "15:00"),
                         "NSE": ("09:20", "15:00"), "MCX": ("09:05", "23:00")}
DEFAULT_EOD_EXIT = {"NFO": "15:15", "BFO": "15:15", "NSE": "15:15", "MCX": "23:15"}
TRADE_WINDOWS = {**DEFAULT_TRADE_WINDOWS, **getattr(_cfg, "TRADE_WINDOWS", {})}
EOD_EXIT_TIMES = {**DEFAULT_EOD_EXIT, **getattr(_cfg, "EOD_EXIT_TIMES", {})}


def get_spec(underlying: str) -> dict:
    spec = SPECS.get(underlying)
    if not spec:
        raise RuntimeError(f"'{underlying}' supported nahi hai. Supported: {', '.join(SPECS)}")
    return spec


def default_lot(underlying: str) -> int:
    return int(LOT_SIZE.get(underlying) or SPECS[underlying]["default_lot"])


# ═══════════════════════════════════════════
# ===== TIME RULES (live me; paper me default band) =====
# ═══════════════════════════════════════════
def now_ist() -> datetime:
    return datetime.now(IST)


def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def time_rules_on() -> bool:
    return (not PAPER_TRADE) or ENFORCE_TIME_RULES_IN_PAPER


def in_trade_window(exch: str) -> bool:
    if not time_rules_on():
        return True
    w = TRADE_WINDOWS.get(exch)
    if not w:
        return True
    n = now_ist()
    cur = n.hour * 60 + n.minute
    return _minutes(w[0]) <= cur < _minutes(w[1])


def past_eod(exch: str) -> bool:
    if not time_rules_on():
        return False
    t = EOD_EXIT_TIMES.get(exch)
    if not t:
        return False
    n = now_ist()
    return n.hour * 60 + n.minute >= _minutes(t)


# ═══════════════════════════════════════════
# ===== ANGELONE SESSION =====
# ═══════════════════════════════════════════
smart_api = None
scrip_master = []


def init_broker():
    global smart_api
    if PAPER_TRADE:
        log.info("Running in PAPER_TRADE mode — AngelOne login/scrip-master skipped.")
        return
    smart_api, _ = get_session()
    load_scrip_master()


def load_scrip_master():
    global scrip_master
    url = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
    resp = requests.get(url, timeout=30)
    scrip_master = resp.json()
    log.info("Scrip master loaded: %d instruments", len(scrip_master))


def get_underlying_key(symbol_raw: str) -> str:
    s = symbol_raw.upper()
    if "BANKNIFTY" in s:
        return "BANKNIFTY"
    if "SENSEX" in s:
        return "SENSEX"
    return "NIFTY"


def _parse_expiry(exp_str):
    try:
        return datetime.strptime(exp_str, "%d%b%Y").date()
    except (ValueError, TypeError):
        return None


def nearest_expiry(underlying: str, kinds: tuple, min_days: int = 0):
    """kinds = opt_types ya fut_types. Aaj se min_days+ door sabse najdeeki expiry."""
    spec = get_spec(underlying)
    today = now_ist().date()
    expiries = set()
    for inst in scrip_master:
        if (inst.get("name") == underlying
                and inst.get("exch_seg") in spec["seg"]
                and inst.get("instrumenttype") in kinds):
            d = _parse_expiry(inst.get("expiry"))
            if d and (d - today).days >= min_days:
                expiries.add(d)
    if not expiries:
        raise RuntimeError(f"{underlying}: {min_days}+ din door koi expiry scrip master me nahi mili")
    return min(expiries)


def _strike_candidates(inst: dict, underlying: str) -> set:
    """Strike do tareeke se nikalte hain (field/100 aur symbol se), kyunki MCX ke strike
    field ka scaling pakka nahi — jo bhi match kare."""
    out = set()
    try:
        s = float(inst.get("strike", -1))
        if s > 0:
            out.add(round(s / 100.0, 2))
    except (TypeError, ValueError):
        pass
    sym = inst.get("symbol", "") or ""
    if sym.startswith(underlying) and len(sym) > len(underlying) + 9:
        mid = sym[len(underlying) + 7:-2]  # NAME + DDMMMYY + STRIKE + CE/PE
        try:
            out.add(round(float(mid), 2))
        except ValueError:
            pass
    return out


def find_option_contract(underlying: str, strike: float, option_type: str) -> dict:
    """Returns {'symbol','token','lotsize','expiry'}."""
    spec = get_spec(underlying)
    expiry = nearest_expiry(underlying, spec["opt_types"], spec["min_days"])
    expiry_str = expiry.strftime("%d%b%Y").upper()
    for inst in scrip_master:
        if (inst.get("name") == underlying
                and inst.get("exch_seg") in spec["seg"]
                and inst.get("instrumenttype") in spec["opt_types"]
                and (inst.get("expiry") or "").upper() == expiry_str
                and (inst.get("symbol", "") or "").endswith(option_type)
                and round(strike, 2) in _strike_candidates(inst, underlying)):
            try:
                lot = int(float(inst.get("lotsize") or 0))
            except (TypeError, ValueError):
                lot = 0
            return {"symbol": inst["symbol"], "token": inst["token"], "lotsize": lot, "expiry": expiry}
    raise RuntimeError(f"Contract not found: {underlying} {strike} {option_type} exp {expiry_str}")


def find_underlying_future(underlying: str):
    """MCX options futures par hote hain; backup SL ke liye nearest future ka (exch, symbol, token)."""
    spec = get_spec(underlying)
    if not spec["fut_types"]:
        return None
    today = now_ist().date()
    best = None
    for inst in scrip_master:
        if (inst.get("name") == underlying
                and inst.get("exch_seg") in spec["seg"]
                and inst.get("instrumenttype") in spec["fut_types"]):
            d = _parse_expiry(inst.get("expiry"))
            if d and d >= today and (best is None or d < best[0]):
                best = (d, inst)
    if not best:
        return None
    inst = best[1]
    return (spec["order_exch"], inst["symbol"], inst["token"])


def resolve_underlying_feed(underlying: str):
    """Backup SL ke liye underlying price ka source: (exchange, tradingsymbol, token) ya None."""
    spec = get_spec(underlying)
    if spec["fut_types"]:
        return find_underlying_future(underlying)
    info = INDEX_SPOT.get(underlying)
    if info:
        return (info["exchange"], info["tradingsymbol"], info["token"])
    for inst in scrip_master:
        if (inst.get("instrumenttype") == "AMXIDX" and inst.get("name") == underlying
                and inst.get("exch_seg") == spec["index_exch"]):
            return (inst["exch_seg"], inst["symbol"], inst["token"])
    return _INDEX_FALLBACK.get(underlying)


def find_stock(name: str):
    if PAPER_TRADE:
        return f"{name}-EQ", "0"
    for inst in scrip_master:
        if inst.get("exch_seg") == "NSE" and inst.get("symbol") == f"{name}-EQ":
            return inst["symbol"], inst["token"]
    raise RuntimeError(f"Stock nahi mila: {name}-EQ")


def first_itm_strike(spot: float, underlying: str, option_type: str) -> float:
    step = STRIKE_STEP.get(underlying, 50)
    atm = round(spot / step) * step
    return atm - step if option_type == "CE" else atm + step


def get_available_funds() -> float:
    if PAPER_TRADE:
        return PAPER_CAPITAL
    try:
        resp = smart_api.rmsLimit()
        return float(resp["data"]["availablecash"])
    except Exception as e:
        log.error("Could not fetch funds: %s", e)
        return 0.0


def calculate_lots(underlying: str, premium: float, lotsize: int) -> int:
    """Premium aur lot ke hisaab se lots. Funds kam hon to trade skip (error)."""
    if premium <= 0:
        return MIN_LOTS  # paper mode

    spec = get_spec(underlying)
    funds = get_available_funds()
    if funds <= 0:
        raise RuntimeError("Funds pata nahi chale (rmsLimit fail / 0) — trade skip")

    cost_per_lot = premium * lotsize * spec["value_per_qty"]
    if cost_per_lot * MIN_LOTS > funds:
        raise RuntimeError(f"Funds kam: {MIN_LOTS} lot ≈ Rs {cost_per_lot * MIN_LOTS:,.0f}, "
                           f"available Rs {funds:,.0f} — trade skip")

    usable_funds = funds * FUND_UTILIZATION_PCT
    affordable_lots = int(usable_funds // cost_per_lot) if cost_per_lot > 0 else 0
    lots = max(MIN_LOTS, min(affordable_lots, MAX_LOTS))
    log.info("Fund sizing: %s funds=%.0f usable=%.0f cost/lot=%.0f -> lots=%d",
             underlying, funds, usable_funds, cost_per_lot, lots)
    return lots


# ═══════════════════════════════════════════
# ===== ORDER PLACEMENT / PRICES =====
# ═══════════════════════════════════════════
def place_order(tradingsymbol: str, token: str, qty: int,
                transaction_type: str = "BUY", exchange: str = "NFO"):
    if PAPER_TRADE:
        log.info("[PAPER] %s %s qty=%d (%s)", transaction_type, tradingsymbol, qty, exchange)
        return {"status": True, "data": {"orderid": "PAPER-" + str(int(time.time()))}}

    order_params = {
        "variety": "NORMAL",
        "tradingsymbol": tradingsymbol,
        "symboltoken": token,
        "transactiontype": transaction_type,
        "exchange": exchange,
        "ordertype": "MARKET",
        "producttype": "INTRADAY",
        "duration": "DAY",
        "price": "0",
        "squareoff": "0",
        "stoploss": "0",
        "quantity": str(qty),
    }
    resp = smart_api.placeOrder(order_params)
    log.info("Order placed: %s -> %s", order_params, resp)
    return resp


def order_ok(resp) -> bool:
    if PAPER_TRADE:
        return True
    if not resp:
        return False
    if isinstance(resp, dict):
        return bool(resp.get("status"))
    return True


def get_ltp(tradingsymbol: str, token: str, exchange: str = "NFO") -> float:
    if PAPER_TRADE:
        return None
    resp = smart_api.ltpData(exchange, tradingsymbol, token)
    return float(resp["data"]["ltp"])


def get_feed_price(feed) -> float:
    exch, sym, tok = feed
    resp = smart_api.ltpData(exch, sym, tok)
    return float(resp["data"]["ltp"])


def get_spot_ltp(underlying: str) -> float:
    if PAPER_TRADE:
        return None
    feed = resolve_underlying_feed(underlying)
    if not feed:
        return None
    return get_feed_price(feed)


def _same_exchange(a, b) -> bool:
    if not a or not b:
        return True
    if a in _MCX_SEG and b in _MCX_SEG:
        return True
    return a == b


def broker_net_qty(tradingsymbol: str, token: str, exchange: str = None):
    """Broker position book se INTRADAY net qty.
       int = sahi (0 = position nahi) | None = pata nahi (unknown != closed)."""
    if PAPER_TRADE:
        return None
    try:
        resp = smart_api.position()
    except Exception as e:
        log.error("Position book fetch fail: %s", e)
        return None
    if not resp or not resp.get("status"):
        log.error("Position book response sahi nahi: %s", resp)
        return None

    total = 0
    for p in (resp.get("data") or []):
        if p.get("tradingsymbol") != tradingsymbol and p.get("symboltoken") != token:
            continue
        if not _same_exchange(p.get("exchange"), exchange):
            continue
        prod = p.get("producttype")
        if prod and prod != "INTRADAY":
            continue
        try:
            total += int(float(p.get("netqty", 0)))
        except (TypeError, ValueError):
            return None
    return total


# ═══════════════════════════════════════════
# ===== POSITION STATE =====
# ═══════════════════════════════════════════
current_position = {}  # ek time par ek position (option ya stock)
position_lock = threading.RLock()
entry_lock = threading.Lock()

def exit_position(reason: str) -> bool:
    """True = exit ho gaya / broker par thi hi nahi. False = exit order FAIL."""
    with position_lock:
        pos = current_position.copy()
        if not pos:
            return True

        exch = pos.get("exchange", "NFO")
        sell_qty = pos["qty"]
        age = time.time() - pos.get("opened_at", 0)
        net = broker_net_qty(pos["tradingsymbol"], pos["token"], exch)

        if net is not None:
            if net <= 0:
                if age >= RECONCILE_GRACE_SECONDS:
                    log.warning("Broker par %s ki position nahi mili (shayad manually band) — "
                                "SELL skip, state saaf. (reason: %s)", pos["tradingsymbol"], reason)
                    current_position.clear()
                    return True
                log.warning("Position book me abhi nahi dikh rahi par entry ko sirf %.0fs hue — "
                            "safe side par SELL bhej raha hoon.", age)
            else:
                sell_qty = min(pos["qty"], net)
                if sell_qty != pos["qty"]:
                    log.warning("Bot qty %d lekin broker net qty %d — %d hi SELL karunga.",
                                pos["qty"], net, sell_qty)
        else:
            log.warning("Broker position verify nahi ho payi — bot ki qty %d se SELL.", sell_qty)

        try:
            resp = place_order(pos["tradingsymbol"], pos["token"], sell_qty,
                               transaction_type="SELL", exchange=exch)
            ok = order_ok(resp)
        except Exception as e:
            log.error("Exit order exception for %s: %s", pos["tradingsymbol"], e)
            ok = False

        if not ok:
            log.critical("EXIT ORDER FAILED | %s | reason: %s | position abhi KHULI hai — "
                         "AngelOne app me check karke manually square off karo!",
                         pos["tradingsymbol"], reason)
            return False

        log.info("POSITION CLOSED | %s | qty=%d | reason: %s", pos["tradingsymbol"], sell_qty, reason)
        current_position.clear()
        return True


# ═══════════════════════════════════════════
# ===== MANUAL-EXIT DETECTION + EOD EXIT (housekeeping) =====
# ═══════════════════════════════════════════
_reconcile_misses = {"count": 0, "pos_id": None}
_eod_state = {"pos_id": None, "tries": 0}


def reconcile_once():
    with position_lock:
        pos = current_position.copy()
    if not pos:
        _reconcile_misses.update(count=0, pos_id=None)
        return
    if time.time() - pos.get("opened_at", 0) < RECONCILE_GRACE_SECONDS:
        return

    net = broker_net_qty(pos["tradingsymbol"], pos["token"], pos.get("exchange", "NFO"))
    if net is None:
        return

    if _reconcile_misses["pos_id"] != pos["pos_id"]:
        _reconcile_misses.update(count=0, pos_id=pos["pos_id"])

    if net <= 0:
        _reconcile_misses["count"] += 1
        if net < 0:
            log.critical("Broker par %s ki NET QTY NEGATIVE (%d) — short ban gayi! Manually check karo.",
                         pos["tradingsymbol"], net)
        if _reconcile_misses["count"] >= 2:
            with position_lock:
                if current_position.get("pos_id") == pos["pos_id"]:
                    log.warning("MANUAL EXIT detect hua: %s broker par nahi hai — bot state saaf. "
                                "Ab agla fresh signal.", pos["tradingsymbol"])
                    current_position.clear()
            _reconcile_misses.update(count=0, pos_id=None)
        return

    _reconcile_misses["count"] = 0
    if net != pos["qty"]:
        with position_lock:
            if current_position.get("pos_id") == pos["pos_id"]:
                log.warning("Partial manual exit: %s qty %d -> %d", pos["tradingsymbol"], pos["qty"], net)
                current_position["qty"] = net


def eod_check_once():
    """EOD time ke baad position band (broker ke auto square-off charge/kharab fill se bachne ke liye)."""
    with position_lock:
        pos = current_position.copy()
    if not pos:
        _eod_state.update(pos_id=None, tries=0)
        return
    if not past_eod(pos.get("exchange", "NFO")):
        return
    if _eod_state["pos_id"] != pos["pos_id"]:
        _eod_state.update(pos_id=pos["pos_id"], tries=0)
    if _eod_state["tries"] >= 5:
        return
    _eod_state["tries"] += 1
    log.warning("EOD EXIT time ho gaya — %s band kar raha hoon (try %d)", pos["tradingsymbol"], _eod_state["tries"])
    exit_position(reason="EOD exit time")


def reconcile_loop():
    log.info("Housekeeping thread chalu (har %.0fs): manual-exit detect + EOD exit.", RECONCILE_SECONDS)
    while True:
        time.sleep(RECONCILE_SECONDS)
        try:
            reconcile_once()
            eod_check_once()
        except Exception as e:
            log.error("Housekeeping error: %s", e)


# ═══════════════════════════════════════════
# ===== PREMIUM GUARD (options) =====
# ═══════════════════════════════════════════
def premium_guard(pos_id: str):
    with position_lock:
        if current_position.get("pos_id") != pos_id:
            return
        tradingsymbol = current_position["tradingsymbol"]
        token = current_position["token"]
        exchange = current_position.get("exchange", "NFO")
        entry_premium = current_position.get("entry_premium", 0) or 0

    if PAPER_TRADE:
        log.info("Premium guard: paper mode me band (%s).", tradingsymbol)
        return
    if entry_premium <= 0:
        log.warning("Premium guard NOT ARMED for %s — entry premium pata nahi.", tradingsymbol)
        return

    stop_premium = max(entry_premium - PREMIUM_SL_POINTS, 0.0)
    log.info("Premium guard ARMED | %s | entry %.2f | stop %.2f (-%.2f points)",
             tradingsymbol, entry_premium, stop_premium, PREMIUM_SL_POINTS)

    fetch_fails = 0
    exit_tries = 0
    while True:
        time.sleep(GUARD_POLL_SECONDS)

        with position_lock:
            if current_position.get("pos_id") != pos_id:
                return

        try:
            ltp = get_ltp(tradingsymbol, token, exchange)
            fetch_fails = 0
        except Exception as e:
            fetch_fails += 1
            log.error("Premium guard: LTP fetch fail (%d): %s", fetch_fails, e)
            if fetch_fails == 5:
                log.critical("Premium guard 5 baar price nahi la paya — %s ka premium stop kaam nahi kar raha!",
                             tradingsymbol)
            continue

        if ltp is None or ltp <= 0:
            continue

        if ltp <= stop_premium:
            log.warning("PREMIUM GUARD TRIGGERED | %s | ltp %.2f <= stop %.2f", tradingsymbol, ltp, stop_premium)
            if exit_position(reason=f"PREMIUM GUARD: ltp {ltp:.2f} <= {stop_premium:.2f}"):
                return
            exit_tries += 1
            if exit_tries >= 5:
                log.critical("Premium guard 5 baar exit fail — %s MANUALLY square off karo!", tradingsymbol)
                return


# ═══════════════════════════════════════════
# ===== PERMANENT BACKUP SL (underlying / stock price par) =====
# ═══════════════════════════════════════════
def backup_sl_guard(pos_id: str):
    """Entry wala SL kabhi nahi hilta. Index option me index spot, MCX option me nearest future,
    stock me stock ka price dekhta hai. Feed nahi mila / galat laga to LOUD warning, silent nahi."""
    with position_lock:
        if current_position.get("pos_id") != pos_id:
            return
        p = current_position
        sl = p.get("backup_sl")
        side = p["option_type"]  # CE / PE / STOCK
        feed = p.get("ul_feed")
        sym = p["tradingsymbol"]
        entry_ref = p.get("entry_underlying") or None

    if PAPER_TRADE or not sl:
        return
    if not feed:
        log.critical("Backup SL NOT ARMED for %s — underlying price ka source (feed) nahi mila. "
                     "Is position par SIRF TradingView SL aur premium stop hai!", sym)
        return

    b = BACKUP_SL_BUFFER_PCT / 100.0
    eff_sl = sl * (1 - b) if side in ("CE", "STOCK") else sl * (1 + b)

    first = None
    for attempt in range(5):
        try:
            first = get_feed_price(feed)
            if first and first > 0:
                break
        except Exception as e:
            log.error("Backup SL: pehli price fetch fail (%d): %s", attempt + 1, e)
        time.sleep(GUARD_POLL_SECONDS)
    if not first or first <= 0:
        log.critical("Backup SL NOT ARMED for %s — feed %s se price nahi mili.", sym, feed)
        return
    if entry_ref and abs(first / entry_ref - 1) * 100 > BACKUP_SL_SANITY_PCT:
        log.critical("Backup SL DISARMED for %s — feed %s ka price %.2f entry reference %.2f se %.1f%% "
                     "door hai (galat token/contract ho sakta hai). Backup SL band, TradingView SL par nirbhar!",
                     sym, feed, first, entry_ref, abs(first / entry_ref - 1) * 100)
        return

    log.info("Backup SL ARMED | %s | feed %s | permanent SL %.2f (effective %.2f)", sym, feed, sl, eff_sl)

    fails = 0
    tries = 0
    while True:
        time.sleep(GUARD_POLL_SECONDS)
        with position_lock:
            if current_position.get("pos_id") != pos_id:
                return
        try:
            price = get_feed_price(feed)
            fails = 0
        except Exception as e:
            fails += 1
            log.error("Backup SL: price fetch fail (%d): %s", fails, e)
            if fails == 5:
                log.critical("Backup SL 5 baar price nahi la paya — %s ka backup kaam nahi kar raha!", sym)
            continue
        if not price:
            continue

        breached = price <= eff_sl if side in ("CE", "STOCK") else price >= eff_sl
        if breached:
            log.warning("BACKUP SL HIT | %s | price %.2f vs SL %.2f", sym, price, eff_sl)
            if exit_position(reason=f"BACKUP SL: price {price:.2f} vs {eff_sl:.2f}"):
                return
            tries += 1
            if tries >= 5:
                log.critical("Backup SL exit 5 baar fail — %s MANUALLY band karo!", sym)
                return


# ═══════════════════════════════════════════
# ===== LEGACY MONITOR THREAD (Format A only) =====
# ═══════════════════════════════════════════
def monitor_position(pos_key: str):
    with position_lock:
        if not current_position or current_position.get("tradingsymbol") != pos_key:
            return
        tradingsymbol = current_position["tradingsymbol"]
        underlying = current_position["underlying"]
        option_type = current_position["option_type"]

    log.info("Monitoring %s | ATR ladder active", tradingsymbol)

    while True:
        with position_lock:
            if current_position.get("tradingsymbol") != tradingsymbol:
                return
            if current_position.get("source") != "legacy_sr":
                return

        if PAPER_TRADE:
            time.sleep(5)
            continue

        try:
            spot = get_spot_ltp(underlying)
            if spot is None:
                time.sleep(3)
                continue

            with position_lock:
                if current_position.get("tradingsymbol") != tradingsymbol:
                    return
                sl_spot = current_position["sl_spot"]
                targets = current_position["targets_spot"]
                hit = current_position["targets_hit"]
                resistance = current_position["resistance"]
                support = current_position["support"]
                entry_spot = current_position["entry_spot"]

                sl_breached = (spot <= sl_spot) if option_type == "CE" else (spot >= sl_spot)
                if sl_breached:
                    exit_position(reason=f"SL hit, spot {spot} vs SL {sl_spot}")
                    return

                for i in range(5):
                    if hit[i]:
                        continue
                    target_reached = (spot >= targets[i]) if option_type == "CE" else (spot <= targets[i])
                    if target_reached:
                        hit[i] = True
                        if i == 4:
                            exit_position(reason=f"T5 hit, spot {spot} — booking complete")
                            return
                        current_position["sl_spot"] = entry_spot if i == 0 else targets[i - 1]
                        log.info("T%d HIT @ spot %s -> SL moved to %s", i + 1, spot, current_position["sl_spot"])
                        break

                if option_type == "CE" and resistance > 0 and spot >= resistance - SR_EXIT_BUFFER:
                    exit_position(reason=f"Near resistance {resistance}, spot {spot}")
                    return
                if option_type == "PE" and support > 0 and spot <= support + SR_EXIT_BUFFER:
                    exit_position(reason=f"Near support {support}, spot {spot}")
                    return

        except Exception as e:
            log.error("Monitor error: %s", e)

        time.sleep(3)


# ═══════════════════════════════════════════
# ===== POSITION OPEN (option + stock) =====
# ═══════════════════════════════════════════
def open_new_position(underlying: str, option_type: str, strike: float, source: str, extra: dict):
    spec = get_spec(underlying)
    exch = spec["order_exch"]

    if PAPER_TRADE:
        tradingsymbol, token, lotsize = f"{underlying}{int(strike)}{option_type}", "0", default_lot(underlying)
        entry_premium = 0.0
    else:
        c = find_option_contract(underlying, strike, option_type)
        tradingsymbol, token = c["symbol"], c["token"]
        lotsize = c["lotsize"] or default_lot(underlying)
        cfg_lot = LOT_SIZE.get(underlying)
        if cfg_lot and c["lotsize"] and cfg_lot != c["lotsize"]:
            log.warning("%s lot size: scrip master %d, config %d — master wala use ho raha hai.",
                        underlying, c["lotsize"], cfg_lot)
        entry_premium = get_ltp(tradingsymbol, token, exch)
        if not entry_premium or entry_premium <= 0:
            raise RuntimeError(f"{tradingsymbol} ka premium nahi mila (market band / LTP 0) — trade skip")

    lots = calculate_lots(underlying, entry_premium, lotsize)
    qty = lots * lotsize

    resp = place_order(tradingsymbol, token, qty, transaction_type="BUY", exchange=exch)
    if not order_ok(resp):
        raise RuntimeError(f"BUY order fail hua: {resp}")

    feed = None if PAPER_TRADE else resolve_underlying_feed(underlying)

    pos_id = f"{tradingsymbol}-{int(time.time() * 1000)}"
    with position_lock:
        current_position.clear()
        current_position.update({
            "pos_id": pos_id,
            "opened_at": time.time(),
            "tradingsymbol": tradingsymbol,
            "token": token,
            "option_type": option_type,
            "underlying": underlying,
            "strike": strike,
            "qty": qty,
            "lots": lots,
            "lotsize": lotsize,
            "entry_premium": entry_premium,
            "source": source,
            "exchange": exch,
            "ul_feed": feed,
            **extra,
        })

    log.info("POSITION OPENED [%s] | %s | lots=%d qty=%d (lot %d) | entry_premium=%.2f | %s",
             source, tradingsymbol, lots, qty, lotsize, entry_premium, exch)

    threading.Thread(target=premium_guard, args=(pos_id,), daemon=True).start()
    if extra.get("backup_sl"):
        threading.Thread(target=backup_sl_guard, args=(pos_id,), daemon=True).start()
    return tradingsymbol, lots, qty


def open_stock_position(name: str, sl: float, price_hint: float):
    """Non-F&O stock, long only, INTRADAY. qty = (capital x risk%) / (price - SL)."""
    tradingsymbol, token = find_stock(name)
    price = price_hint if PAPER_TRADE else get_ltp(tradingsymbol, token, "NSE")
    if not price or price <= sl:
        raise RuntimeError(f"Price {price} aur SL {sl} sahi nahi (long me SL price se neeche chahiye)")

    funds = get_available_funds()
    if funds <= 0:
        raise RuntimeError("Funds pata nahi chale — trade skip")
    qty = int((funds * STOCK_RISK_PCT / 100.0) // (price - sl))
    qty = min(qty, int((funds * FUND_UTILIZATION_PCT) // price))
    if qty < 1:
        raise RuntimeError("Risk ke hisaab se qty 0 aayi — trade skip")

    resp = place_order(tradingsymbol, token, qty, "BUY", exchange="NSE")
    if not order_ok(resp):
        raise RuntimeError(f"BUY order fail hua: {resp}")

    pos_id = f"{tradingsymbol}-{int(time.time() * 1000)}"
    with position_lock:
        current_position.clear()
        current_position.update({
            "pos_id": pos_id, "opened_at": time.time(),
            "tradingsymbol": tradingsymbol, "token": token,
            "option_type": "STOCK", "underlying": name, "strike": None,
            "qty": qty, "lots": 1, "lotsize": 1, "entry_premium": price,
            "entry_underlying": price,
            "source": "stock", "exchange": "NSE", "backup_sl": sl,
            "ul_feed": ("NSE", tradingsymbol, token),
        })
    log.info("STOCK BOUGHT | %s | qty=%d | price=%.2f | SL=%.2f", tradingsymbol, qty, price, sl)
    threading.Thread(target=backup_sl_guard, args=(pos_id,), daemon=True).start()
    return tradingsymbol, qty


# ═══════════════════════════════════════════
# ===== ENTRY GATE (reversal / held / paused / time window) =====
# ═══════════════════════════════════════════
def pre_entry_gate(new_type: str, exch: str, label: str, underlying: str = ""):
    """None = entry aage badh sakti hai, warna ek Flask response (entry nahi leni)."""
    with position_lock:
        if current_position:
            cur = current_position.get("option_type")
            cur_und = current_position.get("underlying")
            # Alag underlying ki position khuli hai: is signal ko kabhi nahi chhedna
            if cur_und != underlying:
                log.info("Doosri underlying (%s) ki position khuli hai — %s (%s) ignore.",
                         cur_und, label, underlying)
                return jsonify({"status": "other_position_open"})
            if cur == new_type:
                log.info("Already in %s, holding position (%s ignored).", cur, label)
                return jsonify({"status": "held"})
            # Same underlying, ulta option signal: purani exit, phir nayi entry
            if cur in ("CE", "PE") and new_type in ("CE", "PE"):
                if not exit_position(reason=f"Reversal signal: {label}"):
                    return jsonify({"status": "error",
                                    "message": "purani position exit nahi hui, nayi entry skip"}), 500
            else:
                return jsonify({"status": "other_position_open"})

    if not bot_state["entries_enabled"]:
        log.info("Entries PAUSED — %s ignore kiya.", label)
        return jsonify({"status": "paused_entry_skipped"})
    if not in_trade_window(exch):
        log.info("Trading window ke bahar (%s) — %s ignore kiya.", exch, label)
        return jsonify({"status": "outside_trading_window"})
    return None


# ═══════════════════════════════════════════
# ===== WEBHOOK ENDPOINT =====
# ═══════════════════════════════════════════
@app.route("/tv-webhook", methods=["POST"])
def tv_webhook():
    payload = request.get_json(force=True)
    log.info("Webhook received: %s",{k: v for k, v in payload.items() if k!= "secret"})

    if payload.get("secret") != WEBHOOK_SECRET:
        log.warning("Rejected webhook: bad/missing secret")
        return jsonify({"status": "error", "message": "unauthorized"}), 401

    signal = payload.get("signal")

    # ───── STOCK entry (non-F&O, long only) ─────
    if signal == "STOCK_BUY":
        try:
            gate = pre_entry_gate("STOCK", "NSE", signal , payload["symbol"].upper())
            if gate:
                return gate
            sym, qty = open_stock_position(
                name=payload["symbol"].upper(),
                sl=float(payload["sl"]),
                price_hint=float(payload.get("price", 0)),
            )
            return jsonify({"status": "order_placed", "symbol": sym, "qty": qty})
        except Exception as e:
            log.exception("STOCK_BUY failed")
            return jsonify({"status": "error", "message": str(e)}), 500

    # ───── GOD SCALPER entry (index + commodity options) ─────
    if signal in ("ITM_CALL_BUY", "ITM_PUT_BUY"):
        try:
            option_type = (payload.get("option_type") or "").upper()
            underlying = (payload.get("underlying") or "").upper()

            # NIFTY ka default hata diya. Underlying missing ya unsupported ho to order nahi jaayega.
            if underlying not in SPECS:
               log.warning("Entry rejected: underlying missing/unsupported: %r", underlying)
               return jsonify({"status": "error", "message": "unsupported underlying"}), 400

            # Signal aur option type ka mel check: CALL ke liye CE, PUT ke liye PE
            expected_type = "CE" if signal == "ITM_CALL_BUY" else "PE"
            if option_type != expected_type:
               log.warning("Entry rejected: signal %s ke saath option_type %r", signal, option_type)
               return jsonify({"status": "error", "message": "signal/option_type mismatch"}), 400

            spec = get_spec(underlying)
            strike = float(payload.get("strike"))
            gate = pre_entry_gate(option_type, spec["order_exch"], signal, underlying)
            if gate:
                return gate

            tradingsymbol, lots, qty = open_new_position(
                underlying=underlying,
                option_type=option_type,
                strike=strike,
                source="god_scalper",
                extra={
                    "entry_underlying": float(payload.get("underlying_entry", 0)),
                    "sl_underlying": float(payload.get("underlying_sl", 0)),
                    "backup_sl": float(payload.get("underlying_sl", 0)) or None,
                    "t1": payload.get("t1"), "t2": payload.get("t2"), "t3": payload.get("t3"),
                    "t4": payload.get("t4"), "t5": payload.get("t5"),
                },
            )
            return jsonify({"status": "order_placed", "symbol": tradingsymbol, "strike": strike,
                            "lots": lots, "qty": qty})

        except Exception as e:
            log.exception("GOD SCALPER entry handling failed")
            return jsonify({"status": "error", "message": str(e)}), 500

    # ───── target hit (sirf log) ─────
    if signal in ("T1_HIT", "T2_HIT", "T3_HIT", "T4_HIT", "T5_HIT"):
        log.info("Target update from indicator: %s @ %s (strike %s)",
                 signal, payload.get("price"), payload.get("strike"))
        return jsonify({"status": "noted"})

    # ───── SL hit (trail SL) -> exit ─────
    if signal in ("SL_HIT_LONG", "SL_HIT_SHORT"):
        with position_lock:
            if not current_position:
                log.info("SL_HIT received but no open position — ignoring.")
                return jsonify({"status": "no_position"})

            sig_und = (payload.get("underlying") or "").upper()
            if sig_und and sig_und != current_position.get("underlying"):
               log.info("SL_HIT %s underlying %s, holding %s — ignore.", signal, sig_und, current_position.get("underlying"))
               return jsonify({"status": "mismatched_ignored"})

            cur = current_position.get("option_type")
            if cur == "STOCK":
                sym = (payload.get("symbol") or "").upper()
                matched = (signal == "SL_HIT_LONG") and (
                    not sym or sym in current_position["tradingsymbol"])
            else:
                expected_type = "CE" if signal == "SL_HIT_LONG" else "PE"
                matched = (cur == expected_type)

            if not matched:
                log.info("SL_HIT (%s) holding %s ke saath match nahi — stray alert ignore.", signal, cur)
                return jsonify({"status": "mismatched_ignored"})

            if exit_position(reason=f"{signal} @ {payload.get('price')}"):
                return jsonify({"status": "exited"})
            return jsonify({"status": "error", "message": "exit order fail hua, position khuli hai"}), 500

    # ───── LEVEL_EXIT ─────
    if signal == "LEVEL_EXIT":
        opt = payload.get("option_type")
        with position_lock:
            if not current_position:
                return jsonify({"status": "no_position"})
            
            sig_und = (payload.get("underlying") or "").upper()
            if sig_und and sig_und != current_position.get("underlying"):
               log.info("SL_HIT %s underlying %s, holding %s — ignore.", signal, sig_und, current_position.get("underlying"))
               return jsonify({"status": "mismatched_ignored"})
            
            if opt and current_position.get("option_type") != opt:
                log.info("LEVEL_EXIT for %s but holding %s — ignored.", opt, current_position.get("option_type"))
                return jsonify({"status": "mismatched_ignored"})
            if exit_position(reason=f"LEVEL_EXIT @ {payload.get('price')}"):
                return jsonify({"status": "exited"})
            return jsonify({"status": "error", "message": "exit order fail hua, position khuli hai"}), 500

    # ───── Legacy BUY/SELL ─────
    if signal in ("BUY", "SELL"):
        log.warning("Legacy BUY/SELL disabled — signal %s ignore kiya.", signal)
        return jsonify({"status": "error", "message": "legacy BUY/SELL disabled"}), 400
    
        symbol_raw = payload.get("symbol", "NIFTY")
        spot = float(payload.get("spot", 0))
        resistance = float(payload.get("resistance", 0))
        support = float(payload.get("support", 0))
        atr = float(payload.get("atr", 0))
        sl_mult = float(payload.get("sl_mult", 1.0))
        t1_mult = float(payload.get("t1_mult", 1.0))
        t3_mult = float(payload.get("t3_mult", 3.0))
        t5_mult = float(payload.get("t5_mult", 5.0))


        underlying = get_underlying_key(symbol_raw)
        option_type = "CE" if signal == "BUY" else "PE"

        gate = pre_entry_gate(option_type, SPECS[underlying]["order_exch"], signal, underlying)
        if gate:
            return gate

        try:
            strike = first_itm_strike(spot, underlying, option_type)

            step_mults = [t1_mult, 2.0, t3_mult, 4.0, t5_mult]
            sign = 1 if option_type == "CE" else -1
            targets_spot = [spot + sign * atr * m for m in step_mults]
            initial_sl_spot = spot - sign * atr * sl_mult

            tradingsymbol, lots, qty = open_new_position(
                underlying=underlying,
                option_type=option_type,
                strike=strike,
                source="legacy_sr",
                extra={
                    "entry_spot": spot,
                    "entry_underlying": spot,
                    "last_spot": spot,
                    "sl_spot": initial_sl_spot,
                    "backup_sl": initial_sl_spot,
                    "targets_spot": targets_spot,
                    "targets_hit": [False] * 5,
                    "resistance": resistance,
                    "support": support,
                },
            )

            threading.Thread(target=monitor_position, args=(tradingsymbol,), daemon=True).start()
            return jsonify({"status": "order_placed", "symbol": tradingsymbol, "strike": strike})

        except Exception as e:
            log.exception("Legacy webhook handling failed")
            return jsonify({"status": "error", "message": str(e)}), 500

    log.warning("Unknown signal type received: %s", signal)
    return jsonify({"status": "error", "message": f"unknown signal: {signal}"}), 400


# ═══════════════════════════════════════════
# ===== CONTROL PAGE (manual controls) =====
# ═══════════════════════════════════════════
def _ctrl_ok() -> bool:
    key = request.values.get("key") or request.headers.get("X-Control-Key") or ""
    return hmac.compare_digest(str(key), str(CONTROL_SECRET))


_CONTROL_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Mahabali Bot Control</title>
<style>
body{font-family:system-ui,sans-serif;max-width:480px;margin:16px auto;padding:0 12px;background:#111;color:#eee}
.card{background:#1c1c1e;border-radius:12px;padding:14px;margin-bottom:12px}
h2{margin:0 0 8px;font-size:17px} .k{color:#9a9a9f}
button{width:100%;padding:16px;margin-top:10px;font-size:17px;border:0;border-radius:10px;color:#fff}
.exit{background:#d62828}.pause{background:#e08a00}.resume{background:#2a9d4a}.both{background:#8a2be2}
.msg{background:#264653;padding:10px;border-radius:8px;margin-bottom:12px}
</style></head><body>
__MSG__
<div class="card"><h2>Bot status</h2>
<div><span class="k">Mode:</span> __MODE__</div>
<div><span class="k">Auto entries:</span> __ENTRIES__</div></div>
<div class="card"><h2>Position</h2><div>__POS__</div></div>
<div class="card"><h2>Controls</h2>
<form method="post" action="/control/exit" onsubmit="return confirm('Position abhi market order se EXIT karni hai?')">
<input type="hidden" name="key" value="__KEY__"><button class="exit">EXIT NOW</button></form>
<form method="post" action="/control/exit_pause" onsubmit="return confirm('EXIT karke naye entries bhi PAUSE karne hain?')">
<input type="hidden" name="key" value="__KEY__"><button class="both">EXIT + PAUSE entries</button></form>
<form method="post" action="/control/pause">
<input type="hidden" name="key" value="__KEY__"><button class="pause">PAUSE new entries</button></form>
<form method="post" action="/control/resume">
<input type="hidden" name="key" value="__KEY__"><button class="resume">RESUME auto entries</button></form>
</div>
<div class="card k" style="font-size:13px">PAUSE me naye trade nahi lagenge, par khuli position ka SL/backup stop
chalta rahega, aur ulta signal aane par purani position band hogi. Restart par bot AUTO par wapas aa jata hai.</div>
</body></html>"""


def render_control(msg: str = "") -> str:
    key = html.escape(request.values.get("key", ""), quote=True)
    with position_lock:
        pos = current_position.copy()

    if pos:
        ep = pos.get("entry_premium") or 0
        if pos.get("backup_sl"):
            stop = f"{pos['backup_sl']:.2f} (permanent SL)"
        elif ep:
            stop = f"{max(ep - PREMIUM_SL_POINTS, 0.0):.2f}"
        else:
            stop = "—"
        age = int(time.time() - pos.get("opened_at", time.time()))
        pos_html = (f"<b>{html.escape(str(pos['tradingsymbol']))}</b><br>"
                    f"qty {pos['qty']} | entry {ep:.2f}<br>"
                    f"backup stop {stop}<br>"
                    f"<span class='k'>{age}s pehle khuli ({html.escape(str(pos.get('source')))})</span>")
    else:
        pos_html = "<span class='k'>Koi position khuli nahi hai</span>"

    page = (_CONTROL_HTML
            .replace("__MSG__", f"<div class='msg'>{html.escape(msg)}</div>" if msg else "")
            .replace("__MODE__", "PAPER (test)" if PAPER_TRADE else "LIVE (asli paisa)")
            .replace("__ENTRIES__", "ON — auto entries chalu" if bot_state["entries_enabled"]
                     else "PAUSED — naye trade nahi")
            .replace("__POS__", pos_html)
            .replace("__KEY__", key))
    return page


@app.route("/control", methods=["GET"])
def control_page():
    if not _ctrl_ok():
        return "unauthorized", 401
    return render_control()


@app.route("/control/<action>", methods=["POST"])
def control_action(action):
    if not _ctrl_ok():
        return "unauthorized", 401

    if action == "pause":
        bot_state["entries_enabled"] = False
        log.warning("CONTROL: naye entries PAUSED.")
        return render_control("Naye entries PAUSE ho gaye.")

    if action == "resume":
        bot_state["entries_enabled"] = True
        log.warning("CONTROL: auto entries RESUMED.")
        return render_control("Auto entries wapas chalu.")

    if action in ("exit", "exit_pause"):
        if action == "exit_pause":
            bot_state["entries_enabled"] = False
        with position_lock:
            had_position = bool(current_position)
            ok = exit_position(reason="MANUAL EXIT (control page)")
        if not had_position:
            msg = "Koi position khuli nahi thi."
        elif ok:
            msg = "Position EXIT ho gayi (ya broker par pehle se band thi)."
        else:
            msg = "EXIT ORDER FAIL hua! AngelOne app me check karke manually band karo."
        if action == "exit_pause":
            msg += " Naye entries PAUSED."
        log.warning("CONTROL: %s -> %s", action, msg)
        return render_control(msg)

    return "unknown action", 404


@app.route("/health", methods=["GET"])
def health():
    if not _ctrl_ok():
        return jsonify({"status": "ok", "paper_trade": PAPER_TRADE})

    with position_lock:
        pos = current_position.copy()

    if not pos:
        return jsonify({"status": "ok", "paper_trade": PAPER_TRADE, "position": "none",
                        "entries_enabled": bot_state["entries_enabled"]})

    entry_premium = pos.get("entry_premium") or 0
    summary = {
        "source": pos.get("source"),
        "symbol": pos["tradingsymbol"],
        "exchange": pos.get("exchange"),
        "option_type": pos["option_type"],
        "strike": pos.get("strike"),
        "lots": pos.get("lots"),
        "lotsize": pos.get("lotsize"),
        "qty": pos["qty"],
        "entry_price": entry_premium,
        "permanent_backup_sl": pos.get("backup_sl"),
        "backup_sl_feed": pos.get("ul_feed"),
    }
    if pos.get("source") in ("god_scalper", "legacy_sr"):
        summary["premium_backup_stop"] = (
            round(max(entry_premium - PREMIUM_SL_POINTS, 0.0), 2) if entry_premium else None)
    if pos.get("source") == "legacy_sr":
        hit_labels = [f"T{i+1}" for i, h in enumerate(pos.get("targets_hit", [])) if h]
        summary.update({
            "entry_spot": pos.get("entry_spot"),
            "current_sl_spot": pos.get("sl_spot"),
            "targets_spot": pos.get("targets_spot"),
            "targets_hit": hit_labels if hit_labels else "none yet",
            "resistance": pos.get("resistance"),
            "support": pos.get("support"),
        })
    elif pos.get("source") == "god_scalper":
        summary.update({
            "entry_underlying": pos.get("entry_underlying"),
            "sl_underlying": pos.get("sl_underlying"),
            "t1": pos.get("t1"), "t2": pos.get("t2"), "t3": pos.get("t3"),
            "t4": pos.get("t4"), "t5": pos.get("t5"),
            "note": "Trail SL indicator sambhalta hai; permanent_backup_sl bot ka fixed backup hai.",
        })

    return jsonify({"status": "ok", "paper_trade": PAPER_TRADE,
                    "entries_enabled": bot_state["entries_enabled"], "position": summary})


# ═══════════════════════════════════════════
# ===== CHECK MODE: python app.py check (koi order nahi) =====
# ═══════════════════════════════════════════
def check_instruments(out=print):
    """Scrip master se har supported underlying verify karta hai: expiry, lot size,
    asli strike step, aur backup-SL ke liye underlying future/index feed."""
    if not scrip_master:
        load_scrip_master()
    out(f"{'NAME':10} {'EXPIRY':11} {'LOT(master)':12} {'LOT(config)':12} {'STRIKE STEP':12} FEED")
    for name, spec in SPECS.items():
        rows = [i for i in scrip_master
                if i.get("name") == name and i.get("exch_seg") in spec["seg"]
                and i.get("instrumenttype") in spec["opt_types"]]
        if not rows:
            out(f"{name:10} ❌ options scrip master me nahi mile (name/exch_seg/instrumenttype check karo)")
            continue
        try:
            exp = nearest_expiry(name, spec["opt_types"], spec["min_days"])
        except RuntimeError as e:
            out(f"{name:10} ❌ {e}")
            continue
        exp_str = exp.strftime("%d%b%Y").upper()
        same = [i for i in rows if (i.get("expiry") or "").upper() == exp_str]
        strikes = sorted({s for i in same for s in _strike_candidates(i, name)
                          if s == _row_strike(i, name)})
        diffs = Counter(round(b - a, 2) for a, b in zip(strikes, strikes[1:]) if b > a)
        step = diffs.most_common(1)[0][0] if diffs else "?"
        lot = same[0].get("lotsize")
        try:
            feed = resolve_underlying_feed(name)
        except Exception as e:
            feed = f"error: {e}"
        out(f"{name:10} {exp_str:11} {str(lot):12} {str(LOT_SIZE.get(name, '-')):12} {str(step):12} {feed}")
    out("\nIndicator ke strike step inputs (Pine) upar wale 'STRIKE STEP' se match hone chahiye.")


def _row_strike(inst, underlying):
    """Ek row ka best-guess strike (symbol parse pehle, warna field/100)."""
    sym = inst.get("symbol", "") or ""
    if sym.startswith(underlying) and len(sym) > len(underlying) + 9:
        try:
            return round(float(sym[len(underlying) + 7:-2]), 2)
        except ValueError:
            pass
    try:
        s = float(inst.get("strike", -1))
        return round(s / 100.0, 2) if s > 0 else None
    except (TypeError, ValueError):
        return None


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "check":
        check_instruments()
        sys.exit(0)
    init_broker()
    threading.Thread(target=reconcile_loop, daemon=True).start()
    app.run(host=HOST, port=PORT)