import argparse
import glob
import os
import re
import subprocess
from datetime import datetime
import data_loader

HEAVY_NOTIONAL = 500_000
HEAVY_OI_CHG = 2_000

CLAUDE_PROMPT = """Act as an institutional options flow analyst. Analyze the options flow report(s) below using my exact signal definitions (do not reinterpret them):
- TMG = Short Covering (STRONG signal): OI down + Price up -> Call = Bullish, Put = Bearish
- LOB = Long Build-Up (STRONG signal): OI up + Price up -> Call = Bullish, Put = Bearish
- TMJ = Short Build-Up (MILD signal / resistance or support wall): OI up + Price down -> Put = Bullish support, Call = Bearish resistance
- LOC = Long Covering / Unwinding: OI down + Price down -> Put = Bullish, Call = Bearish
- Ignore UNCONF rows unless their OI/notional is huge. Focus mainly on near-term expiries (< 60 DTE) and HEAVY flows.

For each stock, give me a concise, bulleted trading brief:
1. Overall Bias (Bullish / Bearish / Neutral) & Confidence (High / Medium / Low)
2. Key Support & Resistance levels (strikes where institutions are building walls or covering)
3. Multi-Day Trend Shift (is smart money accelerating, reversing, or hedging vs prior days?)
4. Actionable Takeaway (1-2 sentences on how to trade or avoid this stock)
If multiple stocks are included, end with a quick ranking of the best setups.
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
            opt_type = r.get("Type", "").strip()
            strike = r.get("Strike", "").strip()
            exp = r.get("Exp Date", "").strip()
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

    # Weighted score: TMG (strong=3), LOB (strong=2.5), TMJ (mild=1.5), LOC (mild=1.0)
    weights = {"TMG": 3.0, "LOB": 2.5, "TMJ": 1.5, "LOC": 1.0}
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


def format_report(symbol, current, history):
    lines = []
    date_str = current["date_str"]
    active = current["active"]
    entries = current["entries"]
    unusual = current["unusual"]

    lines.append("=" * 108)
    lines.append(f"  OPTIONS FLOW DEEP REVIEW: {symbol}  |  SESSION: {date_str}")
    lines.append("=" * 108)

    if active:
        name = active.get("Name", "")
        latest = active.get("Latest", "")
        chg = active.get("Change", "")
        pct = active.get("%Change", "")
        opt_vol = active.get("Options Vol", "")
        pct_call = active.get("% Call", "")
        pct_put = active.get("% Put", "")
        pc_vol = active.get("P/C Vol", "")
        ivr = active.get("IV Rank", "")
        iv_pctl = active.get("IV Pctl", "")
        iv_hv = active.get("IV/HV", "")
        try:
            pc_vol_f = f"{float(pc_vol):.2f}"
        except Exception:
            pc_vol_f = pc_vol
        try:
            iv_hv_f = f"{float(iv_hv):.2f}"
        except Exception:
            iv_hv_f = iv_hv
        try:
            opt_vol_f = f"{int(float(opt_vol)):,}"
        except Exception:
            opt_vol_f = opt_vol

        lines.append(
            f"  {name} ({symbol})  |  Price: ${latest} ({chg}, {pct})"
        )
        lines.append(
            f"  Options Vol: {opt_vol_f}  |  Call/Put: {pct_call} / {pct_put} (P/C: {pc_vol_f})  |  IV Rank: {ivr} (Pctl {iv_pctl}, IV/HV {iv_hv_f})"
        )
    elif current["underlying"] == current["underlying"]:
        lines.append(f"  {symbol}  |  Underlying Price~: ${current['underlying']:.2f}  (Not in Most Active top list)")
    else:
        lines.append(f"  {symbol}  |  No underlying quote found in {date_str} files.")

    lines.append("-" * 108)
    lines.append("  LEGEND: TMG = Short Covering (Strong) | LOB = Long Build-Up | TMJ = Short Build-Up (Mild) | LOC = Long Covering")
    lines.append("          [HEAVY] = Notional >= $500k OR |OI Chg| >= 2,000 contracts")
    lines.append("-" * 108)

    # 1. VERDICT & QUADRANT SUMMARY
    v = compute_verdict(entries)
    lines.append(f"\n[1] SIGNAL VERDICT: {v['verdict']}")
    lines.append(
        f"    Bullish Flow: ${int(v['bull_notional']):>12,} ({int(v['bull_oi']):,} OI)   |   "
        f"Bearish Flow: ${int(v['bear_notional']):>12,} ({int(v['bear_oi']):,} OI)"
    )

    quads = [
        ("TMG", "Short Covering (Strong)"),
        ("LOB", "Long Build-Up          "),
        ("TMJ", "Short Build-Up (Mild)  "),
        ("LOC", "Long Covering / Unwind "),
    ]
    for code, desc in quads:
        bull_q = [e for e in entries if e["sig"] == code and e["bias"] == "BULLISH"]
        bear_q = [e for e in entries if e["sig"] == code and e["bias"] == "BEARISH"]
        if not bull_q and not bear_q:
            continue
        b_not = sum(e["notional"] for e in bull_q)
        s_not = sum(e["notional"] for e in bear_q)
        b_oi = sum(e["oi_chg"] for e in bull_q)
        s_oi = sum(e["oi_chg"] for e in bear_q)
        lines.append(
            f"    {code} ({desc}):  "
            f"BULL {len(bull_q):>2}x (${int(b_not):>10,}, OI {int(b_oi):>+8,})  |  "
            f"BEAR {len(bear_q):>2}x (${int(s_not):>10,}, OI {int(s_oi):>+8,})"
        )

    unconf = [e for e in entries if e["bias"] == "UNCONF"]
    if unconf:
        u_not = sum(e["notional"] for e in unconf)
        lines.append(
            f"    UNCONF (No prior price)       :  {len(unconf):>2}x (${int(u_not):>10,}) -- see table below"
        )

    # 2. DETAILED CONTRACTS BY SIGNAL & NOTIONAL
    lines.append(f"\n[2] OI FLOW BY STRIKE & EXPIRY ({len(entries)} contracts)")
    if not entries:
        lines.append("    No OI Increase or OI Decrease records found for this ticker on this date.")
    else:
        hdr = (
            f"  {'SIG':<5} | {'BIAS':<7} | {'EXP':<10} | {'DTE':>3} | {'TYPE':<4} | {'STRIKE':>8} | "
            f"{'MONEY':>10} | {'OI CHG':>9} | {'OPEN INT':>9} | {'MID':>6} | {'CHG':>7} | {'NOTIONAL':>11} | {'NOTE'}"
        )
        lines.append(hdr)
        lines.append("  " + "-" * (len(hdr) - 2))

        sorted_entries = sorted(
            entries, key=lambda e: (e["rank"], -e["notional"], e["exp"])
        )
        for e in sorted_entries:
            p_str = f"{e['price']:.2f}" if e["price"] == e["price"] else "N/A"
            pd_str = f"{e['price_diff']:+.2f}" if e["price_diff"] == e["price_diff"] else "N/A"
            oi_str = f"{int(e['open_int']):,}" if e["open_int"] == e["open_int"] else ""
            not_str = f"${int(e['notional']):,}"
            notes = []
            if e["is_heavy"]:
                notes.append("HEAVY")
            if e["vol_oi"]:
                v_num = data_loader.to_num(e["vol_oi"])
                v_str = f"{v_num:.2f}" if v_num == v_num else str(e["vol_oi"])
                notes.append(f"V/OI {v_str}")
            note_str = ", ".join(notes)

            lines.append(
                f"  {e['sig']:<5} | {e['bias']:<7} | {e['exp']:<10} | {e['dte']:>3} | {e['type']:<4} | {e['strike']:>8} | "
                f"{e['moneyness']:>10} | {int(e['oi_chg']):>+9,} | {oi_str:>9} | {p_str:>6} | {pd_str:>7} | {not_str:>11} | {note_str}"
            )

    # 3. EXPIRY CONCENTRATION (Key Levels / Walls)
    if entries:
        lines.append("\n[3] EXPIRY & STRIKE CONCENTRATION (Top Expiries by Notional)")
        by_exp = {}
        for e in entries:
            by_exp.setdefault(e["exp"], []).append(e)
        exp_summary = []
        for exp, ex_list in by_exp.items():
            tot_not = sum(x["notional"] for x in ex_list)
            b_not = sum(x["notional"] for x in ex_list if x["bias"] == "BULLISH")
            s_not = sum(x["notional"] for x in ex_list if x["bias"] == "BEARISH")
            top_strike = max(ex_list, key=lambda x: x["notional"])
            exp_summary.append((tot_not, exp, ex_list[0]["dte"], len(ex_list), b_not, s_not, top_strike))
        exp_summary.sort(key=lambda x: x[0], reverse=True)
        for tot_not, exp, dte, cnt, b_not, s_not, top_s in exp_summary[:6]:
            lines.append(
                f"    {exp} ({dte:>3} DTE) | {cnt:>2} strikes | Bull ${int(b_not):>10,} vs Bear ${int(s_not):>10,} | "
                f"Lead: {top_s['type']} {top_s['strike']} ({top_s['sig']} {top_s['bias']}, OI {int(top_s['oi_chg']):+,})"
            )

    # 4. TOP UNUSUAL OPTIONS ACTIVITY (Fresh Intraday Volume)
    lines.append(f"\n[4] TOP UNUSUAL OPTIONS ACTIVITY ({len(unusual)} total rows; showing top 10 by Volume)")
    if not unusual:
        lines.append("    No unusual options activity rows found for this ticker on this date.")
    else:
        u_sorted = sorted(
            unusual,
            key=lambda r: data_loader.to_num(r.get("Volume")) if data_loader.to_num(r.get("Volume")) == data_loader.to_num(r.get("Volume")) else 0,
            reverse=True,
        )[:10]
        uhdr = (
            f"  {'EXP':<10} | {'DTE':>3} | {'TYPE':<4} | {'STRIKE':>8} | {'MONEY':>10} | "
            f"{'VOLUME':>8} | {'OPEN INT':>8} | {'VOL/OI':>6} | {'MID':>6} | {'DELTA':>7} | {'IV':>7}"
        )
        lines.append(uhdr)
        lines.append("  " + "-" * (len(uhdr) - 2))
        for r in u_sorted:
            opt_type = r.get("Type", "")
            strike = r.get("Strike", "")
            exp = r.get("Exp Date", "")
            dte = r.get("DTE", "")
            vol = data_loader.to_num(r.get("Volume"))
            oi = data_loader.to_num(r.get("Open Int"))
            voi_num = data_loader.to_num(r.get("Vol/OI"))
            voi = f"{voi_num:.2f}" if voi_num == voi_num else r.get("Vol/OI", "")
            mid = get_contract_price(r)
            delta = data_loader.to_num(r.get("Delta"))
            iv = r.get("IV", "")
            mon = format_moneyness(opt_type, strike, current["underlying"], r.get("Moneyness", ""))
            lines.append(
                f"  {exp:<10} | {dte:>3} | {opt_type:<4} | {strike:>8} | {mon:>10} | "
                f"{int(vol) if vol==vol else 0:>8,} | {int(oi) if oi==oi else 0:>8,} | {voi:>6} | "
                f"{mid if mid==mid else 0:>6.2f} | {delta if delta==delta else 0:>+7.2f} | {iv:>7}"
            )

    # 5. MULTI-DAY TREND
    if len(history) > 1:
        lines.append(f"\n[5] MULTI-DAY FLOW TREND (Last {len(history)} available sessions)")
        hhdr = (
            f"  {'DATE':<10} | {'PRICE':>8} | {'%CHG':>7} | {'P/C':>5} | "
            f"{'BULL NOTIONAL':>13} | {'BEAR NOTIONAL':>13} | {'VERDICT':<16} | {'SIGNALS'}"
        )
        lines.append(hhdr)
        lines.append("  " + "-" * (len(hhdr) - 2))
        for h in history:
            hv = compute_verdict(h["entries"])
            px = h["active"].get("Latest", "") if h["active"] else (f"{h['underlying']:.2f}" if h["underlying"] == h["underlying"] else "N/A")
            pct = h["active"].get("%Change", "") if h["active"] else ""
            pc = ""
            if h["active"] and h["active"].get("P/C Vol"):
                try:
                    pc = f"{float(h['active']['P/C Vol']):.2f}"
                except Exception:
                    pc = h["active"]["P/C Vol"]
            sig_counts = {}
            for e in h["entries"]:
                if e["sig"] in ("TMG", "LOB", "TMJ", "LOC"):
                    tag = "BU" if e["bias"] == "BULLISH" else "BE"
                    k = f"{e['sig']}({tag})"
                    sig_counts[k] = sig_counts.get(k, 0) + 1
            sig_str = " ".join(f"{k}:{c}" for k, c in sorted(sig_counts.items()))
            lines.append(
                f"  {h['date_str']:<10} | {px:>8} | {pct:>7} | {pc:>5} | "
                f"${int(hv['bull_notional']):>12,} | ${int(hv['bear_notional']):>12,} | {hv['verdict']:<16} | {sig_str}"
            )

    lines.append("=" * 108)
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
        print("[ERROR] No stock tickers provided. Example: review.bat ANT,AMZN,NVDA")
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
