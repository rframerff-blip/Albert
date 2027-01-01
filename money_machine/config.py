"""Caps and prices for the Money Machine. Keys stay in the environment, never here."""
import os
import albert_settings

DB_NAME = albert_settings.mm_db()

# money_machine_ui_spec.md §8. "Today" for the LLM cap is the Asia/Manila day.
DATA_CAP_USD = 50
LLM_MONTH_CAP_USD = 50
LLM_DAY_CAP_USD = 5
LLM_WARN_FRACTION = 0.80

# USD per million tokens. The guard estimates from these, then logs the actual
# cost from the response. Update when a model's price changes.
MODEL_PRICES = {
    "claude-sonnet": {"input": 3.0, "output": 15.0},
    "claude-opus": {"input": 15.0, "output": 75.0},
    "grok": {"input": 3.0, "output": 15.0},
}
DEFAULT_MODEL_PRICE = {"input": 15.0, "output": 75.0}   # unknown model: assume the expensive one

EDGAR_USER_AGENT = os.environ.get("EDGAR_USER_AGENT", "").strip()
MASSIVE_API_KEY = os.environ.get("MASSIVE_API_KEY") or os.environ.get("POLYGON_API_KEY") or ""
FRED_API_KEY = os.environ.get("FRED_API_KEY", "").strip()
FMP_API_KEY = os.environ.get("FMP_API_KEY", "").strip()
BRIEF_TO = os.environ.get("MONEY_BRIEF_TO", "").strip()
ALPACA_KEY_ID = os.environ.get("ALPACA_KEY_ID", "").strip()
ALPACA_SECRET_KEY = os.environ.get("ALPACA_SECRET_KEY", "").strip()
FINNHUB_API_KEY = os.environ.get("FINNHUB_API_KEY", "").strip()
ALERT_CHANNEL = os.environ.get("MONEY_ALERT_CHANNEL", "money-alerts").strip() or "money-alerts"

# FRED series the brief may mention. Phase 1 collectors pull these.
FRED_SERIES = ("DFF", "DGS10", "CPIAUCSL", "UNRATE", "VIXCLS")

SPCX_UNLOCKS = ("2026-12-08", "2027-06-14")

# Optional cohort cutoff for realized trades (set MM_EXPERIMENT_START in env to
# split older baseline trades from newer ones; defaults to 2026-01-01 UTC).
NEW_EXPERIMENT_START = os.environ.get("MM_EXPERIMENT_START", "").strip() or "2026-01-01T00:00:00+00:00"
