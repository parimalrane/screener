import argparse
import glob
import os
import re
import subprocess
from datetime import datetime
import data_loader

HEAVY_NOTIONAL = 500_000
HEAVY_OI_CHG = 2_000
HEAVY_LONG_VOL = 2_500
HEAVY_LONG_NOTIONAL = 250_000

CLAUDE_PROMPT = """Act as an institutional options flow analyst for NEXT-DAY SWING TRADING. Keep it ultra-concise (less is more).
Primary focus = Option Sellers (TMG/TMJ); Secondary confirmation = Heavy-Volume Long Flow (LOB/LOC).
Definitions (do not reinterpret):
- TMG (PRIMARY STRONG - Short Covering / Panic): OI down + Price up -> Call = Bullish squeeze, Put = Bearish flush
- TMJ (PRIMARY MILD - Short Build-Up / Wall): OI up + Price down -> Put = Bullish support floor, Call = Bearish resistance ceiling
- LOB (SECONDARY CLUE - Heavy-Vol Long Build-Up): OI up + Price up -> Call = Bullish momentum buying, Put = Bearish downside bet
- LOC (SECONDARY CLUE - Heavy-Vol Long Covering): OI down + Price down -> Put = Bullish put-long covering, Call = Bearish call-long covering

For each stock, reply in at most 4 short bullets:
- Bias & Confidence: Bullish / Bearish / Neutral (High / Med / Low)
- Key Tomorrow Levels: Exact support/resistance/squeeze strikes to watch
- Flow Context: 1 short phrase (seller squeeze/walls + whether heavy LOB/LOC confirms or diverges + 5D shift)
- Swing Plan: 1-sentence next-day trigger & invalidation
If multiple stocks, end with a 1-line Top Pick ranking.
"""


def get_available_dates():
    """Return sorted list of (datetime, 'MM-DD-YYYY') from data/ option files."""
    dates = {}
    for pattern in [
        "data/most-active-stock-options-*.csv",
        "data/stocks-increase-change-in-open-interest-*.csv",
        "data/stocks-decrease-change-in-open-interest-*.csv",
        "data/unusual-stock-options-activity-*.csv",
    ]:
        for f in glob.glob(pattern):
            m = re.search(r"(\d{2}-\d{2}-\d{4})\.csv$", os.path.basename(f))
            if m:
                ds = m.group(1)
                try:
                    dt = datetime.strptime(ds, "%m-%d-%Y")
                    dates[dt] = ds
                except ValueError:
                    pass
    return sorted(dates.items(), key=lambda x: x[0])


_CSV_CACHE = {}
_PRIOR_CACHE = {}


def load_rows_for_symbol(filepath, symbol):
    if filepath not in _CSV_CACHE:
        if not os.path.exists(filepath):
            _CSV_CACHE[filepath] = {}
        else:
            grouped = {}
            for r in data_loader.read_csv(filepath):
                s = r.get("Symbol", "").strip().upper()
                if s:
                    grouped.setdefault(s, []).append(r)
            _CSV_CACHE[filepath] = grouped
    return _CSV_CACHE[filepath].get(symbol, [])


def get_prior_snapshot(date_obj):
    if date_obj not in _PRIOR_CACHE:
        _PRIOR_CACHE[date_obj] = data_loader.load_prior_snapshot(date_obj)
    return _PRIOR_CACHE[date_obj]


def get_contract_price(r):
    bid = data_loader.to_num(r.get("Bid"))
    ask = data_loader.to_num(r.get("Ask"))
    if bid == bid and ask == ask:
        return (bid + ask) / 2.0
    latest = data_loader.to_num(r.get("Latest"))
    if latest == latest:
        return latest
    return float("nan")


def format_moneyness(opt_type, strike_str, underlying, raw_moneyness=""):
    if underlying == underlying and underlying > 0:
        try:
            s = float(str(strike_str).replace("$", "").replace(",", ""))
            diff = abs(s - underlying) / underlying
            diff_str = f"{diff * 100:.1f}%"
            if diff < 0.01:
                return f"ATM {diff_str}"
            label = "OTM"
            if opt_type.lower() == "call" and s < underlying:
                label = "ITM"
            elif opt_type.lower() == "put" and s > underlying:
                label = "ITM"
            return f"{label} {diff_str}"
        except Exception:
            pass
    return raw_moneyness or ""


def classify_contract(opt_type, oi_chg, price_diff):
    """
    4-quadrant options flow classification:
      TMG (Short Covering, STRONG): OI < 0, Price > 0  -> Call=BULLISH, Put=BEARISH
      LOB (Long Build-Up)         : OI > 0, Price > 0  -> Call=BULLISH, Put=BEARISH
      TMJ (Short Build-Up, MILD)  : OI > 0, Price < 0  -> Put=BULLISH,  Call=BEARISH
      LOC (Long Covering/Unwind)  : OI < 0, Price < 0  -> Put=BULLISH,  Call=BEARISH
    """
    is_call = opt_type.lower() == "call"
    is_put = opt_type.lower() == "put"

    if price_diff != price_diff:  # NaN (no prior snapshot)
        sig = "OI+" if oi_chg > 0 else "OI-"
        return sig, "UNCONF", 5

    if oi_chg < 0 and price_diff > 0:
        bias = "BULLISH" if is_call else ("BEARISH" if is_put else "NEUTRAL")
        return "TMG", bias, 1
    elif oi_chg > 0 and price_diff > 0:
        bias = "BULLISH" if is_call else ("BEARISH" if is_put else "NEUTRAL")
        return "LOB", bias, 2
    elif oi_chg > 0 and price_diff < 0:
        bias = "BULLISH" if is_put else ("BEARISH" if is_call else "NEUTRAL")
        return "TMJ", bias, 3
    elif oi_chg < 0 and price_diff < 0:
        bias = "BULLISH" if is_put else ("BEARISH" if is_call else "NEUTRAL")
        return "LOC", bias, 4
    else:
        sig = "FLAT+" if oi_chg > 0 else "FLAT-"
        return sig, "NEUTRAL", 5


def analyze_date(symbol, date_obj, date_str):
    active_path = f"data/most-active-stock-options-{date_str}.csv"
    decoi_path = f"data/stocks-decrease-change-in-open-interest-{date_str}.csv"
    incoi_path = f"data/stocks-increase-change-in-open-interest-{date_str}.csv"
    unusual_path = f"data/unusual-stock-options-activity-{date_str}.csv"

    active_rows = load_rows_for_symbol(active_path, symbol)
    decoi_rows = load_rows_for_symbol(decoi_path, symbol)
    incoi_rows = load_rows_for_symbol(incoi_path, symbol)
    unusual_rows = load_rows_for_symbol(unusual_path, symbol)

    active_info = active_rows[0] if active_rows else None
    underlying = data_loader.to_num(active_info.get("Latest")) if active_info else float("nan")

    # Map unusual Vol/OI by (Type, Strike, Exp Date)
    voloi_map = {}
    for r in unusual_rows:
        k = (r.get("Type", ""), r.get("Strike", ""), r.get("Exp Date", ""))
        voloi_map[k] = r.get("Vol/OI", "")
        if underlying != underlying:
            underlying = data_loader.to_num(r.get("Price~"))

    prior_prices = get_prior_snapshot(date_obj)

    entries = []
    seen = set()

    for source_rows in (decoi_rows, incoi_rows):
        for r in source_rows:
            opt_type = (r.get("Type") or "").strip()
            strike = (r.get("Strike") or "").strip()
            exp = (r.get("Exp Date") or "").strip()
            if not opt_type or not strike or not exp:
                continue

            if underlying != underlying:
                underlying = data_loader.to_num(r.get("Price~"))

            oi_chg_raw = r.get("OI %Chg") if "OI %Chg" in r else r.get("OI Chg")
            oi_chg = data_loader.to_num(oi_chg_raw)
            if oi_chg != oi_chg or oi_chg == 0:
                continue

            dedup_key = (opt_type, strike, exp, oi_chg)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)

            mid_today = get_contract_price(r)
            snap_key = (symbol, opt_type, strike, exp)

            raw_change = data_loader.to_num(
                r.get("Change") or r.get("Net Change") or r.get("Price Change")
            )
            if raw_change == raw_change:
                price_diff = raw_change
            elif prior_prices is not None and snap_key in prior_prices and mid_today == mid_today:
                price_diff = mid_today - prior_prices[snap_key]
            else:
                price_diff = float("nan")

            dte_val = data_loader.to_num(r.get("DTE"))
            if dte_val != dte_val:
                try:
                    dte_val = (datetime.strptime(exp, "%Y-%m-%d") - date_obj).days
                except Exception:
                    dte_val = 0
            dte = int(dte_val)

            sig, bias, rank = classify_contract(opt_type, oi_chg, price_diff)
            notional = (
                abs(oi_chg) * mid_today * 100.0
                if mid_today == mid_today
                else 0.0
            )
            is_heavy = (notional >= HEAVY_NOTIONAL) or (abs(oi_chg) >= HEAVY_OI_CHG)
            open_int = data_loader.to_num(r.get("Open Int"))
            volume = data_loader.to_num(r.get("Volume"))
            vol_oi = voloi_map.get((opt_type, strike, exp)) or r.get("Vol/OI", "")
            moneyness = format_moneyness(opt_type, strike, underlying, r.get("Moneyness", ""))

            entries.append({
                "exp": exp,
                "dte": dte,
                "type": opt_type,
                "strike": strike,
                "moneyness": moneyness,
                "sig": sig,
                "bias": bias,
                "rank": rank,
                "oi_chg": oi_chg,
                "open_int": open_int,
                "volume": volume,
                "price": mid_today,
                "price_diff": price_diff,
                "notional": notional,
                "is_heavy": is_heavy,
                "vol_oi": vol_oi,
            })

    return {
        "date_obj": date_obj,
        "date_str": date_str,
        "active": active_info,
        "underlying": underlying,
        "entries": entries,
        "unusual": unusual_rows,
    }


def compute_verdict(entries):
    bull_notional = sum(e["notional"] for e in entries if e["bias"] == "BULLISH")
    bear_notional = sum(e["notional"] for e in entries if e["bias"] == "BEARISH")
    bull_oi = sum(abs(e["oi_chg"]) for e in entries if e["bias"] == "BULLISH")
    bear_oi = sum(abs(e["oi_chg"]) for e in entries if e["bias"] == "BEARISH")

    # Weighted score: TMG (strong=3.0), TMJ (mild=1.5) -- seller flow only
    weights = {"TMG": 3.0, "TMJ": 1.5}
    bull_score = sum(
        weights.get(e["sig"], 0.0) * max(e["notional"], 1.0)
        for e in entries
        if e["bias"] == "BULLISH"
    )
    bear_score = sum(
        weights.get(e["sig"], 0.0) * max(e["notional"], 1.0)
        for e in entries
        if e["bias"] == "BEARISH"
    )

    total_score = bull_score + bear_score
    if total_score == 0:
        verdict = "NO CONFIRMED SIGNAL"
    else:
        ratio = bull_score / total_score
        if ratio >= 0.75:
            verdict = "STRONGLY BULLISH"
        elif ratio >= 0.60:
            verdict = "BULLISH"
        elif ratio <= 0.25:
            verdict = "STRONGLY BEARISH"
        elif ratio <= 0.40:
            verdict = "BEARISH"
        else:
            verdict = "MIXED / SIDEWAYS"

    return {
        "verdict": verdict,
        "bull_notional": bull_notional,
        "bear_notional": bear_notional,
        "bull_oi": bull_oi,
        "bear_oi": bear_oi,
    }


def fmt_usd(val):
    if val >= 1_000_000:
        return f"${val / 1_000_000:.2f}M"
    if val >= 1_000:
        return f"${val / 1_000:.0f}K"
    return f"${int(val)}"


def fmt_strike(strike_str):
    try:
        v = float(str(strike_str).replace("$", "").replace(",", ""))
        return f"{int(v)}" if v.is_integer() else f"{v:g}"
    except Exception:
        return str(strike_str)


def fmt_dist(strike_str, underlying):
    if underlying == underlying and underlying > 0:
        try:
            s = float(str(strike_str).replace("$", "").replace(",", ""))
            pct = ((s - underlying) / underlying) * 100.0
            return f"{pct:+.1f}%"
        except Exception:
            pass
    return ""


def format_report(symbol, current, history):
    lines = []
    date_str = current["date_str"]
    active = current["active"]
    entries = current["entries"]
    underlying = current["underlying"]

    lines.append("=" * 84)

    # Compact 1-line quote header
    if active:
        latest_num = data_loader.to_num(active.get("Latest"))
        px_str = f"${latest_num:.2f}" if latest_num == latest_num else f"${active.get('Latest', '')}"
        pct = active.get("%Change", "").strip()
        ivr = active.get("IV Rank", "").strip()
        try:
            ivr_f = f"{float(ivr.replace('%', '')):.1f}%"
        except Exception:
            ivr_f = ivr
        lines.append(f"  {symbol:<6} {px_str} ({pct})  |  IVR {ivr_f}  |  {date_str}")
    elif underlying == underlying:
        lines.append(f"  {symbol:<6} ~${underlying:.2f}  |  {date_str}")
    else:
        lines.append(f"  {symbol:<6} No quote  |  {date_str}")

    # Verdict line (TMG & TMJ only)
    seller_flow = [e for e in entries if e["sig"] in ("TMG", "TMJ")]
    v = compute_verdict(seller_flow)
    tmg_cnt = sum(1 for e in seller_flow if e["sig"] == "TMG")
    tmj_cnt = sum(1 for e in seller_flow if e["sig"] == "TMJ")
    lines.append(
        f"  VERDICT: {v['verdict']}  |  "
        f"Bull {fmt_usd(v['bull_notional'])} vs Bear {fmt_usd(v['bear_notional'])}  "
        f"(TMG: {tmg_cnt} | TMJ: {tmj_cnt})"
    )
    lines.append("-" * 84)

    # Filter to high-conviction swing signals (DTE<=60, within 15% of spot or >=$2M block)
    def is_swing_relevant(e):
        if e["dte"] > 60:
            return False
        m_pct = 0.0
        try:
            m_pct = float(e["moneyness"].split()[-1].replace("%", ""))
        except Exception:
            pass
        return (m_pct <= 15.0) or (e["notional"] >= 2_000_000)

    filtered = [e for e in seller_flow if is_swing_relevant(e)]
    if not filtered and seller_flow:
        filtered = [e for e in seller_flow if e["dte"] <= 90] or seller_flow

    top_entries = sorted(filtered, key=lambda x: -x["notional"])[:5]

    # Key next-day levels distilled from top seller signals
    def sorted_strikes(items):
        vals = sorted(set(items), key=lambda s: float(str(s).replace("$", "").replace(",", "")))
        return ", ".join(fmt_strike(s) for s in vals)

    level_parts = []
    call_sq = [e["strike"] for e in top_entries if e["sig"] == "TMG" and e["type"].lower() == "call"]
    put_sq = [e["strike"] for e in top_entries if e["sig"] == "TMG" and e["type"].lower() == "put"]
    put_wall = [e["strike"] for e in top_entries if e["sig"] == "TMJ" and e["type"].lower() == "put"]
    call_wall = [e["strike"] for e in top_entries if e["sig"] == "TMJ" and e["type"].lower() == "call"]

    if call_sq:
        level_parts.append(f"Call Squeeze: {sorted_strikes(call_sq)}")
    if put_sq:
        level_parts.append(f"Put Flush: {sorted_strikes(put_sq)}")
    if put_wall:
        level_parts.append(f"Put Floor: {sorted_strikes(put_wall)}")
    if call_wall:
        level_parts.append(f"Call Wall: {sorted_strikes(call_wall)}")

    lines.append(f"  LEVELS:  {'  |  '.join(level_parts) if level_parts else 'No confirmed seller levels'}")

    # Compact Top 5 Seller Signals table
    if top_entries:
        lines.append("  SELLER FLOW (Top 5, DTE<=60):")
        for e in top_entries:
            exp_short = e["exp"][5:].replace("-", "/") if len(e["exp"]) >= 10 else e["exp"]
            opt_c = "C" if e["type"].lower() == "call" else "P"
            contract = f"{exp_short} {fmt_strike(e['strike'])}{opt_c}"
            dist = fmt_dist(e["strike"], underlying)
            bias_short = "BULL" if e["bias"] == "BULLISH" else ("BEAR" if e["bias"] == "BEARISH" else "NEUT")
            p_str = f"${e['price']:.2f}" if e["price"] == e["price"] else "N/A"
            pd_str = f"({e['price_diff']:+.2f})" if e["price_diff"] == e["price_diff"] else ""
            lines.append(
                f"    {e['sig']} {bias_short:<4} {contract:<12} ({e['dte']:>2}d, {dist:>6}) | "
                f"OI {int(e['oi_chg']):>+8,} | {p_str:>7} {pd_str:<8} | {fmt_usd(e['notional']):>7}"
            )

    # Secondary Clue: Heavy-Volume Long Build-Up (LOB) & Long Covering/Unwind (LOC)
    long_clues = []
    for e in entries:
        if e["sig"] not in ("LOB", "LOC"):
            continue
        if not is_swing_relevant(e):
            continue
        vol = e["volume"] if e["volume"] == e["volume"] else 0.0
        if vol >= HEAVY_LONG_VOL and (e["notional"] >= HEAVY_LONG_NOTIONAL or vol >= 5_000 and e["notional"] >= 100_000):
            long_clues.append(e)

    long_clues = sorted(long_clues, key=lambda x: -(x["volume"] if x["volume"] == x["volume"] else 0.0))[:3]
    if long_clues:
        lines.append("  LONG CLUES (Heavy Vol LOB/LOC, Top 3):")
        for e in long_clues:
            exp_short = e["exp"][5:].replace("-", "/") if len(e["exp"]) >= 10 else e["exp"]
            opt_c = "C" if e["type"].lower() == "call" else "P"
            contract = f"{exp_short} {fmt_strike(e['strike'])}{opt_c}"
            dist = fmt_dist(e["strike"], underlying)
            bias_short = "BULL" if e["bias"] == "BULLISH" else ("BEAR" if e["bias"] == "BEARISH" else "NEUT")
            vol_i = int(e["volume"]) if e["volume"] == e["volume"] else 0
            lines.append(
                f"    {e['sig']} {bias_short:<4} {contract:<12} ({e['dte']:>2}d, {dist:>6}) | "
                f"Vol {vol_i:>7,} | OI {int(e['oi_chg']):>+7,} | {fmt_usd(e['notional']):>7}"
            )

    # Compact 1-line multi-day flow pulse
    if len(history) > 1:
        pulse = []
        for h in history:
            hv = compute_verdict([e for e in h["entries"] if e["sig"] in ("TMG", "TMJ")])
            d_short = h["date_str"][:5].replace("-", "/")
            pct_raw = h["active"].get("%Change", "").strip() if h["active"] else ""
            try:
                pct_s = f"{float(pct_raw.replace('%', '')):+.1f}%"
            except Exception:
                pct_s = pct_raw
            if hv["verdict"] == "NO CONFIRMED SIGNAL":
                tag = "--"
            elif "BULLISH" in hv["verdict"]:
                tag = f"BULL {fmt_usd(hv['bull_notional'])}"
            elif "BEARISH" in hv["verdict"]:
                tag = f"BEAR {fmt_usd(hv['bear_notional'])}"
            else:
                tag = "MIXED"
            pulse.append(f"{d_short} {pct_s} ({tag})".replace("  ", " "))
        lines.append("  5D FLOW: " + "  >  ".join(pulse))

    lines.append("=" * 84)
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description="Deep single or multi-stock options flow review.")
    ap.add_argument("symbols", nargs="+", help="One or more ticker symbols (comma or space separated, e.g. ANT,AMZN,NVDA)")
    ap.add_argument("--date", default=None, help="Target date in MM-DD-YYYY (default: latest available)")
    ap.add_argument("--days", type=int, default=5, help="Number of recent sessions for multi-day trend (default: 5)")
    ap.add_argument("--out", default=None, help="Optional output file path")
    args = ap.parse_args()

    # Parse comma/space separated tickers and auto-detect optional trailing MM-DD-YYYY date
    raw_tokens = []
    for item in args.symbols:
        for part in item.split(","):
            p = part.strip()
            if p:
                raw_tokens.append(p)

    date_arg = args.date
    if not date_arg and raw_tokens and re.match(r"^\d{2}-\d{2}-\d{4}$", raw_tokens[-1]):
        date_arg = raw_tokens.pop()

    # Deduplicate tickers while preserving order
    symbols = []
    seen_syms = set()
    for t in raw_tokens:
        u = t.upper()
        if u not in seen_syms:
            seen_syms.add(u)
            symbols.append(u)

    if not symbols:
        print("[ERROR] No stock tickers provided. Example: oi.bat ANT,AMZN,NVDA")
        return

    avail = get_available_dates()
    if not avail:
        print("[ERROR] No Barchart option CSV files found in data/.")
        return

    if date_arg:
        try:
            target_dt = datetime.strptime(date_arg.strip(), "%m-%d-%Y")
            target_str = date_arg.strip()
        except ValueError:
            print(f"[ERROR] Invalid date format '{date_arg}'. Expected MM-DD-YYYY.")
            return
    else:
        target_dt, target_str = avail[-1]

    # Build multi-day history up to target_dt
    hist_dates = [(dt, ds) for dt, ds in avail if dt <= target_dt][-max(args.days, 1):]
    if not hist_dates or hist_dates[-1][0] != target_dt:
        hist_dates.append((target_dt, target_str))

    reports = []
    for symbol in symbols:
        history = [analyze_date(symbol, dt, ds) for dt, ds in hist_dates]
        current = history[-1]
        reports.append(format_report(symbol, current, history))

    combined_report = "\n\n".join(reports)
    print(combined_report)

    clipboard_payload = CLAUDE_PROMPT + "\n" + combined_report

    if args.out:
        out_path = args.out
    elif len(symbols) == 1:
        out_path = f"output/review_{symbols[0]}_{target_str}.txt"
    elif len(symbols) <= 4:
        out_path = f"output/review_{'_'.join(symbols)}_{target_str}.txt"
    else:
        out_path = f"output/review_MULTI_{len(symbols)}_{target_str}.txt"

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(clipboard_payload + "\n")
    print(f"\n[*] Saved prompt + report ({len(symbols)} stock(s)) to: {out_path}")

    # Copy Claude prompt + report directly to Windows clipboard
    try:
        subprocess.run(["clip"], input=clipboard_payload.encode("utf-8"), check=True)
        print("[*] Copied Claude prompt + report to clipboard! Just press Ctrl+V in Claude.")
    except Exception as e:
        print(f"[!] Could not copy to clipboard: {e}")


if __name__ == "__main__":
    main()
