import concurrent.futures
import importlib
import io
import os
import pkgutil
import pandas as pd
import requests
import yfinance as yf
import logging

logging.getLogger('yfinance').setLevel(logging.CRITICAL)

import strategies
from registry import SCREENER_REGISTRY
import config
import threading

DATA_DIR = "data"
IGNORE_FILE = "data/ignored_tickers.txt"
os.makedirs(DATA_DIR, exist_ok=True)

ignore_lock = threading.Lock()

def get_ignored_tickers() -> set:
    if os.path.exists(IGNORE_FILE):
        with open(IGNORE_FILE, "r") as f:
            return set(line.strip() for line in f if line.strip())
    return set()

def add_to_ignore_list(ticker: str):
    with ignore_lock:
        # Extra check to prevent duplicate writes during threading
        current = get_ignored_tickers()
        if ticker not in current:
            with open(IGNORE_FILE, "a") as f:
                f.write(f"{ticker}\n")

# Dynamically import all strategy modules
for _, module_name, _ in pkgutil.iter_modules(strategies.__path__):
    importlib.import_module(f"strategies.{module_name}")

# ---------------------------------------------------------
# 1. UNIVERSE SELECTION
# ---------------------------------------------------------
def get_all_tickers() -> dict:
    try:
        import glob, re
        all_files = glob.glob("data/*_stocks.csv")
        valid_files = []
        for f in all_files:
            match = re.search(r'(\d{8})_stocks\.csv', f)
            if match:
                valid_files.append((int(match.group(1)), f))
        
        if valid_files:
            valid_files.sort(key=lambda x: x[0])
            target_file = valid_files[-1][1]
        else:
            target_file = "data/stocks_universe.csv"
        
        df = pd.read_csv(target_file)
        
        ticker_col = "Ticker" if "Ticker" in df.columns else df.columns[0]
        zacks_col = "Zacks Rank" if "Zacks Rank" in df.columns else None
        
        ignored = get_ignored_tickers()
        ticker_data = {}
        
        for _, row in df.iterrows():
            t = str(row[ticker_col]).strip().replace('.', '-')
            if t in ignored or t.lower() == "nan" or not t:
                continue
                
            rank = None
            if zacks_col and pd.notna(row[zacks_col]):
                try:
                    rank = int(float(row[zacks_col]))
                except ValueError:
                    pass
                    
            ticker_data[t] = rank

        return ticker_data
        
    except Exception as e:
        print(f"Error reading universe: {e}")
        return {"AAPL": None, "MSFT": None}

# ---------------------------------------------------------
# 3. STOCK EVALUATION (Strategy Only)
# ---------------------------------------------------------
def evaluate_stock(ticker: str, zacks_rank: int, bulk_update: pd.DataFrame = None, latest_market_date: str = None) -> list[dict]:
    results = []
    try:
        hist_file = os.path.join(DATA_DIR, f"cache_{ticker}.csv")
        df_daily = pd.DataFrame()

        # 1. Try to load local history
        if os.path.exists(hist_file):
            try:
                df_daily = pd.read_csv(hist_file, index_col="Date", parse_dates=True)
            except Exception:
                pass
        
        # 2. Extract recent bulk data for this ticker (fast update)
        new_data = pd.DataFrame()
        if bulk_update is not None and not bulk_update.empty:
            try:
                if isinstance(bulk_update.columns, pd.MultiIndex):
                    # Safely extract regardless of whether yfinance groups by (Price, Ticker) or (Ticker, Price)
                    if ticker in bulk_update.columns.get_level_values(1):
                        new_data = bulk_update.xs(ticker, axis=1, level=1)
                    elif ticker in bulk_update.columns.get_level_values(0):
                        new_data = bulk_update.xs(ticker, axis=1, level=0)
                else:
                    new_data = bulk_update
                # Ensure rows without valid prices are dropped
                new_data = new_data.dropna(subset=["Close"])
            except Exception:
                pass
        
        # 3. Combine or download full history if missing
        if df_daily.empty:
            # First time run (or corrupted CSV): pull full 10y history for EMA stability
            df_daily = yf.download(ticker, period="10y", interval="1d", progress=False, auto_adjust=True)
            if df_daily.empty:
                # Automatically blacklist delisted/dead tickers so we never query them again
                add_to_ignore_list(ticker)
                return results
                
            if isinstance(df_daily.columns, pd.MultiIndex):
                df_daily.columns = df_daily.columns.get_level_values(0)
            df_daily = df_daily.dropna(subset=["Close"])
            df_daily.index.name = "Date"
            df_daily.to_csv(hist_file)
        elif not new_data.empty:
            # We have local history and new delta data to compress and merge
            df_daily = pd.concat([df_daily, new_data])
            df_daily = df_daily[~df_daily.index.duplicated(keep="last")].sort_index()
            df_daily = df_daily.dropna(subset=["Close"])
            df_daily = df_daily.tail(2500)  # Retain ~10 years exactly
            df_daily.to_csv(hist_file)
        else:
            df_daily = df_daily.dropna(subset=["Close"])
        
        # 4. If latest market session date is known, verify stock is not stale
        if latest_market_date and not df_daily.empty:
            curr_date = df_daily.index[-1].strftime("%Y%m%d")
            if curr_date != latest_market_date:
                try:
                    delta = yf.download(ticker, period="5d", interval="1d", progress=False, auto_adjust=True)
                    if not delta.empty:
                        if isinstance(delta.columns, pd.MultiIndex):
                            delta.columns = delta.columns.get_level_values(0)
                        delta = delta.dropna(subset=["Close"])
                        if not delta.empty:
                            df_daily = pd.concat([df_daily, delta])
                            df_daily = df_daily[~df_daily.index.duplicated(keep="last")].sort_index()
                            df_daily = df_daily.tail(2500)
                            df_daily.to_csv(hist_file)
                except Exception:
                    pass

            # Exclude stock if it is missing the latest session (halted, delisted, or unupdated)
            if df_daily.empty or df_daily.index[-1].strftime("%Y%m%d") != latest_market_date:
                return results
        
        is_catalyst_enabled = getattr(config, "STRATEGIES", {}).get("Bullish_Catalyst", True)
        
        # Check if stock has enough history
        min_bars = 25 if is_catalyst_enabled else 250
        if df_daily.empty or len(df_daily) < min_bars:
            return results

        resample_rules = {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}
        df_weekly = df_daily.resample("W-FRI").agg(resample_rules).dropna()
        df_monthly = df_daily.resample("ME").agg(resample_rules).dropna()

        has_long_history = len(df_monthly) >= 30 and len(df_weekly) >= 35

        # Global Volatility Check (Drop boring stocks early, unless evaluating Catalyst)
        recent_adr = ((df_daily["High"] - df_daily["Low"]) / df_daily["Close"] * 100).tail(20).mean()
        adr_passed = recent_adr >= getattr(config, "MIN_ADR_PERCENT", 0)

        # Calculate dates correctly because stock.history uses timezone-aware datetime index
        market_date = df_daily.index[-1].strftime("%Y%m%d")
        close_price = round(float(df_daily["Close"].iloc[-1]), 2)

        for screen_name, screen_func in SCREENER_REGISTRY.items():
            # Check the config file to see if the user manually disabled this strategy
            if not getattr(config, "STRATEGIES", {}).get(screen_name, True):
                continue

            # Catalyst strategy exemptions: exempt from historical ADR check and long-history requirement
            if screen_name == "Bullish_Catalyst":
                pass
            else:
                if not adr_passed or not has_long_history:
                    continue
                
            # Zacks Rank Filter Logic (Catalyst is exempt from Zacks rank 4/5 restriction)
            name_lower = screen_name.lower()
            if zacks_rank is not None and screen_name != "Bullish_Catalyst":
                if "bullish" in name_lower and zacks_rank in [4, 5]:
                    continue
                if "bearish" in name_lower and zacks_rank in [1, 2]:
                    continue
                
            try:
                res = screen_func(df_daily, df_weekly, df_monthly)
                is_hit = False
                tags = ""
                
                if isinstance(res, tuple):
                    is_hit = res[0]
                else:
                    is_hit = res
                    
                if is_hit:
                    row = {
                        "marketdate": market_date,
                        "screener_name": screen_name,
                        "stock": ticker
                    }
                    results.append(row)
            except Exception:
                continue

    except Exception:
        return results

    return results

# ---------------------------------------------------------
# 4. RUNNER & PERSISTENCE
# ---------------------------------------------------------
def run_scan():
    tickers_dict = get_all_tickers()
    tickers = list(tickers_dict.keys())
    total = len(tickers)
    
    active_screens = [name for name in SCREENER_REGISTRY.keys() if getattr(config, "STRATEGIES", {}).get(name, True)]
    
    names_map = {
        "Bullish_TS_Daily": "Bullish_daily", "Bullish_TS_Hourly": "Bullish_hourly",
        "Bearish_TS_Daily": "Bearish_daily", "Bearish_TS_Hourly": "Bearish_hourly",
        "Bullish_Daily_2": "Bullish_daily_2", "Bearish_Daily_2": "Bearish_daily_2",
        "Bullish_FUT": "Bullish_ready", "Bearish_FUT": "Bearish_ready",
        "Bullish_4os": "Bullish_4os", "Bearish_4os": "Bearish_4os",
        "Bullish_Catalyst": "Bullish_catalyst",
        "Bullish_Hook": "Bullish_hook", "Bearish_Hook": "Bearish_hook"
    }
    short_screens = [names_map.get(name, name) for name in active_screens]
    # Print removed per user request
    
    # Determine latest market trading session date via SPY
    latest_market_date = None
    needs_update = True
    try:
        spy = yf.download("SPY", period="5d", progress=False)
        if not spy.empty:
            remote_last = spy.index[-1]
            if remote_last.tzinfo is not None:
                remote_last = remote_last.tz_localize(None)
            latest_market_date = remote_last.strftime("%Y%m%d")
            
            # Check if local cache is already up-to-date
            if total > 0:
                hist_file = os.path.join(DATA_DIR, f"cache_{tickers[0]}.csv")
                if os.path.exists(hist_file):
                    df_test = pd.read_csv(hist_file, index_col="Date", parse_dates=True)
                    if not df_test.empty:
                        local_last = df_test.index[-1]
                        if local_last.tzinfo is not None:
                            local_last = local_last.tz_localize(None)
                        if local_last >= remote_last:
                            print("Local database is fully up-to-date. Instantly processing from cache...")
                            needs_update = False
        else:
            print("Yahoo Finance API rate limit detected. Bypassing massive bulk download to protect cache...")
            needs_update = False
    except Exception as e:
        print(f"Market date check failed: {e}")

    if needs_update:
        print("Fetching latest delta updates from Yahoo Finance...")
        # Chunk into groups of 500 to avoid payload loss or request truncation
        chunk_size = 500
        dfs = []
        for i in range(0, len(tickers), chunk_size):
            chunk = tickers[i:i + chunk_size]
            try:
                c_df = yf.download(chunk, period="5d", interval="1d", progress=False, auto_adjust=True)
                if not c_df.empty:
                    dfs.append(c_df)
            except Exception:
                pass
        bulk_update = pd.concat(dfs, axis=1) if dfs else None
    else:
        bulk_update = None

    all_matches = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        future_to_ticker = {executor.submit(evaluate_stock, t, tickers_dict[t], bulk_update, latest_market_date): t for t in tickers}
        for future in concurrent.futures.as_completed(future_to_ticker):
            res = future.result()
            if res:
                all_matches.extend(res)

    csv_file = "output/screener_results.csv"
    cat_hist_file = "output/catalyst_history.csv"
    os.makedirs("output", exist_ok=True)

    names_map = {
        "Bullish_TS_Daily": "Bullish_daily",
        "Bullish_TS_Hourly": "Bullish_hourly",
        "Bullish_Daily_2": "Bullish_daily_2",
        "Bearish_Daily_2": "Bearish_daily_2",
        "Bearish_TS_Daily": "Bearish_daily",
        "Bearish_TS_Hourly": "Bearish_hourly",
        "Bullish_FUT": "Bullish_ready",
        "Bearish_FUT": "Bearish_ready",
        "Bullish_4os": "Bullish_4os",
        "Bearish_4os": "Bearish_4os",
        "Bullish_Catalyst": "Bullish_catalyst",
        "Bullish_Hook": "Bullish_hook",
        "Bearish_Hook": "Bearish_hook",
        "Bullish_Pullback": "Bullish_pullback",
        "Bearish_Pullback": "Bearish_pullback"
    }

    # -----------------------------------------------------
    # INCREMENTAL CATALYST ACCUMULATION
    # -----------------------------------------------------
    if os.path.exists(cat_hist_file):
        try:
            df_cat_hist = pd.read_csv(cat_hist_file, dtype=str)
        except Exception:
            df_cat_hist = pd.DataFrame(columns=["date", "stock"])
    else:
        df_cat_hist = pd.DataFrame(columns=["date", "stock"])

    today_catalysts = []
    if all_matches:
        for m in all_matches:
            if latest_market_date and str(m.get("marketdate")) != str(latest_market_date):
                continue
            s_name = names_map.get(m.get("screener_name"), m.get("screener_name"))
            if s_name == "Bullish_catalyst":
                today_catalysts.append(m["stock"])

    date_str = str(latest_market_date) if latest_market_date else pd.Timestamp.now().strftime("%Y%m%d")
    if today_catalysts:
        new_cat_rows = pd.DataFrame([{"date": date_str, "stock": s} for s in today_catalysts])
        df_cat_hist = pd.concat([df_cat_hist, new_cat_rows], ignore_index=True)
        df_cat_hist = df_cat_hist.drop_duplicates(subset=["date", "stock"])

    days_to_keep = getattr(config, "CATALYST_DAYS_TO_KEEP", 5)
    if days_to_keep and days_to_keep > 0 and not df_cat_hist.empty:
        unique_dates = sorted(df_cat_hist["date"].unique())
        valid_dates = set(unique_dates[-days_to_keep:])
        df_cat_hist = df_cat_hist[df_cat_hist["date"].isin(valid_dates)]

    df_cat_hist.to_csv(cat_hist_file, index=False)
    accumulated_catalysts = df_cat_hist["stock"].unique().tolist() if not df_cat_hist.empty else []

    df_new = pd.DataFrame(all_matches) if all_matches else pd.DataFrame()
    if not df_new.empty and latest_market_date:
        df_new = df_new[df_new["marketdate"] == latest_market_date]

    if not df_new.empty:
        df_new["screener_name"] = df_new["screener_name"].replace(names_map)

        def get_strategy_rank(val):
            if pd.isna(val): return 99
            s = str(val).upper()
            if "READY" in s: return 0  
            if "HOOK" in s: return 1
            if "PULLBACK" in s: return 2
            # Exact ranking enforced below
            if "DAILY_2" in s: return 4
            if "DAILY" in s: return 3
            if "HOURLY" in s: return 5
            if "4OS" in s: return 6
            if "CATALYST" in s: return 7
            return 99
            
        df_new["is_bull"] = df_new["screener_name"].str.startswith("Bullish")
        df_new["strategy_rank"] = df_new["screener_name"].apply(get_strategy_rank)
        
        # Sort hierarchy: Bullish first -> Strategy -> Screener Name -> Ticker
        df_new = df_new.sort_values(by=["is_bull", "strategy_rank", "screener_name", "stock"], ascending=[False, True, True, True])
        df_new = df_new.drop(columns=["is_bull", "strategy_rank"])

        # Overwrite output CSV with only today's results (no historical accumulation)
        df_new.to_csv(csv_file, index=False)

        # -----------------------------------------------------
        # TRADINGVIEW WATCHLIST EXPORT BUILDER
        # -----------------------------------------------------
        print("\n" + "=" * 80)
        print("                      TRADINGVIEW WATCHLIST EXPORT                       ")
        print("=" * 80)
        
        for strategy in df_new["screener_name"].unique():
            if strategy == "Bullish_catalyst":
                continue
            tickers = df_new[df_new["screener_name"] == strategy]["stock"].unique().tolist()
            if tickers:
                ticker_string = ",".join(tickers)
                print(f"###{strategy},{ticker_string},")
        
        # Always output accumulated incremental catalyst list
        if accumulated_catalysts:
            print(f"###Bullish_catalyst,{','.join(accumulated_catalysts)},")
                
        print("=" * 80 + "\n")
        
    else:
        print("\nNo matches found today across any registered screeners.")
        if not os.path.exists(csv_file):
            pd.DataFrame(columns=["marketdate", "screener_name", "stock"]).to_csv(csv_file, index=False)
        
        if accumulated_catalysts:
            print("\n" + "=" * 80)
            print("                      TRADINGVIEW WATCHLIST EXPORT                       ")
            print("=" * 80)
            print(f"###Bullish_catalyst,{','.join(accumulated_catalysts)},")
            print("=" * 80 + "\n")

if __name__ == "__main__":
    run_scan()