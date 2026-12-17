# ===== ANGELONE LOGIN (apni nayi values yahan bharo, file share mat karna) =====
API_KEY       = "CXFLaK7x"
CLIENT_CODE   = "M773841"
PIN           = "2580"
TOTP_SECRET   = "ERPIO6IY6QVRSJI6MAZOQSLQU4"

# ===== TRADING SETTINGS =====
PAPER_TRADE                 = False   # True = sirf log, koi order nahi
ENFORCE_TIME_RULES_IN_PAPER = True
LOTS     = 1
MIN_LOTS = 1
MAX_LOTS = 1
FUND_UTILIZATION_PCT = 0.5            # sirf aadha cash use hoga
PAPER_CAPITAL        = 100000
SL_BUFFER_PTS  = 15
SR_EXIT_BUFFER = 15
PREMIUM_SL_POINTS = 25
STOCK_RISK_PCT = 1.0
INDEX_SPOT = {}

# MCX_MIN_DAYS_TO_EXPIRY: 2 ka matlab 2 din se kam bachi expiry skip hogi
MCX_MIN_DAYS_TO_EXPIRY = 2

# ===== LOT SIZE (AngelOne scrip master ke LOT(master) se) =====
LOT_SIZE = {
    "NIFTY": 65,
    "BANKNIFTY": 30,
    "SENSEX": 20,
    "GOLD": 1,
    "GOLDM": 1,
    "SILVER": 30,
    "SILVERM": 5,
    "CRUDEOIL": 100,
    "CRUDEOILM": 10,
}

# ===== STRIKE STEP (scrip master ke STRIKE STEP se; Pine me bhi same hona chahiye) =====
STRIKE_STEP = {
    "NIFTY": 50,
    "BANKNIFTY": 100,
    "SENSEX": 100,
    "GOLD": 500,
    "GOLDM": 100,
    "SILVER": 1000,
    "SILVERM": 1000,
    "CRUDEOIL": 50,
    "CRUDEOILM": 50,
}

# ===== TRADING WINDOW / EOD (IST) =====
TRADE_WINDOWS = {
    "NFO": ("09:20", "15:00"),
    "BFO": ("09:20", "15:00"),
    "NSE": ("09:20", "15:00"),
    "MCX": ("09:05", "23:00"),
}
EOD_EXIT_TIMES = {
    "NFO": "15:15",
    "BFO": "15:15",
    "NSE": "15:15",
    "MCX": "23:15",
}

EXCH_SEG = {
    "NIFTY": "NFO", "BANKNIFTY": "NFO", "SENSEX": "BFO",
    "GOLD": "MCX", "GOLDM": "MCX", "SILVER": "MCX", "SILVERM": "MCX",
    "CRUDEOIL": "MCX", "CRUDEOILM": "MCX",
}

# ===== WEBHOOK SERVER =====
HOST = "0.0.0.0"
PORT = 5000
WEBHOOK_SECRET = "Manish510851483Trade"   # Pine ke webhookSecret se same

# ===== FILES =====
INSTRUMENT_CACHE_FILE = "instruments_cache.json"
POSITION_STATE_FILE   = "position_state.json"
LOG_FILE              = "mahabali_bot.log"