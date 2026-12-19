#!/usr/bin/env python3
"""Daily re-price for the podcast stock tracker.

Reads index.html (the live site file), re-prices every priced record to the
latest completed trading day, recomputes ret / spy / excess vs SPY, refreshes
each record's 52-week high and low to the same date, maintains each
Long's return strip (1W/1M/3M/6M/1Y excess vs SPY forward from the
entry date), updates the date strings, and writes index.html back.

Method (matches the manual re-prices to date):
  * Prices come from the StockAnalysis API (daily closes, unadjusted) for
    SPY and every US-listed ticker. The Yahoo Finance chart API is used
    only for the tickers StockAnalysis does not cover (foreign listings,
    plus the US-listed NTDOY and OTCM) — Yahoo rate-limits GitHub's
    shared runner IPs, so it must never be the primary source.
  * Total-return rows (records carrying `"totalReturn": true`, currently
    the Melvin preferreds): their return is computed from ADJUSTED
    closes (StockAnalysis "a" / Yahoo adjclose), which fold in
    distributions, so a dividend does not read as a price drop. SPY
    stays price-based for every row, and the 52-week high/low stays
    price-based (unadjusted closes). If adjusted closes are unavailable
    for a total-return row, that row is left completely unchanged and a
    warning is logged — it is never repriced on price alone.
  * History is fetched with range=1y (not 3mo) so the 52-week high/low
    can be recomputed from the same series: the high/low is the max/min
    close over the 365 calendar days ending on the record's latest close.
    The 52-week values are refreshed on every run, so a price can never
    sit below a stale recorded low again (the 20 Nov 2026 selloff exposed
    this: the lows were frozen at 19 Nov while prices had moved to 20 Nov).
  * Entry prices, classifications and entry dates NEVER change.
  * ret  = (last / entry - 1) * 100, except total-return rows, where
    ret = (adjusted last / adjusted entry - 1) * 100.
  * The SPY entry close is taken from SPY history at the record's entry
    date (first SPY close on/after it — a foreign entry can fall on a US
    holiday, e.g. EQT entry 19 Jun 2025 Juneteenth -> 20 Jun close), so
    spy is always the true entry-to-target return. (Until 17 Dec 2026 it
    was recovered from the stored spy return; that preserved any basis
    error in the stored value forever and 139 rows had drifted.) Recovery
    remains only as a fallback when SPY history cannot reach the entry
    date. New spy return is (new_spy_close / spy_entry - 1) * 100.
  * excess = unrounded ret minus unrounded spy; all values rounded to 2dp
    (Decimal, round-half-up). Foreign rows are priced in their listing
    currency, FX-unadjusted vs USD SPY.
  * Return strip: each Long carries strip:{w1,m1,m3,m6,y1} = excess vs SPY
    for the 1-week, 1-month, 3-month, 6-month and 1-year windows FORWARD
    from the entry date. The exit for a window is the entry date plus the
    calendar offset (7 days, 1, 3, 6, 12 months); the ticker and SPY
    closes are the most recent on or before that exit date (so a US
    holiday exit uses the prior close for SPY). A window is null until
    its exit date is on or before the run's target date. Elapsed windows
    are recomputed from history on every run and the recomputed value is
    written (since 17 Dec 2026, when the SPY entry close began coming
    from SPY history; before that, stored windows were preserved and
    had drifted with the old recovered-SPY-entry method). A stored
    value is kept only when the history needed to recompute it is
    unavailable. Strip history comes from Yahoo chart data (range=5y),
    because StockAnalysis caps at 1y and cannot reach Nov 2024 entries;
    the 1y series already fetched for the re-price is reused when it
    covers the entry date. SPY history for the strip is StockAnalysis
    1y merged with Yahoo 5y (StockAnalysis wins where both exist).
    A Yahoo failure for a ticker's strip history never fails the run:
    that record's strip is left unchanged and a warning is logged.
  * Blank-strip check (8 Dec 2026): after the loop, every priced Long
    is scanned for a strip window whose exit has elapsed but is still
    null. Held/takeover rows are excluded (null by design) and new
    Longs with no elapsed window never flag, so a flag always means an
    elapsed window was not filled — the MSGS TIP599 strip was all-null
    from the 20 Nov 2026 strip launch until this check was added,
    hidden by the aggregate filled-strip count.
  * Close guard: the target date is capped at the latest fully-closed
    trading day. Before 16:00 ET on a weekday, today's bar — if already
    published — is still intraday (StockAnalysis and Yahoo both publish
    today's row with the live price during market hours), so the target
    is strictly before today; at/after 16:00 ET today is allowed. The
    cap applies to the SPY target and to every per-ticker close lookup
    (they all read through the target), so a run that fires before the
    close prices to the last completed close instead of aborting — it
    never writes live prices as closes. (The Tue 1 Dec 2026 run fired
    ~19h late, at 12:45 EST Wed 2 Dec, and wrote mid-day prices
    labelled "2 Dec 2026": SPY 740.43 vs the 1 Dec close 739.05.)
    If the file's as-of date is ahead of the capped target, a previous
    run wrote intraday prices: the cross-check then also accepts a
    stored `last` that matches the bar on the as-of date itself, so the
    run can re-price the record back to the last completed close; and a
    strip window whose exit is after the capped target but already
    holds a value is reset to null, because it could only have been
    filled from intraday prices. --now overrides the clock the guard
    reads (testing only).
  * Cross-check: every ticker's close on the as-of date (or latest close on
    or before it) must match the file's stored `last` value. Any mismatch
    means a wrong symbol or bad data, so the run fails loudly and writes
    nothing.
  * WBD is held at $30.95 (ceased trading after the 5 Oct 2026 close; no
    later close exists) and is never re-priced.
  * MSGS is tracked as a combined holding: 1 MSGK + 0.5 x MSGR. FDX
    likewise since the 1 Jun 2026 FedEx Freight spin-off: 1 FDX + 0.5 x
    FDXF, entry at the actual pre-spin close; its strip windows all
    elapsed pre-spin and are kept as stored.
  * Records with no `last` value (no ticker, exits with no prices,
    GMWKF, EVO x2, LMN) are left unchanged.
  * Idempotent: a second run for the same close changes nothing and exits 0
    with "already current". If the latest SPY close is the as-of date (e.g.
    a market holiday, or Yahoo has not published the close yet) nothing is
    written.
  * A StockAnalysis fetch failure (after retries) or a cross-check
    mismatch is a fatal error: the script prints the problem and exits
    non-zero WITHOUT writing the file, so the workflow fails loudly
    instead of writing bad data. A Yahoo fetch failure is NOT fatal:
    the affected record is left unchanged and a warning is logged, so
    Yahoo rate-limiting can never fail the run.

Usage:
  python3 scripts/reprice.py [--file path/to/index.html] [--now ISO-8601]
  (default file is index.html next to the scripts/ directory, i.e. the repo
  root). --now overrides the current time for the close guard (testing
  only; a naive value is read as America/New_York). When GITHUB_OUTPUT
  is set (GitHub Actions), writes
  target_date / spy_close / records_repriced there for the workflow to use
  in its commit message.
"""

import argparse
import calendar
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

# ---------------------------------------------------------------- constants

STOCKANALYSIS_HISTORY = ("https://api.stockanalysis.com/api/symbol/s/{sym}"
                         "/history?range=1y&period=Daily")
YAHOO_CHART = "https://query2.finance.yahoo.com/v8/finance/chart/{sym}?range=1y&interval=1d"
YAHOO_CHART_5Y = "https://query2.finance.yahoo.com/v8/finance/chart/{sym}?range=5y&interval=1d"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
SPY_SYMBOL = "SPY"

# Tickers StockAnalysis does not cover, so they are priced from Yahoo.
# Determined 19 Nov 2026 by testing every priced ticker in index.html
# against the StockAnalysis API: 109 of 128 matched, and these 17 did
# not. 15 are foreign listings; NTDOY (Nintendo ADR) and OTCM (OTC
# Markets Group) are US-listed but StockAnalysis has no data for them.
# FCNCN and MBINL (Melvin preferreds) were added 26 Nov 2026:
# StockAnalysis returns 400 for both, Yahoo covers them.
# Yahoo failures for these tickers are tolerated (see series_for).
YAHOO_TICKERS = {
    "121440.KQ",  # Korea (KOSDAQ)
    "ADYEN",      # Adyen, Amsterdam
    "CPG.L",      # Compass Group, London
    "EQT.ST",     # EQT, Stockholm
    "EXO",        # Exor (TIP836 row); plain "EXO" returns no Yahoo data
    "EXO.AS",     # Exor, Amsterdam
    "FCNCN",      # First Citizens Series E preferred (Melvin)
    "FOUR.L",     # 4imprint, London
    "HWDN",       # Howden Joinery, London
    "INF.L",      # Informa, London
    "ITX.MC",     # Inditex, Madrid
    "KER.PA",     # Kering, Paris
    "MBINL",      # Merchants Bancorp Series E preferred (Melvin)
    "MC.PA",      # LVMH, Paris
    "NTDOY",      # Nintendo ADR (US-listed, no StockAnalysis data)
    "OTCM",       # OTC Markets Group (US-listed, no StockAnalysis data)
    "RMS.PA",     # Hermes, Paris
    "UHR",        # Swatch, Zurich
    "WISE.L",     # Wise, London
    "HMST",       # HomeStreet, merged into MCHB (2023 backfill)
    "MODG",       # Topgolf Callaway, renamed CALY (2023 backfill)
}

# File ticker -> Yahoo symbol, for the bare foreign tickers (the dotted
# ones are already Yahoo symbols and are used as-is). StockAnalysis takes
# the file's own spelling, including the dot in class shares (BRK.B,
# HEI.A), so no mapping is needed for it.
YAHOO_SYMBOL_MAP = {
    "HWDN": "HWDN.L",
    "UHR": "UHR.SW",
    "ADYEN": "ADYEN.AS",
    "EXO": "EXO.AS",
    # Renamed tickers from the Jan-Oct 2024 backfill (added 28 Nov 2026):
    # the rows keep their episode-time ticker, but StockAnalysis returns
    # 400 for the old symbol (verified 29 Nov 2026), so the Yahoo fallback
    # must use the current symbol. GLASF->GLAS on the 30 Jun 2026 NYSE
    # listing; GCI->TDAY on the 18 Nov 2025 USA TODAY Co. rename;
    # PWFL->AIOT on the Aug 2024 Powerfleet rebrand; TLNE->TLN on the
    # 10 Jul 2024 Nasdaq listing. Yahoo covers all four new symbols
    # (used for the backfill entry prices).
    "GLASF": "GLAS",
    "GCI": "TDAY",
    "PWFL": "AIOT",
    "TLNE": "TLN",
    # Renamed tickers from the 2023 backfill (added Dec 2026): HMST
    # (HomeStreet) merged into Mechanics Bank (MCHB); MODG (Topgolf
    # Callaway) renamed CALY. StockAnalysis returns 400 for both old
    # symbols (verified 17 Dec 2026); Yahoo covers the successors.
    "HMST": "MCHB",
    "MODG": "CALY",
    "BRK.B": "BRK-B",  # Yahoo spelling (strip history; SA takes BRK.B)
}

# Never re-price: rows priced to a final value because the stock stopped
# trading (take-private / delisting). Their stored `last` is a deal or
# final-trade price, not a recent market close, so the cross-check fails
# on every run and blocks the whole re-price (Mon 30 Nov 2026 run failed
# this way). WBD ceased trading after the 5 Oct 2026 close; RCM was
# acquired at $14.30/share cash (completed 19 Nov 2024); FFNW paid
# $23.30/share in total liquidating distributions (deal closed 11 Apr
# 2025); WOW was taken private at $5.20 (completed 31 Dec 2025); ESR
# (1821.HK) was privatised at HK$13.00 (delisted 3 Jul 2025); Dowlais
# (DWL.L) was acquired, last close 93.85p on 2 Feb 2026 (delisted 4 Feb
# 2026); Dentalcorp (DNTL.TO) was taken private at C$11.00 (delisted
# Jan 2026); OCI (OCI.AS) was delisted 27 Nov 2026 after the Orascom
# Construction combination (final trading day 26 Nov 2026, last close
# EUR 4.14); EA was taken private 4 Aug 2026 at $210 cash; Roku (ROKU)
# was acquired by Fox, closed 6 Nov 2026 ($95.30 cash + 0.9799 FOXA,
# $160.60 deal value). Held rows keep their stored last/ret/spy/excess
# exactly.
# Per John's ruling 17 Dec 2026, a held row's spy/excess stop at the
# deal/last-trade date (the pick's outcome is settled then), not at the
# file as-of date; the stored values are on that basis and must not be
# "refreshed" to a later SPY close.
HELD_TICKERS = {"WBD", "RCM", "FFNW", "WOW", "1821.HK", "DWL.L", "DNTL.TO",
                "OCI.AS", "EA", "ROKU",
                # 2022 backfill takeovers/delistings (SPY stops at deal date)
                "TWTR", "LFG", "PZN", "X", "PSKY", "DBRG", "QRTEA", "SWMA.ST"}

# A ticker whose latest close is more than this many calendar days before the
# target date is treated as stale data and fails the run.
MAX_STALE_DAYS = 10

# Cross-check window: the stored `last` must match a real close within this
# many days before the as-of date. Wider than MAX_STALE_DAYS because a
# Yahoo ticker can be left behind for weeks while Yahoo rate-limits the
# runner (Dec 2026: frozen at 2 Dec closes while the file reached 16 Dec);
# its stored value is still a genuine close, just an old one. The tight
# tolerance below is what catches a wrong symbol.
CROSS_CHECK_DAYS = 45

# Cross-check tolerance for stored `last` vs the source's as-of close: the
# larger of 2 cents or 0.05% of the price.
TOL_ABS = 0.02
TOL_REL = 0.0005

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def fmt_date(d):
    """'19 Nov 2026' — the format used throughout index.html."""
    return "%d %s %d" % (d.day, MONTHS[d.month - 1], d.year)


def parse_file_date(s):
    return datetime.strptime(s, "%d %b %Y").date()


ET = ZoneInfo("America/New_York")

MARKET_CLOSE_HOUR_ET = 16


def latest_closed_day(now_et):
    """Latest date whose market close is final as of `now_et`
    (America/New_York). Before 16:00 ET on a weekday, today's bar —
    if already published — is still intraday, so the latest closed
    day is strictly before today. At/after 16:00 ET today is a real
    close. Weekends are harmless: today is not a trading day, so the
    series max is Friday in any case."""
    if now_et.weekday() < 5 and now_et.hour < MARKET_CLOSE_HOUR_ET:
        return (now_et - timedelta(days=1)).date()
    return now_et.date()


def parse_now(s):
    """Parse a --now override (ISO 8601). A naive value is read as
    America/New_York; an aware value is converted to it."""
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ET)
    return dt.astimezone(ET)


def r2(x):
    """Round to 2dp, half-up, as a float; -0.00 normalised to 0.00."""
    v = float(Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    return 0.0 if v == 0 else v


# ---------------------------------------------------------------- fetching

class SymbolNotCovered(RuntimeError):
    """StockAnalysis has no data for this symbol (HTTP 400/404)."""


def fetch_stockanalysis(symbol, field="c", attempts=5):
    """Daily closes from the StockAnalysis API -> {date: value}. `field`
    is "c" (unadjusted close, the default) or "a" (adjusted close, which
    folds in distributions — used only for total-return rows). Retries
    with exponential backoff on HTTP 429 / 5xx / network errors. A
    400/404 means the symbol is not covered, so it raises
    SymbolNotCovered (the caller falls back to Yahoo)."""
    url = STOCKANALYSIS_HISTORY.format(sym=symbol)
    last_err = None
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=25) as resp:
                data = json.load(resp)
            if data.get("status") != 200 or not data.get("data"):
                if data.get("status") in (400, 404):
                    raise SymbolNotCovered(
                        "StockAnalysis has no data for %s (status %s)"
                        % (symbol, data.get("status")))
                raise RuntimeError("StockAnalysis error for %s: status %s"
                                   % (symbol, data.get("status")))
            series = {}
            for row in data["data"]:
                if row.get(field) is None or not row.get("t"):
                    continue
                d = datetime.strptime(row["t"], "%Y-%m-%d").date()
                series[d] = float(row[field])
            if not series:
                raise SymbolNotCovered(
                    "StockAnalysis returned no %s values for %s" % (field, symbol))
            return series
        except urllib.error.HTTPError as exc:
            # 400/404 is "not covered", not transient: do not retry.
            if exc.code in (400, 404):
                raise SymbolNotCovered(
                    "StockAnalysis has no data for %s: HTTP %s"
                    % (symbol, exc.code))
            if exc.code in (401, 403):
                raise RuntimeError("StockAnalysis request failed for %s: HTTP %s"
                                   % (symbol, exc.code))
            last_err = exc
        except (urllib.error.URLError, TimeoutError) as exc:
            last_err = exc
        delay = (2 ** attempt) + (0.5 if attempt % 2 else 0.0)
        print("  retry %s in %.1fs (%s)" % (symbol, delay, last_err),
              file=sys.stderr)
        time.sleep(delay)
    raise RuntimeError("StockAnalysis request failed for %s after %d attempts: %s"
                       % (symbol, attempts, last_err))


def fetch_chart(symbol, field="close", attempts=5, rng="1y"):
    """Daily closes from Yahoo chart API -> {date: value}. `field` is
    "close" (unadjusted close, the default) or "adjclose" (adjusted
    close, which folds in distributions — used only for total-return
    rows). Retries with exponential backoff on HTTP 429 / 5xx / network
    errors. `rng` is the Yahoo range ("1y" for the re-price, "5y" for
    strip history)."""
    url = (YAHOO_CHART_5Y if rng == "5y" else YAHOO_CHART).format(sym=symbol)
    last_err = None
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=25) as resp:
                data = json.load(resp)
            result = data.get("chart", {}).get("result")
            if not result:
                err = data.get("chart", {}).get("error") or "no result"
                raise ValueError("Yahoo returned no data for %s: %s" % (symbol, err))
            res = result[0]
            stamps = res.get("timestamp") or []
            if field == "adjclose":
                values = (res.get("indicators", {}).get("adjclose", [{}])[0]
                          .get("adjclose") or [])
            else:
                values = (res.get("indicators", {}).get("quote", [{}])[0]
                          .get("close") or [])
            series = {}
            for ts, value in zip(stamps, values):
                if value is None:
                    continue
                d = datetime.fromtimestamp(ts, timezone.utc).date()
                series[d] = float(value)
            if not series:
                raise ValueError("Yahoo returned no %s values for %s" % (field, symbol))
            return series
        except urllib.error.HTTPError as exc:
            # 4xx is a data error, not transient: fail fast.
            if exc.code in (400, 401, 403, 404):
                raise RuntimeError("Yahoo request failed for %s: HTTP %s"
                                   % (symbol, exc.code))
            last_err = exc
        except (urllib.error.URLError, TimeoutError) as exc:
            last_err = exc
        except ValueError as exc:
            raise RuntimeError(str(exc))
        delay = (2 ** attempt) + (0.5 if attempt % 2 else 0.0)
        print("  retry %s in %.1fs (%s)" % (symbol, delay, last_err),
              file=sys.stderr)
        time.sleep(delay)
    raise RuntimeError("Yahoo request failed for %s after %d attempts: %s"
                       % (symbol, attempts, last_err))


def close_on_or_before(series, target):
    """Latest close on or before `target` -> (date, close) or (None, None)."""
    best = None
    for d in sorted(series):
        if d <= target:
            best = d
        else:
            break
    return (best, series[best]) if best is not None else (None, None)


def close_on_or_after(series, target):
    """First close on or after `target` -> (date, close) or (None, None)."""
    for d in sorted(series):
        if d >= target:
            return (d, series[d])
    return (None, None)


# ---------------------------------------------------------------- parsing

def split_records(picks_text):
    """Split the PICKS array body into top-level {...} objects, respecting
    double-quoted strings and escapes. Returns a list of (start, end, text)
    so the interstitial text (comments, commas, whitespace) is preserved
    when the objects are spliced back in."""
    spans, i, n = [], 0, len(picks_text)
    while i < n:
        if picks_text[i] == "{":
            depth, j, in_str, esc = 1, i + 1, False, False
            while j < n and depth:
                c = picks_text[j]
                if in_str:
                    if esc:
                        esc = False
                    elif c == "\\":
                        esc = True
                    elif c == '"':
                        in_str = False
                else:
                    if c == '"':
                        in_str = True
                    elif c == "{":
                        depth += 1
                    elif c == "}":
                        depth -= 1
                j += 1
            spans.append((i, j, picks_text[i:j]))
            i = j
        else:
            i += 1
    return spans


NUM_FIELD = r",%s:(-?[\d.]+)"


def split_head(obj):
    """Split a record object into (head, tail) at the `,quote:` field, so
    field edits never touch a quote or note string."""
    parts = obj.split(",quote:", 1)
    if len(parts) == 2:
        return parts[0], ",quote:" + parts[1]
    return obj, ""


def record_fields(obj):
    """Extract the pricing fields from one record object (head only)."""
    head, _ = split_head(obj)
    tick_m = re.search(r'ticker:"((?:[^"\\]|\\.)*)"', head)
    out = {"ticker": tick_m.group(1) if tick_m else None}
    for name in ("entry", "last", "ret", "spy", "excess", "h52", "l52"):
        m = re.search(NUM_FIELD % name, head)
        out[name] = float(m.group(1)) if m else None
    # Whether the h52/l52 fields exist at all (a record added without
    # them, e.g. the Value Options Adobe row, has neither field).
    out["has_52w"] = (",h52:" in head and ",l52:" in head)
    # Total-return rows (Melvin preferreds) carry totalReturn:true and
    # are repriced from adjusted closes, not unadjusted closes. The
    # field sits AFTER ,quote: (at the end of the record), so it must
    # be searched in the whole object, not just the head — the
    # ",totalReturn:true" token cannot occur inside a quote or note.
    out["totalReturn"] = (",totalReturn:true" in obj)
    return out


def window_high_low(series, end_date):
    """52-week high/low from a {date: close} series: the max/min close
    over the 365 calendar days ending on `end_date`. Returns
    (high, low) rounded to 2dp, or (None, None) if the series has no
    close in the window."""
    closes = [c for d, c in series.items()
              if d <= end_date and (end_date - d).days <= 365]
    if not closes:
        return None, None
    return r2(max(closes)), r2(min(closes))


def set_52w(obj, h52, l52):
    """Set a record's h52/l52. Replaces the numeric fields when they
    exist (or a null placeholder), and when the record has no h52/l52
    fields at all inserts them just before `,list:` (which keeps the
    field order ..., strip?, h52, l52, list, ...)."""
    head, tail = split_head(obj)
    new_head = head
    for name, value in (("h52", h52), ("l52", l52)):
        new_head, n = re.subn(NUM_FIELD % name, ",%s:%.2f" % (name, value),
                              new_head, count=1)
        if n != 1:
            # Field exists but is null (",h52:null").
            new_head, n = re.subn(r",%s:null" % name,
                                  ",%s:%.2f" % (name, value),
                                  new_head, count=1)
        if n != 1:
            # Field absent entirely: insert before ,list:. Inserting h52
            # first and l52 second lands them in order (h52, l52, list).
            m = re.search(r",list:", new_head)
            if not m:
                raise RuntimeError("could not find ,list: to insert %s in %s"
                                   % (name, obj[:120]))
            new_head = (new_head[:m.start()] + ",%s:%.2f" % (name, value)
                        + new_head[m.start():])
    new_obj = new_head + tail
    check = record_fields(new_obj)
    if check["h52"] != h52 or check["l52"] != l52:
        raise RuntimeError("h52/l52 did not update as expected in %s"
                           % obj[:80])
    return new_obj


STRIP_WINDOWS = (("w1", 7, 0), ("m1", 0, 1), ("m3", 0, 3),
                 ("m6", 0, 6), ("y1", 0, 12))


def add_months(d, months):
    """Calendar-month addition with end-of-month clamping."""
    m = d.month - 1 + months
    y = d.year + m // 12
    m = m % 12 + 1
    return d.replace(year=y, month=m,
                     day=min(d.day, calendar.monthrange(y, m)[1]))


def strip_exit_date(entry_date, window):
    """Calendar exit date for a strip window: entry + 7 days (w1) or
    +1/+3/+6/+12 calendar months (m1/m3/m6/y1)."""
    _name, days, months = window
    d = entry_date + __import__("datetime").timedelta(days=days) if days else entry_date
    return add_months(d, months) if months else d


def parse_strip(obj):
    """Current strip dict for a record, or None when the record has no
    strip field. Values are floats or None."""
    m = re.search(
        r"strip:\{w1:(-?[\d.]+|null),m1:(-?[\d.]+|null),"
        r"m3:(-?[\d.]+|null),m6:(-?[\d.]+|null),y1:(-?[\d.]+|null)\}",
        obj)
    if not m:
        return None
    out = {}
    for name, val in zip(("w1", "m1", "m3", "m6", "y1"), m.groups()):
        out[name] = None if val == "null" else float(val)
    return out


def _fmt_strip(strip):
    parts = []
    for name, _d, _m in STRIP_WINDOWS:
        v = strip.get(name)
        parts.append("%s:%s" % (name, "null" if v is None else "%.2f" % v))
    return "strip:{" + ",".join(parts) + "}"


def set_strip(obj, strip):
    """Set a record's strip field. Replaces the existing strip:{...}
    when present; when the record has no strip field, inserts it just
    after the excess field (field order: ..., excess, strip, h52, ...)."""
    head, tail = split_head(obj)
    new_strip = _fmt_strip(strip)
    new_head, n = re.subn(r"strip:\{[^}]*\}", new_strip, head, count=1)
    if n != 1:
        m = re.search(NUM_FIELD % "excess", head)
        if not m:
            raise RuntimeError("could not find excess to insert strip in %s"
                               % obj[:120])
        new_head = head[:m.end()] + "," + new_strip + head[m.end():]
    new_obj = new_head + tail
    check = parse_strip(new_obj)
    if check != strip:
        raise RuntimeError("strip did not update as expected in %s"
                           % obj[:80])
    return new_obj


def blank_strip_flags(objects, target):
    """Longs whose strip still has a null window whose exit has elapsed.

    Returns a list of (ticker, entry_date_str, null_elapsed_windows) for
    each priced Long whose strip field exists and has at least one window
    with exit <= target still null. A window whose exit has not elapsed
    yet is legitimately null, so new Longs never flag; held/takeover rows
    (HELD_TICKERS) are skipped by design and their strips are null
    forever; Longs with no strip field (no-price holdings) are skipped.

    Added 8 Dec 2026: the MSGS TIP599 strip was all-null since the strip
    launched 20 Nov 2026 and hid in the aggregate "185 of 195 strips
    filled" count, because the other blanks were new picks whose windows
    had not run yet. A per-row check like this one is the only thing
    that catches a silent series gap (MSGS: the MSGR leg only exists
    from the Oct 2026 spin-off, so pre-spin-off dates were dropped).
    A flag here is not necessarily a code bug — a Yahoo fetch failure
    on that run leaves the same nulls, and the run already logs a
    "strip history unavailable" warning for that ticker — but an
    elapsed window still null always deserves a line in the log.
    """
    flags = []
    for obj in objects:
        head, _ = split_head(obj)
        _lm = re.search(r'list:"([^"]+)"', head)
        if not _lm or _lm.group(1) != "Long":
            continue
        strip = parse_strip(obj)
        if strip is None:
            continue
        f = record_fields(obj)
        if f["ticker"] in HELD_TICKERS:
            continue
        _em = re.search(r'entryDate:"([^"]+)"', head)
        if not _em:
            continue
        entry_date = parse_file_date(_em.group(1))
        null_elapsed = [
            name for name, _days, _months in STRIP_WINDOWS
            if strip_exit_date(entry_date, (name, _days, _months)) <= target
            and strip.get(name) is None
        ]
        if null_elapsed:
            flags.append((f["ticker"], _em.group(1), null_elapsed))
    return flags


def replace_fields(obj, values):
    """Replace numeric fields in a record object (head only), formatting to
    2dp, then verify by re-parsing. `values` maps field name -> new value."""
    head, tail = split_head(obj)
    for name, value in values.items():
        new_head, n = re.subn(NUM_FIELD % name, ",%s:%.2f" % (name, value),
                              head, count=1)
        if n != 1:
            raise RuntimeError("could not replace field %s in record: %s"
                               % (name, obj[:120]))
        head = new_head
    new_obj = head + tail
    check = record_fields(new_obj)
    for name, value in values.items():
        if check[name] != value:
            raise RuntimeError("field %s did not update as expected in %s"
                               % (name, obj[:80]))
    return new_obj


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="Daily re-price for the podcast stock tracker.")
    ap.add_argument("--file", default=None,
                    help="path to index.html (default: index.html next to scripts/)")
    ap.add_argument("--now", default=None,
                    help="override the current time (ISO 8601, read as "
                         "America/New_York when naive) for the close guard "
                         "— testing only; default is the real current time")
    args = ap.parse_args()

    if args.file:
        index_path = args.file
    else:
        here = os.path.dirname(os.path.abspath(__file__))
        index_path = os.path.join(os.path.dirname(here), "index.html")

    with open(index_path, encoding="utf-8") as fh:
        html = fh.read()

    # --- current as-of date, from the KPI box ---------------------------
    kpi = re.search(
        r'<div class="kpi"><div class="n">(\d{1,2} [A-Z][a-z]{2} \d{4})</div>'
        r'<div class="l">prices current to the last completed trading day</div>',
        html)
    if not kpi:
        sys.exit("ERROR: could not find the as-of date KPI in index.html")
    as_of_str = kpi.group(1)
    as_of = parse_file_date(as_of_str)
    print("file as-of date: %s" % as_of_str)

    # --- SPY: as-of close and latest close -------------------------------
    print("fetching SPY ...")
    spy_series = fetch_stockanalysis(SPY_SYMBOL)
    as_of_spy_date, as_of_spy = close_on_or_before(spy_series, as_of)
    if as_of_spy_date != as_of:
        sys.exit("ERROR: no SPY close on the as-of date %s (latest on/before: %s)"
                 % (as_of_str, as_of_spy_date))
    # --- close guard: never treat an intraday day as the target close ---
    # A run that fires before the market close must not take max(series)
    # as its target: StockAnalysis (and Yahoo) already publish today's
    # row with the live price during market hours. Cap the target at the
    # latest fully-closed trading day; every per-ticker lookup reads
    # through the target, so the whole run prices to the last completed
    # close instead of writing live prices. If the series max is already
    # on or before the guard date (data not yet published, or a weekend
    # run), the cap changes nothing.
    now_et = parse_now(args.now) if args.now else datetime.now(ET)
    guard_date = latest_closed_day(now_et)
    series_max = max(spy_series)
    target = min(series_max, guard_date)
    if target < series_max:
        print("guard: run fired %s ET (before the 16:00 close) — capping "
              "target at the last completed close %s, ignoring the "
              "intraday %s bar"
              % (now_et.strftime("%a %d %b %Y %H:%M"), fmt_date(target),
                 fmt_date(series_max)))
    target_spy = r2(spy_series[target])
    # Round the SPY closes to 2dp first: the API can return extra
    # precision (e.g. 24.703), and the 2dp values are the true closes.
    as_of_spy = r2(as_of_spy)
    target_str = fmt_date(target)
    print("SPY as-of close %s: %.2f ; latest close %s: %.2f"
          % (as_of_str, as_of_spy, target_str, target_spy))
    # --- SPY history for the strip: StockAnalysis 1y (source of record)
    # merged with Yahoo 5y so exits before the 1y window are covered.
    # StockAnalysis wins where both have a close (they matched exactly
    # on every spot-check). If Yahoo fails, fall back to the 1y series
    # alone; old-exit windows then stay null instead of failing the run.
    try:
        _spy5 = fetch_chart(SPY_SYMBOL, rng="5y")
        spy_strip_series = dict(_spy5)
        spy_strip_series.update(spy_series)
    except RuntimeError as exc:
        warnings_spy = ("SPY Yahoo 5y fetch failed (%s) — strip exits "
                        "before the 1y window will stay null" % exc)
        print("  warning: " + warnings_spy)
        spy_strip_series = dict(spy_series)
    # No early exit when target == as_of: the prices may already be
    # current, but the 52-week high/low can still be stale (they were
    # frozen at 19 Nov 2026 while prices moved to 20 Nov), so the loop
    # always runs to refresh them. The loop is idempotent — when nothing
    # changed, new_html == html and nothing is written.

    # --- parse the PICKS array -------------------------------------------
    m = re.search(r"var PICKS = \[(.*?)\n\];", html, re.S)
    if not m:
        sys.exit("ERROR: could not find the PICKS array in index.html")
    picks_text = m.group(1)
    spans = split_records(picks_text)
    print("records: %d" % len(spans))

    errors = []
    warnings = []
    repriced = 0
    refreshed_52w = 0
    strip_filled = 0
    strip_corrected = 0
    skipped_no_price = 0
    skipped_held = 0
    skipped_foreign = 0
    new_texts = []

    sa_cache = {}
    yh_cache = {}
    yh5_cache = {}

    def get_yahoo_5y(symbol):
        """Yahoo 5y closes for strip history (cached)."""
        if symbol not in yh5_cache:
            yh5_cache[symbol] = fetch_chart(symbol, rng="5y")
            time.sleep(0.15)  # be polite to Yahoo between symbols
        return yh5_cache[symbol]

    def get_sa_series(symbol):
        if symbol not in sa_cache:
            sa_cache[symbol] = fetch_stockanalysis(symbol)
            time.sleep(0.15)  # be polite between requests
        return sa_cache[symbol]

    def get_yahoo_series(symbol):
        if symbol not in yh_cache:
            yh_cache[symbol] = fetch_chart(symbol)
            time.sleep(0.15)  # be polite to Yahoo between symbols
        return yh_cache[symbol]

    def series_for(ticker):
        """Closes for one file ticker -> {date: close}, or None to leave
        the record unchanged. StockAnalysis is primary; Yahoo is used
        only for the tickers it does not cover (YAHOO_TICKERS) or when
        StockAnalysis says a symbol is not covered. A Yahoo failure only
        skips the record (with a warning) — it never fails the run.
        Raises RuntimeError only when StockAnalysis fails for a ticker
        it is supposed to cover."""
        if ticker in YAHOO_TICKERS:
            sym = YAHOO_SYMBOL_MAP.get(ticker, ticker)
            try:
                return get_yahoo_series(sym)
            except RuntimeError as exc:
                warnings.append("%s: Yahoo fetch failed (%s) — leaving unchanged"
                                % (ticker, exc))
                return None
        try:
            return get_sa_series(ticker)
        except SymbolNotCovered:
            sym = YAHOO_SYMBOL_MAP.get(ticker, ticker)
            try:
                return get_yahoo_series(sym)
            except RuntimeError as exc:
                warnings.append("%s: not covered by StockAnalysis and Yahoo fetch "
                                "failed (%s) — leaving unchanged" % (ticker, exc))
                return None

    sa_adj_cache = {}
    yh_adj_cache = {}
    yh5_adj_cache = {}

    def get_sa_adj_series(symbol):
        if symbol not in sa_adj_cache:
            sa_adj_cache[symbol] = fetch_stockanalysis(symbol, field="a")
            time.sleep(0.15)  # be polite between requests
        return sa_adj_cache[symbol]

    def get_yahoo_adj_series(symbol):
        if symbol not in yh_adj_cache:
            yh_adj_cache[symbol] = fetch_chart(symbol, field="adjclose")
            time.sleep(0.15)  # be polite to Yahoo between symbols
        return yh_adj_cache[symbol]

    def get_yahoo_5y_adj(symbol):
        """Yahoo 5y adjusted closes for strip history (cached)."""
        if symbol not in yh5_adj_cache:
            yh5_adj_cache[symbol] = fetch_chart(symbol, field="adjclose", rng="5y")
            time.sleep(0.15)  # be polite to Yahoo between symbols
        return yh5_adj_cache[symbol]

    def series_for_adj(ticker):
        """Adjusted closes for one file ticker -> {date: adj close}, or
        None. Same source routing as series_for (StockAnalysis primary,
        Yahoo for YAHOO_TICKERS or when StockAnalysis says not covered).
        A failure only skips the record (with a warning) — it never
        fails the run, and a total-return row is never repriced on
        price alone."""
        if ticker in YAHOO_TICKERS:
            sym = YAHOO_SYMBOL_MAP.get(ticker, ticker)
            try:
                return get_yahoo_adj_series(sym)
            except RuntimeError as exc:
                warnings.append("%s: Yahoo adjusted-close fetch failed (%s) — "
                                "leaving unchanged" % (ticker, exc))
                return None
        try:
            return get_sa_adj_series(ticker)
        except SymbolNotCovered:
            sym = YAHOO_SYMBOL_MAP.get(ticker, ticker)
            try:
                return get_yahoo_adj_series(sym)
            except RuntimeError as exc:
                warnings.append("%s: not covered by StockAnalysis and Yahoo "
                                "adjusted-close fetch failed (%s) — leaving "
                                "unchanged" % (ticker, exc))
                return None

    for (_s, _e, obj) in spans:
        f = record_fields(obj)
        ticker = f["ticker"]
        # No-price rows: no ticker, an em-dash ticker, or no `last` value.
        if (not ticker or ticker in ("\\u2014", "—") or f["last"] is None):
            skipped_no_price += 1
            new_texts.append(obj)
            continue
        if ticker in HELD_TICKERS:
            skipped_held += 1
            new_texts.append(obj)
            continue
        if f["entry"] is None or f["spy"] is None:
            errors.append("%s: priced record is missing entry/spy" % ticker)
            new_texts.append(obj)
            continue

        # --- fetch the ticker's closes -----------------------------------
        # Combined holdings: MSGS = MSGK + 0.5 MSGR (Oct 2026 spin-off);
        # FDX = FDX + 0.5 FDXF (1 Jun 2026 FedEx Freight spin-off).
        if ticker in ("MSGS", "FDX"):
            _leg1, _leg2 = (("MSGK", "MSGR") if ticker == "MSGS"
                            else ("FDX", "FDXF"))
            try:
                msgk = series_for(_leg1)
                msgr = series_for(_leg2)
            except RuntimeError as exc:
                errors.append("%s: %s" % (ticker, exc))
                new_texts.append(obj)
                continue
            if msgk is None or msgr is None:
                # series_for already logged the warning.
                skipped_foreign += 1
                new_texts.append(obj)
                continue

            def combined(series_date):
                d1, c1 = close_on_or_before(msgk, series_date)
                d2, c2 = close_on_or_before(msgr, series_date)
                if d1 is None or d2 is None:
                    return None, None
                return min(d1, d2), r2(c1 + 0.5 * c2)

            as_of_d, as_of_last = combined(as_of)
            tgt_d, new_last = combined(target)
            stale = (target - tgt_d).days if tgt_d else None
        else:
            try:
                series = series_for(ticker)
            except RuntimeError as exc:
                errors.append("%s: %s" % (ticker, exc))
                new_texts.append(obj)
                continue
            if series is None:
                # series_for already logged the warning.
                skipped_foreign += 1
                new_texts.append(obj)
                continue
            as_of_d, as_of_last = close_on_or_before(series, as_of)
            tgt_d, new_last = close_on_or_before(series, target)
            stale = (target - tgt_d).days if tgt_d else None

        # Round closes to 2dp now: the sources can return extra precision
        # (e.g. 24.703) and the file stores 2dp values. Rounding here
        # keeps the cross-check, the stored `last`, and the return maths all
        # consistent with the 2dp values in the file.
        if as_of_last is not None:
            as_of_last = r2(as_of_last)
        if new_last is not None:
            new_last = r2(new_last)

        # --- cross-check against the stored `last` -----------------------
        # The stored `last` must be a real recent close for this ticker.
        # It is normally the close on the as-of date, but a ticker whose
        # source was unavailable on a previous run (e.g. a Yahoo ticker
        # left behind by a 429) can legitimately be weeks behind,
        # so for non-MSGS tickers accept any close within CROSS_CHECK_DAYS
        # before the as-of date. MSGS is priced from StockAnalysis and is
        # always current, so it keeps the strict check.
        tol = max(TOL_ABS, TOL_REL * abs(f["last"]))
        if ticker in ("MSGS", "FDX"):
            if as_of_last is None or abs(as_of_last - f["last"]) > tol:
                errors.append(
                    "%s: cross-check failed — stored last %.2f but close "
                    "on %s is %.2f"
                    % (ticker, f["last"], as_of_d, as_of_last))
                new_texts.append(obj)
                continue
        else:
            if as_of_last is None:
                errors.append("%s: no close on or before as-of %s"
                              % (ticker, as_of_str))
                new_texts.append(obj)
                continue
            recent = sorted(
                ((dd, r2(cc)) for dd, cc in series.items()
                 if dd <= target and abs((as_of - dd).days) <= CROSS_CHECK_DAYS),
                reverse=True)
            matched = None
            for cd, cc in recent:
                if abs(cc - f["last"]) <= tol:
                    matched = cd
                    break
            if matched is None and target < as_of:
                # Recovery: the file's as-of date is ahead of the
                # guard-capped target, which can only mean a previous
                # run wrote intraday prices as closes (see the close
                # guard above). The stored `last` is then today's
                # intraday bar, so it cannot match any close on or
                # before the target — but it should match the bar on
                # the as-of date itself. Accept that as `matched`, so
                # the run can re-price the record back to the last
                # completed close instead of aborting. (Once the day
                # has closed, the intraday bar is replaced by the true
                # close and this fallback no longer matches — the
                # record then fails loudly, as it should.)
                _ad, _ac = close_on_or_before(series, as_of)
                if (_ad == as_of and _ac is not None
                        and abs(r2(_ac) - f["last"]) <= tol):
                    matched = _ad
            if matched is None and as_of_last:
                # Recovery: sources publish a preliminary close on the
                # evening of the trading day and sometimes revise it
                # afterwards (e.g. GOOGL/AMZN 16 Dec 2026, revised by
                # ~0.08%). The stored `last` is then the preliminary bar
                # and matches no final close, which would block every
                # later run. Accept it when it sits within 0.25% of the
                # as-of close — far tighter than a wrong symbol would
                # land — and re-price from the fetched series.
                if abs(f["last"] - as_of_last) <= 0.0025 * abs(as_of_last):
                    matched = as_of_d
                    warnings.append(
                        "%s: stored last %.2f matches no close but is "
                        "within 0.25%% of the %s close %.2f — treating "
                        "as a revised preliminary bar"
                        % (ticker, f["last"], as_of_str, as_of_last))
            if matched is None:
                errors.append(
                    "%s: cross-check failed — stored last %.2f matches no "
                    "close within %d days before %s"
                    % (ticker, f["last"], CROSS_CHECK_DAYS, as_of_str))
                new_texts.append(obj)
                continue

        # --- new close ----------------------------------------------------
        if new_last is None or stale is None or stale > MAX_STALE_DAYS:
            errors.append("%s: no usable close near target %s (latest %s)"
                          % (ticker, target_str, tgt_d))
            new_texts.append(obj)
            continue
        if stale:
            warnings.append("%s: latest close is %s (%d day(s) before target %s)"
                            % (ticker, tgt_d, stale, target_str))

        # --- recompute returns --------------------------------------------
        # Total-return rows (totalReturn:true) compute ret from ADJUSTED
        # closes, which fold in distributions; every other row uses the
        # unadjusted closes. SPY is price-based for all rows. If the
        # adjusted closes are unavailable, the row is left completely
        # unchanged (never repriced on price alone).
        a_entry = None
        adj_series = None
        if f["totalReturn"]:
            _em = re.search(r'entryDate:"([^"]+)"', obj)
            if not _em:
                warnings.append("%s: total-return row with no entryDate — "
                                "leaving unchanged" % ticker)
                new_texts.append(obj)
                continue
            _entry_date = parse_file_date(_em.group(1))
            try:
                adj_series = series_for_adj(ticker)
            except RuntimeError as exc:
                errors.append("%s: %s" % (ticker, exc))
                new_texts.append(obj)
                continue
            if adj_series is None:
                # series_for_adj already logged the warning.
                skipped_foreign += 1
                new_texts.append(obj)
                continue
            _ad, a_entry = close_on_or_before(adj_series, _entry_date)
            if a_entry is None:
                # Adjusted history is only 1y: a total-return row whose
                # entry is older than a year (OCI.AS, entry 9 Oct 2024)
                # has no adjusted entry in it. Fall back to Yahoo 5y
                # adjusted closes for the entry lookup (the strip code
                # already does this); the 1y series still supplies the
                # target close below.
                _sym = YAHOO_SYMBOL_MAP.get(ticker, ticker)
                try:
                    _adj5 = get_yahoo_5y_adj(_sym)
                except RuntimeError as exc:
                    _adj5 = None
                    warnings.append(
                        "%s: Yahoo 5y adjusted history unavailable (%s)"
                        % (ticker, exc))
                if _adj5 is not None:
                    _ad, a_entry = close_on_or_before(_adj5, _entry_date)
            if a_entry is None:
                errors.append("%s: no adjusted close on or before entry %s"
                              % (ticker, _entry_date))
                new_texts.append(obj)
                continue
            _td, a_last = close_on_or_before(adj_series, target)
            if a_last is None:
                errors.append("%s: no adjusted close near target %s"
                              % (ticker, target_str))
                new_texts.append(obj)
                continue
            unrounded_ret = (a_last / a_entry - 1.0) * 100.0
        else:
            unrounded_ret = (new_last / f["entry"] - 1.0) * 100.0
        # SPY entry close from SPY history at the entry date (first SPY
        # close on/after it — a foreign entry can fall on a US holiday).
        # Deriving it from history every run keeps spy on the true
        # entry-to-target basis; recovering it from the stored spy
        # return preserved any basis error in the stored value forever
        # (139 rows had drifted by Dec 2026, foreign rows frozen since
        # the Yahoo outage worst). Recovery remains only as a fallback
        # when SPY history cannot reach the entry date (Yahoo 5y fetch
        # failed and the entry predates the StockAnalysis 1y window):
        # then the base is the SPY close on the date the stored `last`
        # was priced to (matched), not necessarily the file as-of date.
        spy_entry = None
        _em2 = re.search(r'entryDate:"([^"]+)"', obj)
        if _em2:
            _entry_d = parse_file_date(_em2.group(1))
            _sd, _sc = close_on_or_after(spy_strip_series, _entry_d)
            # Guard (18 Dec 2026): when the Yahoo 5y fetch fails on the
            # runner, spy_strip_series is only the StockAnalysis 1y
            # window, and close_on_or_after then returns the window's
            # first close for every older entry — the 17 Dec bot run
            # reset 171 rows' spy to the 1y-window return (7.11%).
            # Accept the history close only when it actually falls at
            # the entry (within 5 days, for holidays/weekends);
            # otherwise fall through to the recovery fallback below.
            if _sc is not None and (_sd - _entry_d).days <= 5:
                spy_entry = r2(_sc)
        if spy_entry is None:
            if ticker == "MSGS":
                _spy_base = as_of_spy
            else:
                # Cap matched at the file as-of date: the cross-check
                # can match the stored last against the target close
                # itself when the price barely moved, which would
                # freeze spy at its stored value (seen in simulation
                # 18 Dec 2026). The stored spy basis is never later
                # than the as-of date.
                _bd, _bs = close_on_or_before(
                    spy_series, min(matched, as_of))
                _spy_base = r2(_bs)
            spy_entry = _spy_base / (1.0 + f["spy"] / 100.0)
        unrounded_spy = (target_spy / spy_entry - 1.0) * 100.0
        try:
            obj = replace_fields(obj, {
                "last": new_last,
                "ret": r2(unrounded_ret),
                "spy": r2(unrounded_spy),
                "excess": r2(unrounded_ret - unrounded_spy),
            })
        except RuntimeError as exc:
            errors.append("%s: %s" % (ticker, exc))
            new_texts.append(obj)
            continue

        # --- refresh the 52-week high/low ---------------------------------
        # Window ends on the date of the new close (tgt_d), so the high/low
        # is always as-of the same date as the price. For MSGS the series
        # is the combined MSGK + 0.5 x MSGR close.
        if ticker in ("MSGS", "FDX"):
            hl_series = {}
            for d in sorted(msgk):
                if d > tgt_d:
                    continue
                _d2, c2 = close_on_or_before(msgr, d)
                if _d2 is None:
                    # FDX before the spin-off: the FDX close alone is
                    # the combined holding's value then.
                    if ticker == "FDX":
                        hl_series[d] = r2(msgk[d])
                    continue
                hl_series[d] = r2(msgk[d] + 0.5 * c2)
        else:
            hl_series = series
        h52, l52 = window_high_low(hl_series, tgt_d)
        if h52 is not None and l52 is not None:
            try:
                obj = set_52w(obj, h52, l52)
                refreshed_52w += 1
            except RuntimeError as exc:
                errors.append("%s: %s" % (ticker, exc))
                new_texts.append(obj)
                continue
        else:
            warnings.append("%s: no 52-week history in window ending %s — "
                            "leaving h52/l52 unchanged" % (ticker, tgt_d))

        # --- maintain the return strip (Longs only) -------------------
        # Recompute each elapsed window from price history and write the
        # recomputed value, overwriting the stored one: with the SPY
        # entry close derived from SPY history (17 Dec 2026), the
        # recomputation is exact, and overwriting keeps every window on
        # the true basis (stored windows computed under the old
        # recovered-SPY-entry method had drifted with it). A stored
        # value is kept only when the history needed to recompute it is
        # unavailable. Non-Long records keep no strip. A Yahoo failure
        # for the strip history leaves the strip unchanged (warning
        # only).
        _head, _ = split_head(obj)
        _lm = re.search(r'list:"([^"]+)"', _head)
        if _lm and _lm.group(1) == "Long":
            _em = re.search(r'entryDate:"([^"]+)"', _head)
            if not _em:
                warnings.append("%s: Long with no entryDate — strip skipped"
                                % ticker)
            else:
                _entry_date = parse_file_date(_em.group(1))
                # Ticker series for the strip: reuse the 1y series when
                # it covers the entry date, else Yahoo 5y.
                _strip_series = None
                if ticker == "FDX":
                    # All strip windows elapsed before the Jun 2026
                    # spin-off; stored values are final. Yahoo's FDX
                    # history is spin-adjusted, so recomputing against
                    # the actual pre-spin entry would misstate them.
                    _strip_series = None
                elif ticker == "MSGS":
                    _hl = hl_series
                    if _hl and min(_hl) <= _entry_date:
                        _strip_series = _hl
                    else:
                        try:
                            _k5 = get_yahoo_5y_adj("MSGK")
                            _r5 = get_yahoo_5y("MSGR")
                            _strip_series = {}
                            for _d in sorted(_k5):
                                _dd, _cc = close_on_or_before(_r5, _d)
                                if _dd is not None:
                                    _strip_series[_d] = r2(_k5[_d] + 0.5 * _cc)
                                else:
                                    # Before the 26 Oct 2026 spin-off there
                                    # is no MSGR leg. Yahoo's MSGK history
                                    # is spin-off-adjusted (close ==
                                    # adjclose on every date checked, Jan
                                    # 2024–Nov 2025), so the adjusted MSGK
                                    # close alone is the combined holding's
                                    # value on the post-spin-off basis —
                                    # and is what the TIP599 entry $142.24
                                    # is priced from. Dropping these dates
                                    # left the TIP599 strip null forever.
                                    _strip_series[_d] = r2(_k5[_d])
                        except RuntimeError as exc:
                            warnings.append("%s: strip history unavailable "
                                            "(%s) — strip unchanged" % (ticker, exc))
                else:
                    # Total-return rows use adjusted closes for the strip
                    # too (the 1y adjusted series when it covers the
                    # entry date, else Yahoo 5y adjusted closes).
                    if f["totalReturn"]:
                        if adj_series and min(adj_series) <= _entry_date:
                            _strip_series = adj_series
                        else:
                            _sym = YAHOO_SYMBOL_MAP.get(ticker, ticker)
                            try:
                                _strip_series = get_yahoo_5y_adj(_sym)
                            except RuntimeError as exc:
                                warnings.append("%s: strip history unavailable "
                                                "(%s) — strip unchanged" % (ticker, exc))
                    elif series and min(series) <= _entry_date:
                        _strip_series = series
                    else:
                        _sym = YAHOO_SYMBOL_MAP.get(ticker, ticker)
                        try:
                            _strip_series = get_yahoo_5y(_sym)
                        except RuntimeError as exc:
                            warnings.append("%s: strip history unavailable "
                                            "(%s) — strip unchanged" % (ticker, exc))
                if _strip_series is not None:
                    _cur = parse_strip(obj) or {}
                    _new = {}
                    for _name, _days, _months in STRIP_WINDOWS:
                        _exit = strip_exit_date(_entry_date, (_name, _days, _months))
                        _stored = _cur.get(_name)
                        if _exit > target:
                            # Window not yet elapsed. A stored value
                            # here could only have been filled by a run
                            # that treated an intraday day as closed
                            # (a legitimate run only fills windows whose
                            # exit is on or before its target, and
                            # targets never move backwards) — so it is
                            # a live price written as a close, and it
                            # must not be frozen in: reset it to null
                            # so the window is filled correctly once it
                            # has really elapsed.
                            if _stored is not None:
                                warnings.append(
                                    "%s strip %s: stored %.2f but window "
                                    "exits %s, after the last completed "
                                    "close %s — resetting to null (filled "
                                    "from intraday prices)"
                                    % (ticker, _name, _stored,
                                       fmt_date(_exit), target_str))
                            _new[_name] = None
                            continue
                        # Exit reached: recompute from history and write
                        # the recomputed value (see above). Keep the
                        # stored value only when history cannot reach
                        # the exit date.
                        _td, _tc = close_on_or_before(_strip_series, _exit)
                        _sd, _sc = close_on_or_before(spy_strip_series, _exit)
                        if _tc is None or _sc is None:
                            _new[_name] = _stored
                            continue
                        _uret = (_tc / (a_entry if f["totalReturn"] else f["entry"])
                                 - 1.0) * 100.0
                        _uspy = (_sc / spy_entry - 1.0) * 100.0
                        _val = r2(_uret - _uspy)
                        _new[_name] = _val
                        if _stored is None:
                            strip_filled += 1
                        elif _val != _stored:
                            strip_corrected += 1
                    try:
                        _obj2 = set_strip(obj, _new)
                        if _obj2 != obj:
                            obj = _obj2
                    except RuntimeError as exc:
                        errors.append("%s: %s" % (ticker, exc))
                        new_texts.append(obj)
                        continue
        new_texts.append(obj)
        repriced += 1

    # --- blank-strip check (8 Dec 2026, MSGS TIP599) -------------------
    # Flag any priced Long whose strip still has an elapsed window null.
    # Printed immediately (not only in the warnings block at the end) so
    # it surfaces even on an idempotent run, where nothing is written
    # and the summary/warnings are skipped, and even when the run later
    # refuses to write because of errors.
    for _ticker, _entry, _null_windows in blank_strip_flags(new_texts, target):
        _msg = ("BLANK-STRIP CHECK: %s (entry %s) has elapsed window(s) "
                "still null: %s — investigate (series gap or strip-history "
                "fetch failure); held/takeover rows are excluded by design"
                % (_ticker, _entry, ",".join(_null_windows)))
        print("  " + _msg)
        warnings.append(_msg)

    if errors:
        print("ERRORS — refusing to write index.html:", file=sys.stderr)
        for e in errors:
            print("  - " + e, file=sys.stderr)
        return 1

    # --- rebuild the PICKS body, splicing objects back in place -----------
    # (interstitial text — section comments, commas, whitespace — is kept
    # exactly as it was).
    parts, pos = [], 0
    for (start, end, _old), new_obj in zip(spans, new_texts):
        parts.append(picks_text[pos:start])
        parts.append(new_obj)
        pos = end
    parts.append(picks_text[pos:])
    new_body = "".join(parts)
    new_html = html[:m.start(1)] + new_body + html[m.end(1):]

    # --- update the date strings (targeted locations only) ----------------
    # KPI box
    new_html, n1 = re.subn(
        r'(<div class="kpi"><div class="n">)' + re.escape(as_of_str) +
        r'(</div><div class="l">prices current to the last completed trading day</div>)',
        r"\g<1>" + target_str + r"\g<2>", new_html)
    # Methodology paragraph
    new_html, n2 = re.subn(
        r"currently the " + re.escape(as_of_str) + r" close",
        "currently the " + target_str + " close", new_html)
    # Mobile-card fallback in the render code
    new_html, n3 = re.subn(
        r'\(p\.lastDate\|\|"' + re.escape(as_of_str) + r'"\)',
        '(p.lastDate||"' + target_str + '")', new_html)
    # Section comments inside the PICKS array ("to 18 Nov 2026",
    # "priced to 18 Nov 2026 close"): replace the date only inside
    # /* ... */ comment spans, so an epDate/entryDate can never be touched.
    comment_hits = []

    def _comment_sub(match):
        span = match.group(0)
        if as_of_str in span:
            comment_hits.append(span)
            return span.replace(as_of_str, target_str)
        return span

    new_html, _n4 = re.subn(r"/\*[^*]*\*/", _comment_sub, new_html)
    if n1 != 1 or n2 != 1 or n3 != 1 or not comment_hits:
        sys.exit("ERROR: date-string update hit an unexpected count "
                 "(KPI=%d methodology=%d fallback=%d comment spans with date=%d)"
                 % (n1, n2, n3, len(comment_hits)))
    print("date strings updated: KPI, methodology, fallback, %d comment span(s)"
          % len(comment_hits))

    if new_html == html:
        print("no changes to write (already current).")
        return 0
    with open(index_path, "w", encoding="utf-8") as fh:
        fh.write(new_html)

    print("re-priced %d records to %s (SPY %.2f); refreshed 52-week high/low on %d; strip: %d window(s) newly filled, %d corrected to the recomputed value; skipped %d no-price, %d held, %d Yahoo-unavailable"
          % (repriced, target_str, target_spy, refreshed_52w,
             strip_filled, strip_corrected,
             skipped_no_price, skipped_held, skipped_foreign))
    for w in warnings:
        print("  warning: " + w)
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as fh:
            fh.write("target_date=%s\n" % target_str)
            fh.write("spy_close=%.2f\n" % target_spy)
            fh.write("records_repriced=%d\n" % repriced)
    return 0


if __name__ == "__main__":
    sys.exit(main())
