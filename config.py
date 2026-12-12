# Minimum Average Daily Range (Volatility). Any stock below this is ignored globally (except Catalyst).
MIN_ADR_PERCENT = 4.0

# Kept for asta_conditions.py compatibility
MACD_HOOK_COMPRESSION = 0.25

# -----------------------------------------------------
# MASTER STRATEGY TOGGLES
# -----------------------------------------------------
STRATEGIES = {
    "Bullish_TS_Daily": True,
    "Bearish_TS_Daily": True,
    "Bullish_Catalyst": True,
}
