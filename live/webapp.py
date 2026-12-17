"""Flask webapp for the GEPO live tracker.

Routes:
  GET  /                    — live page (auto-polls /api/latest.json)
  GET  /history             — list of frozen 15:45 daily snapshots
  GET  /actuals             — user-selected actual trades copied from history/snapshots
  GET  /api/latest.json     — most recent ranked snapshot (frozen flag set if past 15:45)
  GET  /api/notifications/latest — most recent freeze payload (for Mya pickup)

Run:
  python -m live.webapp           # http://127.0.0.1:5050
"""
from __future__ import annotations
import gzip
import hashlib
import json
import marshal
import math
import os
import sys
import tempfile
import time
from datetime import datetime, time as dtime, date as ddate
from pathlib import Path

from flask import Flask, jsonify, render_template, abort, request, send_from_directory, g, make_response

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from live import live_config
from live.regime import current_regime
from live import trading_calendar
from live import market_hours
from live import credit_basis
import spreads
import ent_canon as ec


app = Flask(
    __name__,
    template_folder=str(Path(__file__).parent / "templates"),
    static_folder=str(Path(__file__).parent / "static"),
)
# Pick up template + CSS edits on the next request without restarting Flask.
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.jinja_env.auto_reload = True
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0   # static files served with no-cache

APP_PROFILE = os.environ.get("GEPO_APP_PROFILE", "main").strip().lower()
IS_EURO_PROFILE = APP_PROFILE in {"euro", "gepo-euro", "gepo_euro"}
# gepo-debit-ticker (user 2026-10-30): GEPO_SITE=debit renders the same payloads as parity debit
# spreads, with its own Actuals store, marks and IBKR payload (live/stores.py).
from live import stores as _stores
from live import actuals_merge
IS_DEBIT_SITE = _stores.is_debit_site()


def _data_path(name: str) -> Path:
    base = Path(ROOT) / "live" / "data"
    if IS_EURO_PROFILE:
        return base / "euro" / name
    return base / name


@app.context_processor
def _inject_app_profile():
    return {
        "app_profile": APP_PROFILE,
        "is_euro_profile": IS_EURO_PROFILE,
        # The canon booking multiple, so no template hardcodes it (user 2026-10-17: 1x everywhere).
        "book_mult": "%.2f" % float(getattr(__import__("ent_canon"), "FILL_MULT", 1.0)),
    }


# Half-away-from-zero rounding (NOT Python's banker's rounding). Use this
# for any monetary display so 172.5 rounds to 173, not 172.
def _round_half_up(x, digits=0):
    if x is None:
        return None
    mult = 10 ** digits
    f = float(x)
    # +1e-9: binary floats put 1 - 0.465 at 0.53499999..., which floored to 0.53 (user 2026-11-03:
    # 'mark should be rounding not flooring'). A true x.xx5 now rounds up as intended.
    if f >= 0:
        return math.floor(f * mult + 0.5 + 1e-9) / mult
    return -math.floor(-f * mult + 0.5 + 1e-9) / mult


def _short_date(v):
    """'2026-09-08' -> 'Sep 8'. The year is the same on every Actuals row, so it
    is pure width. Anything unparseable passes through untouched."""
    if not v:
        return v
    try:
        return datetime.strptime(str(v)[:10], "%Y-%m-%d").strftime("%b ") + str(
            int(datetime.strptime(str(v)[:10], "%Y-%m-%d").strftime("%d")))
    except (ValueError, TypeError):
        return v


def _strike(v):
    """205.00 -> '205', 202.50 -> '202.5', 202.25 -> '202.25'. Trailing zeros on
    whole-dollar strikes cost two characters a side on a table that is too wide."""
    if v is None:
        return "—"
    try:
        t = f"{float(v):.2f}".rstrip("0").rstrip(".")
        return t or "0"
    except (ValueError, TypeError):
        return str(v)


def _pin_open(pick, spot, settled=False) -> bool:
    """Yellow pin highlight (user 2026-09-14, clarified same day): ONLY on the pick's
    settlement day -- Friday, or Thursday on a Thursday-settle week -- i.e. when the
    pick expires today, is not yet settled, and spot sits inside the strikes
    (inclusive). Sitting between the strikes on a Monday is not a warning."""
    try:
        if settled or spot is None:
            return False
        exp = str(pick.get("expiry_date") or "")[:10]
        if not exp or exp != ddate.today().isoformat():
            return False
        s = float(spot); ks = float(pick.get("short_strike")); kl = float(pick.get("long_strike"))
        lo, hi = min(ks, kl), max(ks, kl)
        return lo <= s <= hi
    except (TypeError, ValueError):
        return False


app.jinja_env.filters['rd'] = _round_half_up


def _px(v, p):
    """Price as he trades it (live/debit_mode.py): a debit row's credit equivalent shows as the debit,
    width minus the credit at the 2dp shown, so a gate tie reads as a tie both ways. Credit rows pass through."""
    if v is None or not isinstance(p, dict) or p.get("structure") != "debit":
        return v
    try:
        # The debit rounded as a debit, the way the ticket shows it (user 2026-11-02: 'just proper round').
        return _round_half_up(abs(float(p["short_strike"]) - float(p["long_strike"])) - float(v), 2)
    except (KeyError, TypeError, ValueError):
        return v


app.jinja_env.filters['px'] = _px

# The green Actuals row (user 2026-11-06: 'any rows with 90+% pct light up green'): an open debit
# row whose mark AS SHOWN is this much of its width or more. live/win_alert.py on Mya turns a row
# crossing it into a Telegram alert (user 2026-11-10).
ACTUALS_GREEN_PCT = 90
# After hours and settled rows the pct is where the SPOT sits against the spread's midpoint (no quote),
# and the row only goes green once the spot is past the short strike (user 2026-11-13: 'after hours rows
# should only go green if they are >= 101%'): 100% is the spot sitting exactly on it.
ACTUALS_GREEN_PCT_AH = 101


def _pct_green(r: dict) -> bool:
    """Green (and the Telegram alert) only on a row still OPEN: not closed on the site, not settled;
    at ACTUALS_GREEN_PCT on the in-session mark, ACTUALS_GREEN_PCT_AH on the spot-based pct."""
    if r.get("pct") is None or r.get("closed") or (r.get("outcome_row") or {}).get("result"):
        return False
    return r["pct"] >= (ACTUALS_GREEN_PCT if r.get("pct_basis") == "mark" else ACTUALS_GREEN_PCT_AH)


def _pct_of_width(r: dict):
    """The Pct cell of a debit row on the debit site, at the whole percent; None otherwise. Computed once
    so the cell, the green row and /api/actuals/wins.json cannot disagree. Sets r['pct_basis'] ('mark'
    or 'spot') and r['pct_spot'].

    IN SESSION (user 2026-11-11: 'during market hours pct based on mark'): the debit mark as quoted over
    the width, unclamped, so a quote outside the width prints past 100% or under 0%. A row closed on the
    site keeps its locked mark.
    AFTER HOURS and settled rows (user 2026-11-11: 'pct to reflect the spot price not the mark'; user
    2026-11-17: relative to the midpoint of the spread): where THE SPOT SHOWN sits between the strikes,
    unclamped: +100% at the short strike, 0% at the midpoint, -100% at the long strike, past either
    beyond. Settled rows use the settlement close."""
    p = r.get("pick") or {}
    if not (IS_DEBIT_SITE and p.get("structure") == "debit"):
        return None
    try:
        ks, kl = float(p["short_strike"]), float(p["long_strike"])
        w = abs(ks - kl)
        if w <= 0:
            return None
    except (KeyError, TypeError, ValueError):
        return None
    orow = r.get("outcome_row") or {}
    lm = r.get("last_marked") or {}
    settled = orow.get("underlying_price") is not None
    use_mark = (not settled and lm.get("current_mark") is not None
                and (r.get("closed") or _in_session_ts(_server_now_et())))
    try:
        if use_mark:
            # IN SESSION and closed rows (user 2026-11-13: 'pct should be % of max win if positive, and % of
            # max loss if negative'): the row's P&L per contract over its max win (width - debit paid) when
            # positive, over its max loss (the debit paid) when negative, so +100% is the full win and
            # -100% the full loss, both against the fill. Outside hours stays the spot-based value below.
            _pnl, _ = _actuals_row_pnl(r)
            _ac = p.get("actual_credit")
            _bc = float(_ac) if _ac is not None else credit_basis.entry_credit(p)     # credit scale = max win/sh
            if _pnl is None or _bc is None:
                return None
            _bc = float(_bc)
            _max_win, _max_loss = _bc * 100, (w - _bc) * 100
            r["pct_basis"], r["pct_pnl"] = "mark", float(_pnl)
            r["pct_den"], r["pct_den_name"] = (_max_win, "max win") if _pnl >= 0 else (_max_loss, "max loss")
            if r["pct_den"] <= 0:
                return None
            return _round_half_up(float(_pnl) / r["pct_den"] * 100)
        lt = r.get("last_track") or {}
        spot = orow.get("underlying_price") if settled else lt.get("underlying_price")
        if spot is None:
            return None
        spot = _round_half_up(float(spot), 2)
        raw = (ks - spot) if p.get("spread_type") == "bull_put" else (spot - ks)   # the credit twin's value
        r["pct_basis"], r["pct_spot"] = "spot", spot
        # Against the MIDPOINT of the spread (user 2026-11-17: '100% is the short strike. can go over 100%
        # when it passes. -100% is the long strike, and similarly can go below -100%'): 0% is the spot
        # halfway between the strikes, unclamped both ways.
        return _round_half_up((w / 2 - raw) / (w / 2) * 100)
    except (KeyError, TypeError, ValueError):
        return None
# Max win on a debit row = width - the debit AS SHOWN = the floored credit equivalent (user 2026-11-02:
# 'some of them add up to more than the width. you have to do width - the rounded debit').
app.jinja_env.filters['fl2'] = lambda v: _round_half_up(float(v), 2) if v is not None else v   # proper rounding (user 2026-11-02)
app.jinja_env.globals['is_debit_site'] = IS_DEBIT_SITE


app.jinja_env.globals['pin_open'] = _pin_open


def _is_held(pick: dict) -> bool:
    """Template helper: this pick (name, side, strikes, expiry) is already an unexpired
    Actuals row. Same rule as the live tab's blue +. Cached per request."""
    keys = getattr(g, "_held_keys", None)
    if keys is None:
        keys = _held_keys(); g._held_keys = keys
    try:
        return (pick.get("ticker"), pick.get("spread_type"), round(float(pick.get("short_strike")), 2),
                round(float(pick.get("long_strike")), 2), str(pick.get("expiry_date") or "")[:10]) in keys
    except (TypeError, ValueError):
        return False


def _held_cmp(pick: dict) -> str | None:
    """Template helper mirroring the live tab's +: "same" (exact option already held,
    blue), "better"/"worse" (same name and side, strike away from / with the move --
    green/red), or None. Cached per request."""
    try:
        tk, st = pick.get("ticker"), pick.get("spread_type")
        exp = str(pick.get("expiry_date") or "")[:10]
        ks = round(float(pick["short_strike"]), 2)
        kl = round(float(pick["long_strike"]), 2)
    except (TypeError, ValueError, KeyError):
        return None
    keys = getattr(g, "_held_keys", None)
    if keys is None:                     # was re-reading actuals.json on every row (422x per History render)
        keys = _held_keys(); g._held_keys = keys
    if (tk, st, ks, kl, exp) in keys:
        return "same"
    shortmap = getattr(g, "_held_shorts", None)
    if shortmap is None:
        shortmap = _held_shorts(); g._held_shorts = shortmap
    shorts = shortmap.get((tk, st, exp))
    if not shorts:
        return None
    ref = max(shorts) if st == "bear_call" else min(shorts)
    if ks == ref:
        return "same"
    adverse = (ks > ref) if st == "bear_call" else (ks < ref)
    return "worse" if adverse else "better"


app.jinja_env.globals['is_held'] = _is_held
app.jinja_env.globals['held_cmp'] = _held_cmp
app.jinja_env.filters['shortdate'] = _short_date
app.jinja_env.filters['strike'] = _strike


# ── Helpers ────────────────────────────────────────────────────────────────

_GZ_CACHE: dict = {}


@app.after_request
def _no_store(resp):
    """Pages and JSON are live numbers (user 2026-11-11: 'should just be up to date any time I look'):
    tell the phone's browser and anything in between never to serve them from a cache."""
    if (resp.mimetype or "").startswith(("text/html", "application/json")):
        resp.headers["Cache-Control"] = "no-store, max-age=0"
    return resp


@app.after_request
def _gzip_response(resp):
    """Compress HTML/JSON pages (user 2026-10-01: tabs slow to open). The pages went out
    uncompressed -- History 545 KB, Backtest 6.9 MB. Compressed bodies are kept by content hash
    so an unchanged page is not recompressed."""
    try:
        if (resp.status_code != 200 or resp.direct_passthrough or resp.headers.get("Content-Encoding")
                or "gzip" not in (request.headers.get("Accept-Encoding") or "").lower()
                or not (resp.mimetype or "").startswith(("text/", "application/json"))):
            return resp
        body = resp.get_data()
        if len(body) < 1024:
            return resp
        dig = hashlib.md5(body).digest()
        gz = _GZ_CACHE.get(dig)
        if gz is None:
            gz = gzip.compress(body, 5)
            if len(_GZ_CACHE) >= 32:
                _GZ_CACHE.clear()
            _GZ_CACHE[dig] = gz
        resp.set_data(gz)
        resp.headers["Content-Encoding"] = "gzip"
        resp.headers["Content-Length"] = str(len(gz))
        resp.headers.add("Vary", "Accept-Encoding")
    except Exception:
        pass
    return resp


_READ_JSON_CACHE: dict = {}     # (path, raw) -> ((mtime_ns, size, inode), marshal blob of the parsed, site-viewed file)


def _read_json(path: Path, raw: bool = False) -> dict | None:
    """raw=True (2026-11-11): the file as written, no debit twinning, for the credit book's rows carried
    on the debit site's Actuals (user: 'backfill ... same for actuals tab'). A credit row that merged
    its source's TWIN took the twin's structure and priced as a debit (AXP 325/322.5 settled L showed
    -$2 for -$127)."""
    # Parsed-file cache (user 2026-11-19: tabs slow to switch, 'especially actuals' -- the page re-parsed
    # 331 JSON files a load). Keyed on the file's mtime and size, so a rewritten file is re-read on the
    # next call; every caller still gets its OWN copy (they write into what they are handed), unpacked
    # from a marshal blob, which is several times quicker than parsing the JSON text again.
    # Only the day files (frozen/, intraday_picks/): the bulk of the reads. The books a click edits
    # (actuals) and the per-scan boards are small, single reads, and stay read straight off disk.
    try:
        st = path.stat()
    except OSError:
        return None
    cacheable = path.parent.name in ("frozen", "intraday_picks")
    key = (str(path), bool(raw))
    sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    hit = _READ_JSON_CACHE.get(key) if cacheable else None
    if hit and hit[0] == sig:
        return marshal.loads(hit[1])
    try:
        with open(path) as f:
            d = json.load(f)
    except (json.JSONDecodeError, OSError):
        return None
    if IS_DEBIT_SITE and isinstance(d, dict) and not raw:
        _debit_view(d)
    if cacheable:
        try:
            _READ_JSON_CACHE[key] = (sig, marshal.dumps(d))
        except ValueError:
            _READ_JSON_CACHE.pop(key, None)
    return d


def _r2(x) -> float:
    """Proper rounding at 2dp, half-up (user 2026-11-02: 'just proper round for both credit and debit sites')."""
    return math.floor(float(x) * 100 + 0.5 + 1e-9) / 100


def _gate_clears(p: dict, mid, wa) -> bool:
    """The check mark judges the price AS SHOWN: a credit rounded >= walkaway; a debit rounded <= max
    debit (width - walkaway). Same test both sites, on the number the user reads."""
    if mid is None or wa is None:
        return False
    if (p or {}).get("structure") == "debit":
        w = float(p.get("spread_width") or abs(float(p["short_strike"]) - float(p["long_strike"])))
        return _r2(w - float(mid)) <= _r2(w - float(wa)) + 1e-9
    return _r2(mid) >= float(wa)


def _best_book(r: dict) -> None:
    """Which book pays more right now (user 2026-11-02: 'a mix of both debits and credits, whichever
    one is giving the better credit/max win'). credit_px = the put book's credit, debit_px = the call
    book's credit equivalent (width - debit). Compared at the 2dp shown; same payoff either way."""
    c, d = r.get("credit_px"), r.get("debit_px")
    try:
        if c is None or d is None:
            r["best_book"] = None
            return
        c2, d2 = _r2(c), _r2(d)
        r["best_book"] = "tie" if c2 == d2 else ("credit" if c2 > d2 else "debit")
    except (TypeError, ValueError):
        r["best_book"] = None


def _debit_row(r: dict) -> bool:
    """Rewrite one ranked/frozen/snap row as its parity debit twin, in place. The credit inside stays a
    credit equivalent (width - debit), which is what every book, gate and P&L already runs on; the
    templates' px filter shows the debit. False when the row has no twin (not tradable as a debit)."""
    if not isinstance(r, dict) or r.get("structure") == "debit":
        return True
    ts, tl = r.get("twin_short_conid"), r.get("twin_long_conid")
    if not ts or not tl:
        return False
    r["credit_short_conid"], r["credit_long_conid"] = r.get("short_conid"), r.get("long_conid")
    r["credit_px"] = r.get("net_credit")          # the put book's credit, for the best-book marker
    r["short_conid"], r["long_conid"] = ts, tl
    r["structure"] = "debit"
    for a, b in (("short_bid", "par_short_bid"), ("short_ask", "par_short_ask"),
                 ("long_bid", "par_long_bid"), ("long_ask", "par_long_ask")):
        if r.get(b) is not None:
            r[a] = r[b]
    try:
        w = float(r.get("spread_width") or abs(float(r["short_strike"]) - float(r["long_strike"])))
    except (KeyError, TypeError, ValueError):
        w = None
    mid = r.get("twin_combo_credit_mid")
    src = "twin_combo_mid"
    # A twin bag quoted 0/0 came through the scan as a credit equal to the width (debit $0.00,
    # 2026-11-02 RTX / SBUX). That is an empty book: fall through to the twin leg mids.
    if mid is not None and w is not None and (float(mid) <= 0 or float(mid) >= w - 1e-9):
        mid = None
        r["twin_combo_bid"] = r["twin_combo_ask"] = r["twin_combo_credit_mid"] = None
    if mid is None:
        mid, src = r.get("twin_leg_credit"), "twin_leg_mid"
        # Twin legs on a book wider than the spread are not a price (the scan's credible-book rule);
        # fall through to parity off the credit quote, the same chain the ranker uses for qualified_debit.
        try:
            import config as _cfg0
            _mbw0 = getattr(_cfg0, "QUOTE_MAX_BOOK_W", None)
            if mid is not None and _mbw0 is not None and w:
                _bw0 = sum(abs(float(r.get(a) or 0) - float(r.get(b) or 0))
                           for a, b in (("par_short_ask", "par_short_bid"), ("par_long_ask", "par_long_bid")))
                if _bw0 > float(_mbw0) * w + 1e-9 or not (float(r.get("par_short_bid") or 0) > 0 and float(r.get("par_long_bid") or 0) > 0):
                    mid = None
        except (TypeError, ValueError):
            pass
        # No parity fallback (user 2026-11-02: 'PRICE BY DEBIT THEN'): no usable twin quote = unquoted.
    r["combo_bid"], r["combo_ask"] = r.get("twin_combo_bid"), r.get("twin_combo_ask")
    r["combo_credit_mid"] = r.get("twin_combo_credit_mid")
    r["combo_priced"] = r.get("twin_combo_credit_mid") is not None
    if r.get("pnl") is None and not r.get("outcome"):
        if mid is not None and float(mid) <= 0:
            mid = None      # twin legs implying a debit at or over the width: junk book, same as no quote
        if mid is None or w is None:
            # No twin price at all: not tradable as a debit right now. Keep the row, no gate.
            r["quoted_credit"] = r["net_credit"] = None
            r["credit_source"] = "twin_unquoted"
            r["fill_targets"] = []
            r["debit_px"] = None
            _best_book(r)
            c_above = r.get("credit_above_min")
            if c_above is None:
                c_above = r.get("above_min")
            r["credit_above_min"], r["debit_above_min"] = bool(c_above), False
            r["above_min"] = False                     # its own book: no twin price, no gate
            r["gate_via"] = "credit" if c_above else None
            r["qualified"] = False
            return True
        try:
            mid = max(0.0, min(float(mid), w))
            r["quoted_credit"] = r["net_credit"] = round(mid, 4)
            r["credit_source"] = src
            r["debit_px"] = round(mid, 4)                 # the price the debit site shows (parity copy -> tie)
            _best_book(r)
            r["max_loss"] = round(w - mid, 4)
            r["fill_targets"] = [{"credit": round(mid, 4), "max_loss": r["max_loss"]}]
            r["credit_ratio"] = round(mid / r["max_loss"], 4) if r["max_loss"] > 0 else None
            # The gate (above_min / qualified) on the row is the CREDIT book's verdict. Re-run it
            # on the twin price with the ranker's rules: quote >= walkaway at 2dp, on a credible
            # book (GILD 170/172.5 showed ✓ off the credit quote beside a $2.50 debit, 2026-11-02).
            import config as _cfg
            wa = (r.get("credit_targets") or {}).get("walkaway_credit")
            if wa is None:
                d = r.get("dfit_short") if r.get("dfit_short") is not None else r.get("short_delta")
                mc = r.get("model_credit")
                tg = ec.credit_targets(abs(float(d)) if d is not None else None, r.get("DTE"), width=w,
                                        model_credit=float(mc) if mc is not None else None)
                wa = (tg or {}).get("walkaway_credit")
            if wa is not None:
                above = _gate_clears(r, mid, wa)      # rounded debit <= max debit
                _mbw = getattr(_cfg, "QUOTE_MAX_BOOK_W", None)
                if _mbw is not None:
                    if r.get("combo_priced"):
                        bw = abs(float(r["twin_combo_ask"]) - float(r["twin_combo_bid"]))
                    else:
                        bw = sum(abs(float(r.get(a) or 0) - float(r.get(b) or 0))
                                 for a, b in (("short_ask", "short_bid"), ("long_ask", "long_bid")))
                    r["quote_ok"] = bw <= float(_mbw) * w + 1e-9
                    above = above and r["quote_ok"]
                # Union gate (user 2026-11-02): either book clearing fair value qualifies the bet.
                c_above = r.get("credit_above_min")
                if c_above is None:
                    c_above = r.get("above_min")       # payload from before the union: above_min was the credit's own
                c_above, d_above = bool(c_above), bool(above)
                r["credit_above_min"], r["debit_above_min"] = c_above, d_above
                # Its own book (user 2026-11-02): the debit site's gate is the call book's verdict.
                r["above_min"] = d_above
                r["gate_via"] = "both" if (c_above and d_above) else "credit" if c_above else "debit" if d_above else None
                if getattr(_cfg, "SELECTION_MODE", "ground") != "fable":
                    r["qualified"] = bool(float(r.get("GROUND") or 0) >= _cfg.GROUND_THRESHOLD) and r["above_min"]
                else:
                    # The scan's debit pick set (ranker qualified_debit), un-qualified if the twin price fell.
                    _qd = r.get("qualified_debit")
                    r["qualified"] = bool(r.get("qualified") if _qd is None else _qd) and r["above_min"]
        except (KeyError, TypeError, ValueError):
            pass
    return True


def _debit_view(d: dict) -> None:
    """Debit site: every pick list in a payload becomes its twins; rows without a twin are dropped."""
    for key in ("ticker", "top_picks", "picks"):
        lst = d.get(key)
        if isinstance(lst, list) and lst and isinstance(lst[0], dict) and "short_strike" in lst[0]:
            d[key] = [r for r in lst if _debit_row(r)]
            # Live board only (not a frozen day): the frozen file's top_picks are what expire_frozen settles,
            # so a rebuilt set on the debit site's History would never get a result (2026-11-02 pre-freeze
            # audit). The debit site's History shows the frozen credit picks as twins until the debit book
            # gets its own freeze and settlement.
            if key == "top_picks" and not d.get("frozen_at") and isinstance(d.get("ticker"), list) and any("qualified_debit" in r for r in d["ticker"]):
                # The live board's picks are the debit site's OWN qualified rows (ranker qualified_debit),
                # not the credit book's (user 2026-11-02).
                d[key] = [r for r in d["ticker"] if r.get("qualified")]
            if not d[key]:
                # Every pick was a credit-only row (a day from before the debit book): History and
                # Snap skip it, or its card shows the credit book's totals over an empty table.
                d["_debit_empty"] = True
    for sc in d.get("scans") or []:
        if isinstance(sc, dict):
            _debit_view(sc)


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _is_past_freeze() -> bool:
    """True if wall-clock is past the FREEZE_AT time on a weekday.

    Uses local time. The fetcher and freezer are also scheduled in local time,
    so this is consistent.
    """
    now = datetime.now()
    if now.weekday() >= 5:  # weekend
        return False
    hh, mm = (int(x) for x in market_hours.shift(live_config.FREEZE_AT, now).split(":"))
    return now.time() >= dtime(hour=hh, minute=mm)


def _frozen_payload_today() -> dict | None:
    today = datetime.now().date().isoformat()
    return _read_json(Path(live_config.FROZEN_DIR) / f"{today}.json")


def _actuals_path() -> Path:
    return Path(live_config.ROOT_DIR) / _stores.actuals_name()


def _json_clone(obj):
    return json.loads(json.dumps(obj))


def _mark5(pick: dict):
    """The spread's IBKR mark as frozen by the stream at the last 5-minute boundary (combo_stream
    "mark5"; user 2026-11-19: 'refresh the target and max debit every 5 minutes and freeze it every 5
    minutes instead of the snap freeze. to protect me from crazy last minute moves'). None when the
    stream does not hold the spread."""
    try:
        _m = ((_stream_state().get("quotes") or {}).get(_stores.qkey(pick)) or {}).get("mark5")
        return float(_m) if _m is not None else None
    except (KeyError, TypeError, ValueError):
        return None


def _mark_basis(pick: dict, tg, mark):
    """The targets on the mark basis (user 2026-11-19: 'calculate model target range and max debit all
    from mark'), or tg unchanged when the canon is on the smile or the mark is not a usable price."""
    if getattr(ec, "TARGET_BASIS", "model") != "mark" or mark is None:
        return tg
    try:
        w = float(pick.get("spread_width") or abs(float(pick["short_strike"]) - float(pick["long_strike"])))
    except (KeyError, TypeError, ValueError):
        return tg
    return ec.mark_targets(mark, w, pick.get("structure") == "debit", base=tg) or tg


def _attach_targets(pick: dict, live_mark: bool = False) -> None:
    """D_ent canon (2026-09-13): min / target credit for the spread, from the smile-fit model
    credit when the ranker supplied one, else from the cross-sectional fair(d, DTE) formula.
    Also grades a recorded fill against them. IBKR quotes on the pick are left untouched.

    Mark basis (user 2026-11-19), never the moving mark ('target keeps changing now cuz its based on
    mark'): an Actuals row keeps entry_mark, the mark its levels showed at the +; an open Snap row
    (live_mark) takes the stream's 5-minute mark (_mark5), refreshed every 5 minutes and frozen in
    between; a row the stream does not hold falls back to snap_mark, the stamp snapshot_picks wrote
    when its scan snapped. A row with none stays on the smile, flagged basis 'model_fallback'."""
    try:
        d = pick.get("dfit_short")
        if d is None:
            d = pick.get("short_delta")
        width = pick.get("spread_width") or ((pick.get("net_credit") or 0) + (pick.get("max_loss") or 0))
        mc = pick.get("model_credit")
        tg = ec.credit_targets(abs(float(d)) if d is not None else None, pick.get("DTE"),
                               width=float(width) if width else None,
                               model_credit=float(mc) if mc is not None else None)
        _mk = pick.get("entry_mark")
        if _mk is None and live_mark:
            _mk = _mark5(pick)                 # refreshed every 5 minutes, frozen in between
        if _mk is None:
            _mk = pick.get("snap_mark")        # the scan's stamp, when the stream does not hold the row
        _tm = _mark_basis(pick, tg, _mk)
        if _tm is tg and live_mark and isinstance(tg, dict) and getattr(ec, "TARGET_BASIS", "model") == "mark":
            tg = {**tg, "basis": "model_fallback"}
        else:
            tg = _tm
        pick["credit_targets"] = tg
        pick["fill_grade"] = ec.grade_fill(pick.get("actual_credit"), float(width) if width else None, tg)
    except (TypeError, ValueError):
        pick["credit_targets"] = None
        pick["fill_grade"] = None


def _actuals_store() -> dict:
    payload = _read_json(_actuals_path())
    if not isinstance(payload, dict):
        return {"version": 1, "trades": []}
    payload.setdefault("version", 1)
    payload.setdefault("trades", [])
    return payload


def _pick_identity(pick: dict) -> str:
    parts = [
        pick.get("ticker"),
        pick.get("spread_type"),
        pick.get("expiry_date"),
        pick.get("short_strike"),
        pick.get("long_strike"),
    ]
    return "|".join(str(x) for x in parts)


def _source_id(source: dict, pick: dict) -> str:
    kind = source.get("kind")
    if kind == "frozen":
        return f"frozen:{source.get('date')}:{source.get('index')}:{_pick_identity(pick)}"
    if kind == "snapshot":
        return f"snapshot:{source.get('date')}:{source.get('hhmm')}:{source.get('index')}:{_pick_identity(pick)}"
    if kind == "live":
        return f"live:{source.get('date')}:{source.get('hhmm')}:{source.get('index')}:{_pick_identity(pick)}"
    return f"unknown:{_pick_identity(pick)}"


def _save_actual_from_source(source: dict, pick: dict, source_label: str, source_time: str | None) -> tuple[dict, bool]:
    store = _actuals_store()
    trade_id = _source_id(source, pick)
    now = datetime.now().isoformat(timespec="seconds")
    trades = store.get("trades") or []
    existing = next((t for t in trades if t.get("id") == trade_id), None)
    # Mark basis (user 2026-11-19): the row keeps the mark its levels were showing at the +, the
    # scan's stamp, so its target band and max debit stay the ones he entered on.
    if getattr(ec, "TARGET_BASIS", "model") == "mark":
        _em = _mark5(pick)
        if _em is None:
            _em = pick.get("snap_mark")
        if _em is not None:
            pick = {**pick, "entry_mark": round(float(_em), 4)}
    row = {
        "id": trade_id,
        "source": source,
        "source_label": source_label,
        "source_time": source_time,
        "added_at": now,
        "pick": _json_clone(pick),
    }
    if existing is not None:
        existing.update(row)          # row carries no actual_credit, so a typed fill survives
        added = False
    else:
        # No auto-fill (user 2026-09-15): the row shows (+) until the real fill is typed.
        # Contracts default to the last added row's (user 2026-11-16: 'default contract x for new
        # added actuals at the last'); a row with none set means 1, as the Qty cell shows it.
        if trades:
            _last = max(trades, key=lambda t: str(t.get("added_at") or ""))
            try:
                _lq = int(_last.get("qty") or 1)
            except (TypeError, ValueError):
                _lq = 1
            if _lq > 1:
                row["qty"] = _lq
        trades.append(row)
        added = True
    store["trades"] = trades
    # A re-add lifts the X's tombstone: NEE 80/81 X'd on 2026-12-16 and added back stayed on the
    # "deleted" list, so every sync from the Mac removed it again (user 2026-12-17).
    if trade_id in (store.get("deleted") or []):
        store["deleted"] = [d for d in store["deleted"] if d != trade_id]
    store["updated_at"] = now
    _atomic_write_json(_actuals_path(), store)
    return row, added


def _apply_quote(r: dict, mid: float, source: str, ts=None, bid=None, ask=None) -> None:
    """Set a row's credit to a quote: the credit, max-loss, fill target and ratio move together."""
    if bid is not None:
        r["combo_bid"], r["combo_ask"] = bid, ask
        r["combo_credit_mid"] = mid
    r["quoted_credit"] = r["net_credit"] = mid
    r["credit_source"] = source
    r["quote_ts"] = ts
    w = r.get("spread_width")
    if w:
        r["max_loss"] = round(float(w) - mid, 4)
        r["fill_targets"] = [{"credit": mid, "max_loss": r["max_loss"]}]
        r["credit_ratio"] = round(mid / r["max_loss"], 4) if r["max_loss"] > 0 else None


def _pick_as_shown(pick: dict, newest_scan_quote=None) -> dict:
    """The pick as the Snap / History row displays it, for the + to save. Both credit cells show
    the LIVE stream quote on an open spread the stream holds (Snap falls back to the newest scan's
    quote), and the + saved the row's own scan quote instead: UPS 102/101 on Snap read ~0.48 live
    and was saved at the 15:15 scan's 0.40 (user 2026-10-22). The live tab's + already overlays
    the stream (EOG, 2026-09-23); this is the same rule for the other two tabs."""
    pick = _json_clone(pick)
    if pick.get("pnl") is not None or pick.get("outcome") or pick.get("expiry_close") is not None:
        return pick                                   # settled: the scan quote is the record
    try:
        q = ((_stream_state().get("quotes") or {}).get(_stores.qkey(pick)))
    except (TypeError, ValueError):
        q = None
    if q and q.get("mid") is not None:
        _apply_quote(pick, q["mid"], "stream_mid", q.get("ts"), q.get("bid"), q.get("ask"))
    elif newest_scan_quote is not None:
        mid, hhmm = newest_scan_quote
        _apply_quote(pick, mid, f"scan_mid_{hhmm}")
    return pick


def _newest_scan_quote(pick: dict):
    """Snap's fallback credit when the stream does not hold the spread (see _cur_q in the Snap
    view): the newest quote for it among the scans of the newest day the page shows, then the
    live board if it is on that day."""
    def _k(x):
        try:
            return (x.get("ticker"), x.get("spread_type"), str(x.get("expiry_date") or "")[:10],
                    float(x.get("short_strike")), float(x.get("long_strike")))
        except (TypeError, ValueError):
            return None
    payload, date = None, ""
    for fp in sorted((Path(live_config.ROOT_DIR) / "intraday_picks").glob("*.json"), reverse=True):
        try:
            if datetime.strptime(fp.stem, "%Y-%m-%d").weekday() == 4:
                continue                              # Snap shows no Fridays
        except ValueError:
            pass
        d = _read_json(fp)
        if d and any(_in_market_hours(sc.get("hhmm", ""), fp.stem) for sc in d.get("scans") or []):
            payload, date = d, str(d.get("date") or fp.stem)
            break
    key, found = _k(pick), None
    scans = [sc for sc in (payload or {}).get("scans") or [] if _in_market_hours(sc.get("hhmm", ""), date)]
    for sc in sorted(scans, key=lambda s: s.get("hhmm", "")):
        for p in sc.get("picks") or []:
            if p.get("net_credit") is not None and _k(p) == key:
                found = (float(p["net_credit"]), sc.get("hhmm", ""))
    bd = _live_board() or {}
    bts = str(bd.get("snapshot_ts") or "")
    if bts[:10] == date:
        for r in bd.get("ticker") or []:
            if r.get("net_credit") is not None and _k(r) == key:
                found = (float(r["net_credit"]), bts[11:16].replace(":", ""))
    return found


def _source_time_from_frozen(payload: dict, pick: dict) -> str | None:
    if pick.get("freeze_added_at"):
        return str(pick["freeze_added_at"])
    frozen_at = payload.get("frozen_at")
    if isinstance(frozen_at, str) and frozen_at:
        return frozen_at.split("+", 1)[0]
    return None


def _find_snapshot_scan(date: str, hhmm: str, raw: bool = False, memo: dict | None = None) -> tuple[dict, dict] | tuple[None, None]:
    """memo: a caller's own dict; a day's file is then read once for all its scans (Actuals asked for the
    same day up to a dozen times a load). Only for callers that do not write into what comes back."""
    fp = Path(live_config.ROOT_DIR) / "intraday_picks" / f"{date}.json"
    if memo is None:
        payload = _read_json(fp, raw=raw)
    else:
        if (date, raw) not in memo:
            memo[(date, raw)] = _read_json(fp, raw=raw)
        payload = memo[(date, raw)]
    if payload is None:
        return None, None
    for scan in payload.get("scans", []):
        if str(scan.get("hhmm")) == str(hhmm):
            return payload, scan
    return payload, None


def _live_status(spread_type: str, spot, short_strike, long_strike):
    """WINNING / PARTIAL / LOSING from spot vs the strikes.

    Same rule the frozen-tracking path uses below: WINNING requires spot to
    clear the short strike by >= $0.01, and sitting right AT the strike is
    PARTIAL because that is where assignment risk lives. Extracted so the
    Snapshots and Actuals tabs can badge intraday picks the same way instead
    of showing every open pick as a flat "open".
    """
    try:
        # Badge the spot the page SHOWS: rows render spot rounded half-up to the
        # cent, and IBKR prints sub-penny lasts. BAC 55/54 displayed 55.01 on
        # 2026-09-29 while badged P off an unrounded last just under 55.01.
        spot = _round_half_up(float(spot), 2); ss = float(short_strike); ls = float(long_strike)
    except (TypeError, ValueError):
        return None
    # Symmetric $0.01 clearance at BOTH strikes. WINNING has always required
    # spot to clear the short by a cent; LOSING used to trigger at `spot <= ls`,
    # i.e. sitting exactly ON the long strike was badged a full LOSS. That
    # contradicts the pin terminology -- between/at the strikes is PINNED, never
    # max loss -- and it is the same assignment-risk argument that makes sitting
    # at the short strike PARTIAL. FCX 73/72 at spot 72.00 read "L" on
    # 2026-09-21 because of it.
    if spread_type == "bull_put":
        if spot >= ss + 0.01:
            return "WINNING"
        return "LOSING" if spot <= ls - 0.01 else "PARTIAL"
    if spot <= ss - 0.01:
        return "WINNING"
    return "LOSING" if spot >= ls + 0.01 else "PARTIAL"


# The quote fields a + stores on an actuals trade (see _overlay_stream). Re-reading a
# snapshot-sourced trade must not overwrite them with the scan's own quote.
_ACTUAL_SAVED_CREDIT_KEYS = ("net_credit", "quoted_credit", "credit_source", "combo_bid",
                             "combo_ask", "combo_credit_mid", "quote_ts", "max_loss", "credit_ratio", "entry_mark")


def _actuals_rows() -> list[dict]:
    store = _actuals_store()
    rows = []
    # Only the frozen days a row came from, and each snapshot day once (2026-11-19, page speed).
    _frozen_days = {str((t.get("source") or {}).get("date")) for t in store.get("trades") or []
                    if (t.get("source") or {}).get("kind") == "frozen"}
    _scan_memo: dict = {}
    history_by_date = {d.get("date"): d for d in _frozen_history(limit=500, only=_frozen_days)}
    # Debit site: the credit book's rows (structure not 'debit', the Sep-Oct history backfilled 2026-11-11)
    # read their frozen day and snapshot scan RAW, so the merge below keeps them credit spreads
    # settled at the credit P&L. Loaded once, only when such a row exists.
    _history_raw = None
    for item in store.get("trades") or []:
        source = item.get("source") or {}
        pick = _json_clone(item.get("pick") or {})
        _raw = IS_DEBIT_SITE and pick.get("structure") != "debit"
        if _raw and _history_raw is None:
            _history_raw = {d.get("date"): d for d in _frozen_history(limit=500, raw=True, only=_frozen_days)}
        source_label = item.get("source_label") or source.get("kind") or "source"
        source_time = item.get("source_time")
        outcome_row = None
        last_track = None
        last_marked = None

        if source.get("kind") == "frozen":
            day = (_history_raw if _raw else history_by_date).get(source.get("date"))
            idx = source.get("index")
            try:
                idx = int(idx)
            except (TypeError, ValueError):
                idx = -1
            # A restated day can reorder its picks (2026-10-01 re-run on the current canon,
            # user 2026-10-03), so when the stored position no longer holds this spread,
            # find the same spread elsewhere in the day.
            _day_picks = (day or {}).get("top_picks") or []
            if not (0 <= idx < len(_day_picks) and _pick_identity(_day_picks[idx]) == _pick_identity(pick)):
                idx = next((j for j, p in enumerate(_day_picks)
                            if _pick_identity(p) == _pick_identity(pick)), -1)
            if day and 0 <= idx < len(day.get("top_picks") or []):
                fresh = day["top_picks"][idx]
                if _pick_identity(fresh) == _pick_identity(pick):
                    # A + saved at the live quote (_pick_as_shown) keeps it, as the snapshot branch
                    # does; a scan-quoted save still follows a restated day's fresh credit.
                    _saved = ({k: pick[k] for k in _ACTUAL_SAVED_CREDIT_KEYS if pick.get(k) is not None}
                              if str(pick.get("credit_source") or "").startswith(("stream_mid", "scan_mid_"))
                              else {})
                    pick = {**pick, **_json_clone(fresh), **_saved}   # merge, see below
                    rbp = (day.get("outcome") or {}).get("results_by_pick") or []
                    if idx < len(rbp):
                        outcome_row = rbp[idx]
                    else:
                        outcome_row = ((day.get("outcome") or {}).get("results") or {}).get(pick.get("ticker"))
                    track_arr = (day.get("tracking") or {}).get(pick.get("ticker")) or []
                    last_track = track_arr[-1] if track_arr else None
                    for tr in reversed(track_arr):
                        if tr.get("current_mark") is not None:
                            last_marked = tr
                            break
            # The restated day no longer holds this spread at all (2026-10-01: AVGO 347.5/345
            # and INTC 121/120 were dropped, and both sat here as open after expiry). The
            # trade then carries its own settlement, written by snapshot_picks.settle.
            if outcome_row is None and idx < 0 and pick.get("pnl") is not None:
                outcome_row = {
                    "result": pick.get("outcome"),
                    "pnl_per_contract": pick.get("pnl"),
                    "underlying_price": pick.get("expiry_close"),
                }
                _mk_actual_settled(outcome_row, pick)

        elif source.get("kind") == "snapshot":
            payload, scan = _find_snapshot_scan(str(source.get("date")), str(source.get("hhmm")), raw=_raw, memo=_scan_memo)
            idx = source.get("index")
            try:
                idx = int(idx)
            except (TypeError, ValueError):
                idx = -1
            if scan and 0 <= idx < len(scan.get("picks") or []):
                fresh = scan["picks"][idx]
                if _pick_identity(fresh) == _pick_identity(pick):
                    # MERGE, do not replace. Re-reading the source picks up live
                    # marks and settled outcomes, but intraday_picks held a
                    # 14-field subset until 2026-09-03 — replacing wholesale
                    # discarded short_delta, IV and the quote fields that
                    # backfill_actuals_fields had restored to actuals.json, so
                    # the column rendered "-" no matter what the store said.
                    # Fresh values win; stored keys the source lacks survive.
                    # The credit stays what he saw when he pressed +, not the scan's: XOM
                    # 180/177.5 was saved at 1.27 (stream mid, 14:29) and displayed the
                    # 14:16 scan's 1.075 leg mid (user 2026-10-20). The scan refreshes
                    # marks and outcomes only.
                    _saved = {k: pick[k] for k in _ACTUAL_SAVED_CREDIT_KEYS if pick.get(k) is not None}
                    # The scan's own quote, kept beside the saved credit: a Snap + stores the BOOKED credit
                    # in quoted_credit (snap_booked), which left 'fills vs quoted' comparing 125 of 168
                    # fills with the model again (user 2026-11-16).
                    _scan_q = fresh.get("quoted_credit") or fresh.get("net_credit")
                    pick = {**pick, **_json_clone(fresh), **_saved}
                    pick["scan_quoted_credit"] = _scan_q
                    source_time = f"{str(scan.get('hhmm', ''))[:2]}:{str(scan.get('hhmm', ''))[2:]}"
            # Snapshot-sourced trades used to render a dash for spot, mark and
            # P&L: only the frozen branch above ever set last_track/last_marked/
            # outcome_row, so the template had nothing to show while the trade
            # was open. track_frozen now marks intraday picks too (pick["live"]),
            # and settled ones already carry outcome/pnl/expiry_close.
            live = pick.get("live") or {}
            if live:
                live.setdefault("live_status", _live_status(
                    pick.get("spread_type"), live.get("underlying_price"),
                    pick.get("short_strike"), pick.get("long_strike")))
                last_track = live
                if live.get("current_mark") is not None:
                    last_marked = live
            if pick.get("pnl") is not None:
                outcome_row = {
                    "result": pick.get("outcome"),
                    "pnl_per_contract": pick.get("pnl"),
                    "underlying_price": pick.get("expiry_close"),
                }
                _mk_actual_settled(outcome_row, pick)
            if not pick.get("fill_targets"):
                mid_c = float(pick.get("net_credit") or pick.get("entry_credit") or 0)
                width = float(pick.get("spread_width") or (mid_c + float(pick.get("max_loss") or 0)) or 0)
                entry_credit = float(pick.get("entry_credit") or (mid_c * 0.80))
                if width > 0:
                    pick["fill_targets"] = [{"credit": round(entry_credit, 4),
                                             "max_loss": round(width - entry_credit, 4)}]
                pick["suggested_qty"] = pick.get("suggested_qty") or 1

        elif source.get("kind") == "live":
            # Added from the live tab: the stored pick IS the ranked row. The mini's
            # tracker writes pick["live"] each scan and snapshot_picks.settle writes
            # outcome/pnl/expiry_close at expiry; upload_to_mya's field-aware merge
            # carries them to Mya (2026-09-15).
            live = pick.get("live") or {}
            if live:
                live.setdefault("live_status", _live_status(
                    pick.get("spread_type"), live.get("underlying_price"),
                    pick.get("short_strike"), pick.get("long_strike")))
                last_track = live
                if live.get("current_mark") is not None:
                    last_marked = live
            if pick.get("pnl") is not None:
                outcome_row = {
                    "result": pick.get("outcome"),
                    "pnl_per_contract": pick.get("pnl"),
                    "underlying_price": pick.get("expiry_close"),
                }
                _mk_actual_settled(outcome_row, pick)

        # Live overlay (2026-09-16): combo_stream.py also holds the open positions, so the
        # Actuals tab shows the same second-old spot and mark as the live tab instead of the
        # last scan's. The streamed mid is the book's cost to close; floor it at intrinsic
        # for the same reason the tracker does -- a vertical cannot be closed for less.
        # prefer_stream (2026-10-01): same mark as History for the same spread -- the live stream
        # quote when the stream holds it on a credible book, else the last scan's own-leg mark.
        # The two tabs showed MSFT 517.5/515 at -$5 and -$9 off two different marks.
        # quote_mark on the debit site (user 2026-11-03): the row's mark is the quote, not intrinsic.
        last_track, last_marked = _stream_overlay(
            pick, last_track, last_marked, outcome_row, prefer_stream=True,
            quote_mark=(_stores.site() == "debit"), ibkr_mark=IS_DEBIT_SITE)

        # Actuals display basis = the IBKR credit on the pick (combo last > combo mid >
        # leg mids, i.e. quoted_credit/net_credit), NOT the modelled 0.80x mid /
        # 1.08x model that History books at (user 2026-09-14: "should be mid credit or
        # last from ibkr"). The typed fill still shows beside it and drives P&L.
        # ...and 1x IBKR's mark at the + where the row kept one (user 2026-11-23: 'you should be showing
        # 1x times mark for the actuals not 1x times model. only use model when there is no mark' --
        # 'mark at time'): entry_mark, the same mark its target band and max debit are multiples of.
        _em = pick.get("entry_mark")
        _q = _em if _em is not None else pick.get("quoted_credit")
        if _q is None:
            _q = pick.get("net_credit")
        _w = pick.get("spread_width") or ((pick.get("net_credit") or 0) + (pick.get("max_loss") or 0))
        try:
            _q, _w = float(_q), float(_w)
            if _q > 0 and _w > _q:
                pick["fill_targets"] = [{"credit": round(_q, 4), "max_loss": round(_w - _q, 4)}]
                pick["fill_basis"] = "IBKR MARK" if _em is not None else "IBKR"
        except (TypeError, ValueError):
            pass

        # Both branches above replace `pick` with a fresh copy from its source
        # file, which would drop a fill the user typed in. Re-apply it last.
        if item.get("actual_credit") is not None:
            pick["actual_credit"] = item["actual_credit"]
            pick["actual_max_loss"] = item.get("actual_max_loss")
        _attach_targets(pick)
        # Contracts traded (user 2026-11-02: 'edit the quantity in actuals'): stored on the trade, shown in
        # the Qty cell, and the row P&L and card total scale by it. Default 1.
        try:
            pick["suggested_qty"] = max(1, int(item.get("qty") or pick.get("suggested_qty") or 1))
        except (TypeError, ValueError):
            pick["suggested_qty"] = 1

        rows.append({
            "id": item.get("id"),
            "date": source.get("date") or str(pick.get("entry_date") or "")[:10],
            "source_label": source_label,
            "source_time": source_time,
            "added_at": item.get("added_at"),
            "pick": pick,
            "outcome_row": outcome_row,
            "last_track": last_track,
            "last_marked": last_marked,
            # Closed on the site (user 2026-11-05: X -> "closed" greys the row and locks its P&L as is).
            "closed": item.get("closed") or None,
        })

    return sorted(rows, key=lambda r: (str(r.get("date") or ""), str(r.get("source_time") or ""), str(r.get("added_at") or "")), reverse=True)


def _enrich_pick(pick: dict, tracking_rows: list = None, credit_frac: float = 1.0) -> None:
    """Mutate pick in-place to add natural_net + fill_targets.

    natural_net = short_bid − long_ask. Sourced from the pick itself or, if
    absent, from the first tracking row with bid/ask.

    fill_targets[0] = primary limit-order credit basis. Canonical (2026-06-10):
    the combo mid itself (net_credit under raw-mid selection). Real fills run
    ~0.82×mid (n=5, 2026-05-28) but the displayed target matches the scoring
    basis so ratio/Kelly EV/credit columns are mutually consistent.
    Spread width is invariant; max_loss = spread_width − credit.
    """
    sb = pick.get("short_bid")
    la = pick.get("long_ask")
    if sb is None or la is None:
        for r in tracking_rows or []:
            sb = r.get("short_bid"); la = r.get("long_ask")
            if sb is not None and la is not None:
                break
    if sb is not None and la is not None:
        pick["natural_net"] = round(float(sb) - float(la), 4)

    mid_c = float(pick.get("net_credit") or 0)
    ml    = float(pick.get("max_loss") or 0)
    spread_w = mid_c + ml

    # Canonical 2026-06-10: display credit = combo mid. New-canon picks have
    # net_credit == mid already; OLD frozen picks (pre-2026-06-10) stored the
    # phantom LAST-clamped credit (e.g. 2.45 on a 2.50 width → max-loss 0.05,
    # ratio 49). When the freeze-time leg quotes are present, recompute the
    # honest mid from them; frozen files stay immutable, only display changes.
    sb_q = pick.get("short_bid"); sa_q = pick.get("short_ask")
    lb_q = pick.get("long_bid");  la_q = pick.get("long_ask")
    if pick.get("structure") == "debit" and mid_c > 0:
        # Debit row (gepo-debit-ticker): the legs on the row are the twin's, so the leg recompute
        # below (short mid - long mid) is a negative number that clamps to 0 -- 44 of 57 rows
        # showed debit = width, ratio 0.00 on 2026-11-02. net_credit is the twin's credit
        # equivalent, set by _debit_row; use it.
        base_mid = mid_c
        basis = "TWIN " + ("COMBO MID" if pick.get("combo_priced") else "LEG MID")
    elif pick.get("combo_priced") and mid_c > 0:
        # Take net_credit as the ranker set it. Do NOT re-derive from
        # combo_credit_mid: on a too-wide book the ranker deliberately prices
        # off the combo's LAST instead, and combo_credit_mid still holds the
        # useless wide-book midpoint. TMO Sep04 602.5/600 on 2026-09-01 15:38:
        # book -5.80/+1.90 (7.70 wide on a 2.50 spread), combo_credit_mid 1.95,
        # net_credit 0.93 from combo last — and 0.93 is IBKR's ticket price.
        # Preferred over the leg-mid recompute below because differencing two
        # leg mids inherits whatever junk sits on either leg (MO Sep04 70/69 at
        # 12:31 → 0.620 from a 50-lot 1.68 offer; IBKR's book mid was 0.485).
        base_mid = mid_c
        basis = "COMBO MID" if not pick.get("combo_too_wide") else "COMBO LAST"
    elif None not in (sb_q, sa_q, lb_q, la_q) and float(sa_q) > 0 and float(la_q) > 0:
        base_mid = max((float(sb_q) + float(sa_q)) / 2.0 - (float(lb_q) + float(la_q)) / 2.0, 0.0)
        basis = "MID"
    else:
        base_mid = mid_c
        basis = "MID (stored)"
    # credit_frac: 1.0 = selection view (live tab, raw mid); 0.80 = fill view
    # (history page) so displayed credit/max-loss bound the P&L, which is
    # computed from the 0.80×mid entry. actual_credit overrides in fill view.
    actual_c = pick.get("actual_credit")
    model_c = pick.get("model_credit")
    if credit_frac != 1.0 and actual_c is not None:
        c0 = round(float(actual_c), 4)
        basis = "ACTUAL"
    elif (credit_frac != 1.0 and (pick.get("fable") or pick.get("cw_fill") is not None) and float(pick.get("net_credit") or 0) > 0
          and str(getattr(__import__("config"), "FABLE_BOOK_BASIS", "model")) == "quoted"):
        # Fable pick: FABLE_FILL_FRAC x the quoted mid it was selected on (2026-09-30).
        import config as _cfg
        _ff = float(getattr(_cfg, "FABLE_FILL_FRAC", 0.951))
        c0 = round(float(pick.get("net_credit")) * _ff, 4)
        basis = f"{_ff:.2f}×MID"
    elif model_c is not None and float(model_c) > 0 and credit_frac != 1.0:
        # D_ent canon fill view (History / Actuals): book FILL_MULT x the smile-fit model credit
        # (measured on 19 real fills). The selection view (credit_frac 1.0, live tab) keeps the
        # IBKR quoted credit, which is what the live ranker selects on (user decision 2026-09-13).
        c0 = round(float(model_c) * credit_basis.MODEL_FILL_MULT, 4)
        basis = f"{credit_basis.MODEL_FILL_MULT:.2f}×MODEL"
    else:
        c0 = round(base_mid * credit_frac, 4)
        if credit_frac != 1.0:
            basis = f"{credit_frac:.2f}×{basis}"
    # Belt-and-suspenders: clamp credit basis to spread width regardless of path.
    c0 = min(c0, round(spread_w, 4))

    # The BOOKED basis, ignoring any typed fill (user 2026-10-02: on History the white max-loss and
    # ratio equalled the green ones, because a recorded fill replaced the booked credit above).
    # White = what the canon books (FILL_MULT x model); green = the real fill. P&L is unchanged.
    c_book = None
    if credit_frac != 1.0 and actual_c is not None:
        if model_c is not None and float(model_c) > 0:
            c_book = round(float(model_c) * credit_basis.MODEL_FILL_MULT, 4)
        elif base_mid > 0:
            c_book = round(base_mid * credit_frac, 4)
        if c_book is not None:
            c_book = min(c_book, round(spread_w, 4))
            pick["book_target"] = {"credit": c_book, "max_loss": round(spread_w - c_book, 4)}

    # Canonical display sizing 2026-06-05: qty=1 per pick (per-contract display).
    # Live trading qty stays at user's discretion; the displayed credit/risk/P&L
    # numbers are per-contract for clean reading.
    ml_after = round(spread_w - c0, 4)
    ml_dollar = ml_after * 100
    suggested_qty = 1

    pick["fill_basis"] = basis
    pick["fill_targets"] = [
        {"credit": c0, "max_loss": ml_after},
    ]
    pick["suggested_qty"] = suggested_qty
    pick["suggested_capital"] = round(suggested_qty * ml_dollar, 2)
    _attach_targets(pick)


def _enrich_payload(payload: dict) -> None:
    """Attach fill_targets + day-level midmid totals to every pick on a
    /api/latest.json-style payload (frozen or live). For frozen payloads the
    natural_net comes from tracking row bid/ask; for live ranker output it
    comes from the pick's own bid/ask fields (written by ranker.py)."""
    tracking = payload.get("tracking") or {}
    for pick in payload.get("top_picks") or []:
        _enrich_pick(pick, tracking_rows=tracking.get(pick.get("ticker")) or [])
    for pick in payload.get("ticker") or []:
        _enrich_pick(pick, tracking_rows=tracking.get(pick.get("ticker")) or [])
    payload.update(_basket_totals(payload.get("top_picks") or []))
    payload["week_notice"] = trading_calendar.week_notice()
    payload["expiry_notice"] = _expiry_notice(payload.get("ticker"))


def _expiry_notice(rows) -> dict:
    """Expiry day(s) of the live table's rows, on the server's ET date."""
    today = datetime.fromisoformat(_server_now_et()).date()
    return trading_calendar.expiry_notice(
        [r.get("expiry_date") for r in rows or []], today)


def _basket_totals(picks: list) -> dict:
    """Sum credit + max_loss across picks at SUGGESTED_QTY (¹⁄₁₆ Kelly cap=5).
    Each pick contributes (credit × 100 × suggested_qty) and (max_loss × 100 × qty).
    Also sums actual fills if any pick has actual_credit. Returns dollar totals."""
    sum_c = sum_ml = 0.0
    sum_actual_c = sum_actual_ml = 0.0
    any_actual = False
    for p in picks or []:
        qty = max(1, int(p.get("suggested_qty") or 1))
        tgts = p.get("fill_targets") or []
        if tgts:
            sum_c  += float(tgts[0]["credit"]) * 100 * qty
            sum_ml += float(tgts[0]["max_loss"]) * 100 * qty
        else:
            sum_c  += float(p.get("net_credit") or 0) * 100 * qty
            sum_ml += float(p.get("max_loss") or 0) * 100 * qty
        actual_c = p.get("actual_credit")
        actual_ml = p.get("actual_max_loss")
        if actual_c is not None and actual_ml is not None:
            sum_actual_c += float(actual_c) * 100 * qty
            sum_actual_ml += float(actual_ml) * 100 * qty
            any_actual = True
        # Green line = the user's fills only (user 2026-10-03). Picks with no fill used to
        # add their model target here, so the green total read like a second model line.
    out = {
        "day_sum_credit":   round(sum_c, 2) if sum_c else None,
        "day_sum_max_loss": round(sum_ml, 2) if sum_ml else None,
        "day_decimal_odds": round(sum_c / sum_ml, 3) if sum_ml > 0 else None,
    }
    if any_actual:
        out["day_sum_credit_actual"]   = round(sum_actual_c, 2) if sum_actual_c else None
        out["day_sum_max_loss_actual"] = round(sum_actual_ml, 2) if sum_actual_ml else None
        out["day_decimal_odds_actual"] = round(sum_actual_c / sum_actual_ml, 3) if sum_actual_ml > 0 else None
    return out


def _actuals_marks() -> dict:
    """Marks written by live/mark_actuals.py, keyed by spread identity.

    Cached per request: the overlay runs once per row and this file is read for
    every one of them.
    """
    try:
        cached = getattr(g, "_actuals_marks", None)
    except RuntimeError:            # called outside a request (scripts, tests)
        return (_read_json(Path(live_config.RANKED_DIR) / _stores.marks_name()) or {}).get("marks") or {}
    if cached is None:
        blob = _read_json(Path(live_config.RANKED_DIR) / _stores.marks_name()) or {}
        cached = blob.get("marks") or {}
        g._actuals_marks = cached
    return cached


def _intrinsic_mark(spread_type, spot, short_strike, long_strike, width=None):
    """PURE INTRINSIC value of the spread at `spot` -- the only open-row mark (user 2026-10-07:
    "i want it to be just pure intrinsic pricing for the p&l from now on").

    bull put:  clamp(short - spot, 0, width)      bear call: clamp(spot - short, 0, width)

    So a row above its short strike (W) marks 0 and shows the full credit, a row through its long
    strike (L) marks the width and shows max loss, and a row between the strikes (P) is linear.
    The badge and the P&L are the same statement about spot and can never disagree. No quote,
    model or held mark feeds the P&L any more; the credit cell still shows the quote.
    """
    try:
        spot = _round_half_up(float(spot), 2); ks = float(short_strike); kl = float(long_strike)
    except (TypeError, ValueError):
        return None
    w = float(width) if width else abs(ks - kl)
    raw = (ks - spot) if spread_type == "bull_put" else (spot - ks)
    return round(min(max(raw, 0.0), w), 4)


def _apply_intrinsic(live: dict, pick: dict) -> None:
    """Set live's mark and unrealized P&L from the spot the row shows. In place."""
    if not isinstance(live, dict) or not live.get("underlying_price"):
        return
    try:
        ks, kl = float(pick["short_strike"]), float(pick["long_strike"])
    except (KeyError, TypeError, ValueError):
        return
    w = float(pick.get("spread_width") or abs(ks - kl))
    m = _intrinsic_mark(pick.get("spread_type"), live["underlying_price"], ks, kl, w)
    if m is None:
        return
    live["current_mark"] = m
    live["mark_basis"] = "intrinsic at spot"
    live["live_status"] = _live_status(pick.get("spread_type"), live["underlying_price"], ks, kl) or live.get("live_status")
    _ac = pick.get("actual_credit")
    _basis_credit = float(_ac) if _ac is not None else credit_basis.entry_credit(pick)
    if _basis_credit is not None:
        live["unrealized_pnl_per_contract"] = round((float(_basis_credit) - m) * 100, 2)


def _stream_state() -> dict:
    """combo_stream.json, read once per request: every row of a page is then priced off the same
    stream tick (Snap overlays ~300 rows), and the file is not re-read per row."""
    try:
        cached = getattr(g, "_stream_state", None)
        if cached is None:
            cached = _read_json(Path(live_config.RANKED_DIR) / "combo_stream.json") or {}
            g._stream_state = cached
        return cached
    except RuntimeError:          # outside a request
        return _read_json(Path(live_config.RANKED_DIR) / "combo_stream.json") or {}


def _in_session_ts(ts) -> bool:
    """True when a naive local timestamp falls inside that day's regular session
    (09:30 ET to the bell: 16:00, or 13:00 on an early-close day)."""
    return market_hours.in_session(ts)


def _stream_overlay(pick, last_track, last_marked, outcome_row, prefer_stream=False,
                    quote_mark=None, ibkr_mark=False):
    """Live spot + mark for ONE open pick, straight off combo_stream.

    quote_mark: the mark is the live quote, never floored to intrinsic. None = the debit
    site (2026-11-09, user: 'Snap quote actuals they're all different'): only the Actuals
    caller passed it, so the Snap tab marked NVDA 180/177.5 at intrinsic 1.27 beside its own
    live quote of 1.20 and Actuals showed a third number.

    Extracted 2026-09-21 so History and Actuals cannot diverge again. They
    had three different answers for the same spread in one afternoon: the
    assignment-risk cron payload, the per-scan tracker file, and the stream.
    XOM 160/157.5 marked 1.3667 on Actuals (recomputed at the live spot) and
    1.2002 on History (the 15:46 tracker sample) at the same moment.

    Returns (last_track, last_marked) -- unchanged when there is nothing to
    overlay, so callers can assign unconditionally.
    """
    # ibkr_mark (user 2026-11-12: "Use it for actuals ya"): the Actuals caller marks off IBKR's own
    # mark price on the legs (combo_stream "ibkr_mark", tick 221), the value the app and the statement
    # carry the position at, instead of the bag quote; the quote stays in the tooltip and the gate.
    if quote_mark is None:
        quote_mark = (_stores.site() == "debit")
    _out_track, _out_marked = last_track, last_marked
    try:
        _st = _stream_state()
        _q = (_st.get("quotes") or {}).get(_stores.qkey(pick))
        _sp = (_st.get("spots") or {}).get(pick.get("ticker"))
        # Also enter on a mark_actuals mark alone (2026-10-01): a position the stream is not holding
        # (26-spread cap; picks go first) has no streamed quote or spot, and the row showed "open -- --"
        # even though mark_actuals had priced its legs at the last scan (GOOGL 340/337.5, MCD 09-30).
        _am0 = (_actuals_marks() or {}).get(
            f"{pick.get('ticker')}|{pick.get('spread_type')}"
            f"|{float(pick.get('short_strike')):g}|{float(pick.get('long_strike')):g}"
            f"|{str(pick.get('expiry_date'))[:10]}")
        # Last in-session stream quote for this spread (combo_stream "last"); see the hold below.
        _lq = (_st.get("last") or {}).get(_stores.qkey(pick))
        if outcome_row is None and (_q or _sp or _am0 or _lq):
            ks, kl = float(pick["short_strike"]), float(pick["long_strike"])
            w = float(pick.get("spread_width") or abs(ks - kl))
            live = dict(last_track or {})
            if _sp:
                live["underlying_price"] = _sp
                live["live_status"] = _live_status(pick.get("spread_type"), _sp, ks, kl)
                intr = (max(0.0, ks - _sp) - max(0.0, kl - _sp)) if pick["spread_type"] == "bull_put" \
                       else (max(0.0, _sp - ks) - max(0.0, _sp - kl))
                intr = min(max(0.0, intr), w)
                # Only treat intrinsic as a floor when the LONG leg is also
                # comfortably ITM (>1% of spot). With spot between the strikes
                # intrinsic IS the width, so flooring there forces max loss on a
                # position that still has time value (ADI 2026-09-17).
                long_itm_by = (kl - _sp) if pick["spread_type"] == "bull_put" else (_sp - kl)
                # ALWAYS floor at intrinsic. A vertical cannot trade below it --
                # that is an arbitrage, not a price. On 2026-09-24 the streamed
                # mids had AAPL 342.5/340 at 1.80 against an intrinsic of 2.50
                # (spot 337.90) and IBM at 1.30 against 2.50, and CSCO showed a
                # POSITIVE P&L on a position that is deep in the money.
                #
                # This floor was removed on 2026-09-23 because AAPL then looked
                # wrong against IBKR's -39. That comparison was invalid: the
                # IBKR column is DAILY P&L, not P&L since entry. Restored.
                deep = True
            else:
                intr = 0.0; deep = False
            # MARK_BASIS (user, 2026-09-24): "do it black scholes". The combo
            # book is skipped entirely and every open mark is modelled, so one
            # method prices the whole tab instead of some rows off a quote and
            # some off a model. Flip back by setting this to "quote".
            # live/mark_actuals.py prices each open position off ITS OWN legs
            # every scan, so a strike that has left the scan band is still
            # quoted. Prefer it over everything else.
            _am = (_actuals_marks() or {}).get(
                f"{pick.get('ticker')}|{pick.get('spread_type')}"
                f"|{float(pick.get('short_strike')):g}|{float(pick.get('long_strike')):g}"
                f"|{str(pick.get('expiry_date'))[:10]}")
            # Order (user, 2026-09-24): the STREAM first -- it is a second old
            # and the page refreshes every 5s -- then mark_actuals, which prices
            # the position's own legs but only once per scan. The stream is the
            # better number whenever it has the spread; mark_actuals exists for
            # the strikes that have left the scan band, where the stream has
            # nothing and the old code fell through to intrinsic (= max loss).
            # ONE method for every row: the spread's own leg mids,
            # short_mid - long_mid, from live/mark_actuals.py.
            #
            # Every previous version priced each row by whatever source happened
            # to exist for it -- combo last, combo mid, Black-Scholes, intrinsic
            # -- so a row changed method as quotes appeared and vanished and the
            # total jumped between refreshes. That instability was the bug, not
            # any one source.
            #
            # Leg mids are the standard mark for a vertical, they are what a
            # broker values the position from, and mark_actuals fetches the legs
            # directly regardless of the scan band, so they are ALWAYS there --
            # which is what was missing when leg pricing was tried before.
            # Measured 2026-09-24 against IBKR unrealized +42 on a $1,186 book:
            # leg mids +65, combo last +108. BS is the only fallback, for a leg
            # with no book at all.
            _px = _basis = None
            # History and Actuals (user 2026-10-01): show the LIVE quote. When the stream holds this
            # spread, its mid is the mark and the quoted credit; otherwise the last scan's own-leg mark.
            _live_mid = None; _gate_book_ok = False; _wide = False
            if prefer_stream and _q and _q.get("mid") is not None:
                try:
                    import config as _cfg
                    # The quote GATE below follows config.QUOTE_MAX_BOOK_W (None = no book check,
                    # user 2026-10-01).
                    _mbw = getattr(_cfg, "QUOTE_MAX_BOOK_W", None)
                    _bw = abs(float(_q["ask"]) - float(_q["bid"]))
                    _gate_book_ok = _mbw is None or _bw <= float(_mbw) * w
                    # ONE quote per row, and only a CREDIBLE one (2026-10-07). A book wider than the
                    # spread itself has no meaningful midpoint, so it prices NOTHING on the row: not
                    # the credit cell, not the mark, not the shade. On 2026-10-06 the mark was let
                    # through on any width, and FCX 74/73 (spot 71.28, 1.72 under the long strike,
                    # leg book -2.79/+1.93 on a 1.00 spread) marked 0.43 and showed +$7 on an L badge.
                    # A wide-book row is marked by the model at the live spot; its credit cell and
                    # shade still use the stream quote (see below).
                    _wide = _bw > 1.0 * w + 1e-9
                    if not _wide:
                        _live_mid = float(_q["mid"])
                    elif IS_DEBIT_SITE:
                        # Debit site (user 2026-11-06, BA 177.5/175 and GM 90/89 at the open: 'the site
                        # shouldn't fall to the model, use the leg mids'): a book wider than the spread
                        # still marks off the stream's own-leg mids (short_mid - long_mid, credit scale,
                        # what IBKR values the legs at), not the model at own-leg IV, which printed the
                        # full width (2.50 / 1.00) against IBKR's 2.35 / 0.77.
                        _live_mid = float(_q["mid"])
                except (TypeError, ValueError, KeyError):
                    _live_mid = None
            # Quote gate on the live quote, same rule as the live tab: quote >= model at the 2dp shown
            # (a tie clears). Set whenever the stream holds this spread, at any book width.
            if prefer_stream and _q and _q.get("mid") is not None:
                try:
                    _wa = (pick.get("credit_targets") or {}).get("walkaway_credit")
                    if _wa is None and pick.get("model_credit"):
                        _wa = math.floor(float(pick["model_credit"]) * 100 + 0.5 + 1e-9) / 100
                    if _wa is not None:
                        live["gate_ok"] = bool(_gate_book_ok and _gate_clears(pick, _q["mid"], _wa))
                except (TypeError, ValueError):
                    pass
            # The CREDIT CELL shows the stream quote at any width (user 2026-10-07: "still put the quote
            # i dont care about the width"), and the shade is judged on that same number. Only the
            # MARK stays off a wide book -- that is what put +$7 on FCX's L badge -- so a wide-book
            # row is quoted live and marked by the model.
            if _wide:
                try:
                    live["live_quote"] = round(float(_q["mid"]), 4); live["live_quote_ts"] = _q.get("ts")
                except (TypeError, ValueError):
                    pass
            if _live_mid is not None:
                _px, _basis = _live_mid, ("own leg mids (book wider than the spread)" if _wide else "live quote")
                live["live_quote"] = round(_live_mid, 4); live["live_quote_ts"] = _q.get("ts")
                _am = {"ts": _q.get("ts")}
                if ibkr_mark and _q.get("ibkr_mark") is not None:
                    try:
                        _ibm = float(_q["ibkr_mark"])
                        _qd = (w - _live_mid) if pick.get("structure") == "debit" else _live_mid
                        _px, _basis = _ibm, f"IBKR mark (legs); quote {_qd:.2f}"
                    except (TypeError, ValueError):
                        pass
            elif _am and not (_lq and _lq.get("mid") is not None
                              and not _in_session_ts(_am.get("ts"))):
                # A mark_actuals mark taken OUTSIDE the session (the 16:00 scan marks at 16:01, the
                # leg books have decayed) loses to the held last in-session quote below (2026-11-09:
                # NVDA 180/177.5 showed 2.43 / +$236 at 16:15 off own leg mids 16:01, credit 0.075,
                # against a 15:59 quote of 0.98).
                # Wide book: the scan's own-leg mid came off the same wide legs, so the model goes
                # first -- repriced at the LIVE spot from the scan's own-leg IVs, so the mark and
                # the badge beside it are the same moment.
                if _wide and _sp and _am.get("iv_short"):
                    try:
                        from live.bs_pricing import bs_spread_debit
                        _px = float(bs_spread_debit(
                            spot=_sp, short_strike=ks, long_strike=kl,
                            short_iv=float(_am["iv_short"]),
                            long_iv=float(_am.get("iv_long") or _am["iv_short"]),
                            dte_days=(int(_am["dte"]) if _am.get("dte") is not None else max(
                                (ddate.fromisoformat(str(pick["expiry_date"])[:10]) - ddate.today()).days, 0)),
                            spread_type=pick["spread_type"]))
                        _basis = "model at own-leg IV, live spot (book wider than the spread)"
                    except Exception:
                        _px = None
                if _px is None:
                    for _k, _b in ((("mark_bs", "BS at own-leg IV (wide book)"), ("mark_legs", "own leg mids"))
                                   if _wide else
                                   (("mark_legs", "own leg mids"), ("mark_bs", "BS at own-leg IV (no book)"))):
                        if _am.get(_k) is not None:
                            _px, _basis = float(_am[_k]), _b
                            break
            # AFTER HOURS (user 2026-11-10: "mark to change to intrinsic after market when no options
            # quotes are available"): outside 09:30-16:00 ET no option quotes exist, so the mark is
            # intrinsic at the spot the row shows (the spot streams to 18:00, then its last value).
            # Beats a mark_actuals mark taken at 16:01 and the held last in-session quote below.
            # A market holiday is off hours all day (user 2026-11-26, Thanksgiving: "It's after hours show
            # the intrinsic marks and real spots"): in_session is false, so the rule below applies. The
            # IBKR-leg-mark holiday branch tried the same morning was rejected.
            if not _in_session_ts(_server_now_et()):
                _now_et = _server_now_et()
                _exp_d = str(pick.get("expiry_date"))[:10]
                # Before the open ON expiry day the plain after-hours rule below applies (user 2026-11-13:
                # the pre-market page marked AXP 320/317.5 at intrinsic on the 15:59:59 tick, 0.63, beside
                # a streamed spot of 319.47); the freeze is for after the close.
                if _exp_d < _now_et[:10] or (_exp_d == _now_et[:10] and _now_et[11:16] >= market_hours.close_hhmm(_now_et)):
                    # Expiry day (user 2026-11-10: "not friday ... make sure they settle 4pm friday"):
                    # the mark freezes at intrinsic on the last in-session spot, not the after-hours
                    # tick; the settler then writes the official close.
                    _lt_in = _in_session_ts((last_track or {}).get("ts"))
                    _spot_ah = ((_lq or {}).get("spot")
                                or ((last_track or {}).get("underlying_price") if _lt_in else None)
                                or live.get("underlying_price"))      # nothing in-session known: the spot shown
                    _basis_ah = "intrinsic at the 16:00 close (expiry day, awaiting settlement)"
                    _ts_ah = (_lq or {}).get("ts") or (last_track or {}).get("ts")
                else:
                    _spot_ah = live.get("underlying_price") or (last_track or {}).get("underlying_price")
                    _basis_ah = "intrinsic at spot (after hours, no option quotes)"
                    _ts_ah = _now_et
                _m_ah = _intrinsic_mark(pick.get("spread_type"), _spot_ah, ks, kl, w) if _spot_ah else None
                if _m_ah is not None:
                    _px, _basis = float(_m_ah), _basis_ah
                    _am = {"ts": _ts_ah}
                    live["underlying_price"] = float(_spot_ah)
                    live["live_status"] = _live_status(pick.get("spread_type"), float(_spot_ah), ks, kl) or live.get("live_status")
            # HOLD the last live quote (user 2026-10-06) when nothing is quoting the spread now and the
            # last scan priced neither leg -- after the close, mostly. It used to fall to a model
            # floored at intrinsic, which is the full width once spot is under both strikes: TMO
            # 662.5/660 showed 2.50 / -$103 on a Tuesday night with three days to run.
            try:        # a held quote must have come off a credible book too (seeded rows carry none)
                _lq_ok = bool(_lq) and (_lq.get("bid") is None or _lq.get("ask") is None
                                        or abs(float(_lq["ask"]) - float(_lq["bid"])) <= 1.0 * w + 1e-9)
            except (TypeError, ValueError):
                _lq_ok = False
            # ...and only while it is the NEWEST thing known about the spread. Once a later scan has
            # tracked it, that wins: GS 902.5/900 sat on the 15:59 hold (spot 897.81, +$29) at 10:01
            # the next morning with the stock at 870.65.
            _lt_ts = str((last_track or {}).get("ts") or "")
            # ...a later tracker sample taken outside the session does not count as newer (same rule).
            _lq_new = bool(_lq) and (str(_lq.get("ts") or "") >= _lt_ts or not _in_session_ts(_lt_ts))
            if _px is None and prefer_stream and _lq_ok and _lq_new and not _q and _lq.get("mid") is not None:
                try:
                    # Hold the last in-session LEG mids when the stream recorded them (user 2026-11-09):
                    # the last complex-book tick can be a blown-out book (NVDA 180/177.5 0.65/1.30 at
                    # 15:59:59, legs 1.175), and IBKR values the position at the leg mids.
                    if _lq.get("legs_mid") is not None:
                        _px, _basis = float(_lq["legs_mid"]), f"last in-session leg mids {str(_lq.get('ts'))[11:16]} (held)"
                    else:
                        _px, _basis = float(_lq["mid"]), f"last live quote {str(_lq.get('ts'))[11:16]} (held)"
                    _am = {"ts": _lq.get("ts")}
                    # A held mark keeps the spot it was quoted at. The spot feed runs on after the
                    # bell, so a held mark beside a later spot is two moments on one row: AVGO
                    # 380/377.5 on 2026-10-07 pre-open badged L off 375.91 (after-hours) next to a
                    # +$15 P&L off a 15:46 mark taken at 378.12.
                    if _lq.get("spot"):
                        live["underlying_price"] = float(_lq["spot"])
                        live["live_status"] = _live_status(pick.get("spread_type"), float(_lq["spot"]), ks, kl)
                except (TypeError, ValueError):
                    _px = None
            if _px is not None:
                # Debit site (user 2026-11-11: 'pct on actuals [should] go above 100 and below 0'): the
                # quote is the mark as quoted, not clamped to [0, width], so a bag mid outside the
                # width prints a pct past 100% or under 0% and a P&L to match. Credit site unchanged.
                live["current_mark"] = round(_px, 4) if IS_DEBIT_SITE else round(min(max(_px, 0.0), w), 4)
                live["mark_basis"] = _basis
                live["ts"] = _am.get("ts")
            elif last_track and last_track.get("current_mark") is not None:
                # No fresh mark for this spread. KEEP the last good one rather
                # than falling through to the stale-IV path below, which prices
                # deep-ITM spreads at max loss.
                live["current_mark"] = last_track["current_mark"]
                live["mark_basis"] = f"{last_track.get('mark_basis') or 'mark'} (held)"
                live["ts"] = last_track.get("ts")
                # Same rule as the held live quote above: the mark's own spot, not a later one.
                if last_track.get("underlying_price"):
                    live["underlying_price"] = last_track["underlying_price"]
                    live["live_status"] = _live_status(pick.get("spread_type"), last_track["underlying_price"], ks, kl)
            elif _am and _am.get("mark") is not None:
                # Same arbitrage bound as the stream branch: never below
                # intrinsic, never above the width. FCX 73/72 at spot 71.53 came
                # back 0.6588 from its own-leg BS against an intrinsic of 1.00.
                live["current_mark"] = round(
                    min(max(float(_am["mark"]), intr, 0.0), w), 4)
                live["mark_basis"] = f"{_am.get('basis') or 'mark_actuals'} (last scan)"
                live["ts"] = _am.get("ts")
            elif _sp:
                # No complex-order book for this spread (common once a position
                # runs ITM -- the scanner stops fetching those strikes and the
                # combo stops quoting). Mark it with Black-Scholes off the stored
                # leg IVs at the live spot rather than at intrinsic: with spot
                # between the strikes, intrinsic IS the width, so that printed max
                # loss on a position with a day still to run (ADI 2026-09-17,
                # -$106 shown against a true ~-$1).
                # One implementation for both tabs (2026-09-17): History marks with
                # track_frozen._track_pick off TODAY's snapshot IVs; Actuals used to
                # mark off the IVs stored at entry, so the same option showed two
                # values -- ABT 102/103 read 0.610 on History and 0.395 here, which
                # flipped the sign of the P&L. Use _track_pick, falling back to the
                # stored IVs only when the strikes are not in today's snapshot.
                _bs = None; _basis = None
                try:
                    _row = _track_from_snapshot(pick)
                    if _row and _row.get("current_mark") is not None:
                        _bs = float(_row["current_mark"])
                        _basis = f"{_row.get('mark_basis', 'BS')} (same as History)"
                except Exception as _e:
                    print(f"[actuals] snapshot mark failed {pick.get('ticker')}: {_e}", flush=True)
                if _bs is None:
                    try:
                        from live.bs_pricing import bs_spread_debit
                        _ivs = pick.get("iv_fit_short") or pick.get("IV")
                        _ivl = pick.get("iv_fit_long") or pick.get("long_IV") or _ivs
                        _dte = max((ddate.fromisoformat(str(pick["expiry_date"])[:10]) - ddate.today()).days, 0)
                        if _ivs:
                            _bs = bs_spread_debit(spot=_sp, short_strike=ks, long_strike=kl,
                                                  short_iv=float(_ivs), long_iv=float(_ivl),
                                                  dte_days=_dte, spread_type=pick["spread_type"])
                            _basis = f"BS at stored IV, {_dte}d (no combo quote)"
                    except Exception:
                        _bs = None
                if _bs is not None:
                    live["current_mark"] = round(min(max(_bs, intr) if deep else _bs, w), 4)
                    live["mark_basis"] = (_basis or "BS (no combo quote)")
                else:
                    live["current_mark"] = round(intr, 4)
                    live["mark_basis"] = "intrinsic (no combo quote, no IV)"
                live["ts"] = _st.get("ts")
            # Recompute the P&L whenever the mark moved. Guarding this on
            # actual_credit left History -- whose picks carry no fill -- showing a
            # REFRESHED mark beside a STALE P&L off the previous mark: CSCO
            # 111/110 on 2026-09-22 rendered mark $1.00 (correct, both legs deep
            # ITM at 108.41) next to -$9, which was the figure for the old 0.5678
            # mark. The true number was -$52.
            # No fill -> book the canon credit, the basis History displays.
            _ac = pick.get("actual_credit")
            _basis_credit = float(_ac) if _ac is not None else credit_basis.entry_credit(pick)
            if live.get("current_mark") is not None and _basis_credit is not None:
                live["unrealized_pnl_per_contract"] = round(
                    (float(_basis_credit) - live["current_mark"]) * 100, 2)
            # PURE INTRINSIC (user 2026-10-07) overrides the mark chosen above and its P&L.
            # quote_mark=True (the debit site's Actuals, user 2026-11-03) keeps the quote chosen above.
            if not quote_mark:
                _apply_intrinsic(live, pick)
            # The streamed spot is the row's spot WHENEVER the stream has one (user 2026-11-11: "No more 930 to
            # 1800 rule. If the stream is open the live spots"): pre-market, in session and after the bell alike,
            # and status/pin badge off it, even beside a held 15:59 mark. (History: 18:00 on 2026-11-06, 19:00,
            # 18:00 again 2026-11-10; the held-spot rule of 2026-10-07 now applies only when nothing streams.)
            if _sp:
                live["underlying_price"] = _sp
                live["live_status"] = _live_status(pick.get("spread_type"), _sp, ks, kl)
            _out_track = live
            if live.get("current_mark") is not None:
                _out_marked = live
        elif outcome_row is None and isinstance(last_track, dict) and last_track.get("underlying_price"):
            # Nothing live for this spread: still intrinsic, at the last spot the tracker stored.
            live = dict(last_track)
            if not quote_mark:
                _apply_intrinsic(live, pick)
            _out_track = _out_marked = live
    except (TypeError, ValueError, KeyError):
        pass
    return _out_track, _out_marked


def _mk_actual_settled(outcome_row: dict, pick: dict) -> None:
    """Settle a closed row against the USER'S fill, not the canon credit.

    The stored `pnl` on a snapshot/frozen pick is the modelled result at the
    canon entry credit. When the user recorded a real fill the table must show
    what THEY made: MA 570/567.5 settled PARTIAL at 569.19 and showed 29.50
    (canon credit 1.40) against 17.00 on the user's 1.15 fill.

    settle_pnl, so the canon partial-WIN haircut applies exactly once.
    """
    ac = pick.get("actual_credit")
    spot = outcome_row.get("underlying_price")
    if ac is None or spot is None or not pick.get("spread_type"):
        return
    try:
        ss, ls = float(pick["short_strike"]), float(pick["long_strike"])
        aml = pick.get("actual_max_loss")
        aml = float(aml) if aml is not None else abs(ss - ls) - float(ac)
        pps = spreads.settle_pnl(float(spot), ss, ls, float(ac), aml,
                                 pick["spread_type"])
    except (KeyError, TypeError, ValueError):
        return
    outcome_row["actual_pnl_per_contract"] = round(float(pps) * 100, 2)


def _frozen_history(limit: int = 60, raw: bool = False, only=None) -> list[dict]:
    """only: a set of YYYY-MM-DD; days outside it are not read (Actuals needs the handful of days its
    rows came from, not all of them). Each day is annotated on its own, so the days returned are the same."""
    base = Path(live_config.FROZEN_DIR)
    if not base.exists():
        return []
    out = []
    for fp in sorted(base.glob("*.json"), reverse=True)[:limit]:
        if only is not None and fp.stem not in only:
            continue
        # Skip Friday-entry frozen files (DTE=7 to next-Friday is zero-edge
        # per daily backtest). Filtering at the history level keeps any
        # existing Friday JSON on disk for archival but hides it from UI.
        try:
            dow = datetime.strptime(fp.stem, "%Y-%m-%d").weekday()
            if dow == 4:  # Friday
                continue
        except ValueError:
            pass
        payload = _read_json(fp, raw=raw)
        if payload and payload.get("_debit_empty"):
            continue                                  # debit site: no twins on this day
        if payload is None:
            continue
        payload["date"] = fp.stem
        try:
            payload["date_dow"] = datetime.strptime(fp.stem, "%Y-%m-%d").strftime("%a")
        except ValueError:
            payload["date_dow"] = None
        out.append(payload)

    # Annotate each entry with its per-DAY MTM total: sum of that day's
    # picks' P&Ls (realized if settled, otherwise unrealized from latest
    # tracking row). Picks with neither an outcome nor any tracking row
    # contribute None. If NO pick on the day has any data, the day total
    # is None (rendered as "—" rather than a misleading $0).
    def _pick_pnl(pick: dict, day: dict):
        tk = pick.get("ticker")
        outcome = day.get("outcome") or {}
        results = outcome.get("results") or {}
        if tk in results and results[tk].get("pnl_per_contract") is not None:
            return float(results[tk]["pnl_per_contract"])
        # Walk backwards through tracking history for the most recent row
        # that actually has unrealized P&L (some rows are spot-only when
        # the option leg drops out of the daily snapshot).
        tracking = day.get("tracking") or {}
        rows = tracking.get(tk) or []
        for r in reversed(rows):
            if r.get("unrealized_pnl_per_contract") is not None:
                return float(r["unrealized_pnl_per_contract"])
        return None

    for d in out:
        if d.get("mock"):
            d["day_total_pnl_per_contract"] = None
            d["last_updated_ts"] = None
            d["day_sum_credit"] = None
            d["day_sum_max_loss"] = None
            d["day_decimal_odds"] = None
            continue
        # Unrealized P&L MODEL (canonical 2026-06-02):
        #   entry_credit  = 0.85 × clamped freeze-time LAST  (locked at entry)
        #   close_debit   = 1.15 × clamped CURRENT LAST       (if we closed now)
        #   live_status   = WINNING/PARTIAL/LOSING based on spot vs strikes
        # Matches the "close everything at 1.15×LAST on Friday" backtest.
        # WINNING (currently OTM): close_debit is near zero → MTM ≈ +entry_credit.
        # PARTIAL/LOSING: close_debit reflects current intrinsic + 15% slip.
        def _clamp_pair(sl, ll, sb, sa, lb, la):
            sl_eff = float(sl); ll_eff = float(ll)
            if sb is not None and sa is not None:
                sl_eff = max(float(sb), min(sl_eff, float(sa)))
            if lb is not None and la is not None:
                ll_eff = max(float(lb), min(ll_eff, float(la)))
            return sl_eff, ll_eff

        tracking_map = d.get("tracking") or {}
        for pick in d.get("top_picks") or []:
            tk = pick.get("ticker")
            rows = tracking_map.get(tk) or []
            spot = None
            target_row = None
            for r in reversed(rows):
                sp = r.get("underlying_price")
                if sp is not None:
                    spot = float(sp)
                    target_row = r
                    break
            if target_row is None:
                continue
            try:
                ss = float(pick["short_strike"])
                ls = float(pick["long_strike"])
                stype = pick["spread_type"]
            except (KeyError, TypeError, ValueError):
                continue
            mid_c = float(pick.get("net_credit") or 0)
            mid_ml = float(pick.get("max_loss") or 0)
            spread_w = mid_c + mid_ml

            # Entry credit: actual_credit if recorded, else 0.80 × freeze-time
            # combo mid (canon 2026-06-10; real fills ran ~0.82×mid, n=5).
            # Quote-derived mid also fixes OLD frozen picks whose stored
            # net_credit is the phantom LAST-clamped credit.
            # One source of truth (live/credit_basis.py): actual fill, else FILL_MULT x model
            # credit (D_ent canon), else 0.80 x quote-derived mid for pre-canon picks.
            entry_credit = credit_basis.entry_credit(pick)

            # Close debit: TRUST the tracker's mark (canonical 2026-06-04: BS_theo).
            # If the latest tick has no current_mark (legs missing from snapshot —
            # typically because fetcher rolled to next-week expiry on expiry day),
            # compute INTRINSIC at CURRENT spot. Walking back to a stale tick with
            # leg data would use yesterday's spot and miss intra-day moves.
            # Intrinsic at CURRENT spot is a hard floor on what closing costs:
            # the tracker's mark can be hours stale (tick rides the scan cadence)
            # while the spot column is live, which showed green P&L on a pick
            # whose live spot implied max loss (QCOM 2026-06-10).
            if stype == "bull_put":
                short_intr = max(0.0, ss - spot)
                long_intr  = max(0.0, ls - spot)
            else:  # bear_call
                short_intr = max(0.0, spot - ss)
                long_intr  = max(0.0, spot - ls)
            intrinsic = min(max(0.0, short_intr - long_intr), spread_w)
            # The intrinsic floor applies ONLY when the LONG leg is also comfortably
            # ITM (>1% of spot). Third and last copy of the 2026-09-15 floor bug: with
            # spot between the strikes, intrinsic IS the width, so flooring there forces
            # max loss on a position that still has time value. ABT 102/103 with spot
            # 102.61 was held at 0.610 here while the tracker and Actuals both said
            # 0.526, which is what made History and Actuals disagree.
            long_itm_by = (ls - spot) if stype == "bull_put" else (spot - ls)
            deep_long = long_itm_by > 0.01 * spot if spot else False
            # PURE INTRINSIC (user 2026-10-07): the tracker's stored mark no longer feeds the P&L.
            close_debit = min(max(intrinsic, 0.0), spread_w)

            pps_per_share = entry_credit - close_debit
            target_row["unrealized_pnl_per_contract"] = round(pps_per_share * 100, 2)
            target_row["current_mark"] = round(close_debit, 4)

            # Live status: the one shared rule (_live_status), so History and
            # Actuals cannot badge the same spread differently. This block used
            # to carry its own copy that badged spot == long strike as LOSING.
            target_row["live_status"] = _live_status(stype, spot, ss, ls)
            # Assignment-risk flag (canonical 2026-06-05): set when today is the
            # pick's expiry day AND short leg is ITM (i.e., spot crossed short_strike
            # in the wrong direction). User must close to avoid weekend assignment.
            try:
                exp_d = datetime.fromisoformat(pick.get("expiry_date", "")).date()
            except (ValueError, TypeError):
                exp_d = None
            today_d = ddate.today()
            # Short ITM alone is NOT assignment risk. When the LONG leg is ITM
            # too the legs exercise against each other and settle to cash — no
            # shares are delivered. Only short-ITM-with-long-OTM, i.e. spot
            # inside the strikes, puts stock in the account. Without the second
            # test this lit up on 2026-09-04 for SBUX, AMGN and DE, all of which
            # were 0.2 to 43 points through their long strike and settling
            # cleanly, while HD was the one position actually pinned.
            short_itm = (stype == "bull_put" and spot < ss) or \
                        (stype == "bear_call" and spot > ss)
            long_otm = (stype == "bull_put" and spot > ls) or \
                       (stype == "bear_call" and spot < ls)
            target_row["assignment_risk"] = bool(
                exp_d == today_d and today_d.weekday() == 4
                and short_itm and long_otm
            )
        total = None
        latest_ts = None
        for pick in d.get("top_picks") or []:
            rows = tracking_map.get(pick.get("ticker")) or []
            # Enrich FIRST so suggested_qty is set before we scale P&L by it.
            # History = fill view: credit/max-loss at 0.80×mid (or actual_credit)
            # so the displayed max-loss bounds the displayed P&L.
            _enrich_pick(pick, tracking_rows=rows, credit_frac=0.80)
            qty = max(1, int(pick.get("suggested_qty") or 1))
            pnl = _pick_pnl(pick, d)
            if pnl is not None:
                total = (total or 0.0) + pnl * qty
            for r in rows:
                ts = r.get("ts")
                if ts and (latest_ts is None or ts > latest_ts):
                    latest_ts = ts
        # Settlement writes outcome.settled_at but doesn't append a tracking
        # row, so include it in the "updated" timestamp consideration.
        settled_at = (d.get("outcome") or {}).get("settled_at")
        if settled_at and (latest_ts is None or settled_at > latest_ts):
            latest_ts = settled_at
        d["day_total_pnl_per_contract"] = round(total, 2) if total is not None else None
        d["last_updated_ts"] = latest_ts
        d.update(_basket_totals(d.get("top_picks") or []))
    return out


# ── Routes ─────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template(
        "index.html",
        poll_seconds=live_config.WEBAPP_POLL_SECONDS,
    )


def _wagering(payload: dict | None) -> dict | None:
    """Wagering-style metrics from a backtest/OOT payload's trade list, per contract (qty=1):
    yield on risk, turnover, simple (non-compounding) annual return, the fill-vs-fair price
    edge (the closing-line-value analogue: fill = 1.08x smile-fit model credit by construction),
    and the outcome split with partials counted by their actual sign. Computed at render time
    so the shipped JSON is untouched."""
    if not payload or not payload.get("trades"):
        return None
    T = payload["trades"]; s = payload.get("summary", {})
    yrs = float(s.get("years") or 0) or None
    n = len(T)
    risk = [float(t["max_loss"]) * 100 for t in T]
    pnl1 = [float(t["pnl"]) / max(int(t.get("qty") or 1), 1) for t in T]
    wag = sum(risk); pnl = sum(pnl1)
    if wag <= 0:
        return None
    pos = sum(1 for t, v in zip(T, pnl1) if t.get("outcome") == "WIN" or (t.get("outcome") == "PARTIAL" and v > 0))
    out = {
        "n": n, "trades_per_year": round(n / yrs) if yrs else None,
        "mean_risk": round(wag / n, 0), "mean_pnl": round(pnl / n, 2),
        "yield": round(100 * pnl / wag, 2),
        "turnover": round(wag / yrs / 10000.0, 1) if yrs else None,
        "annual_simple": round(100 * pnl / yrs / 10000.0, 1) if yrs else None,
        "positive_pct": round(100 * pos / n, 1), "negative_pct": round(100 * (n - pos) / n, 1),
        "cw_median": None, "fill_model": None, "edge_per_contract": None, "edge_pct_risk": None, "realized_over_edge": None,
    }
    cw = sorted(float(t["credit"]) / (float(t["credit"]) + float(t["max_loss"])) for t in T if float(t["credit"]) + float(t["max_loss"]) > 0)
    if cw:
        out["cw_median"] = round(cw[len(cw) // 2], 3)
    # model_credit is present on the in-sample payload but was dropped from the OOT
    # trades (214a159), which left fill/fair, price edge and realized/edge blank on the
    # OOT tab. The book is booked at credit = model_credit x FILL_MULT by construction
    # (verified exact on the in-sample rows), so recover it when the field is absent.
    import ent_canon as _ec
    fm = []
    for t in T:
        try:
            c = float(t["credit"])
            m = float(t["model_credit"]) if t.get("model_credit") else c / _ec.FILL_MULT
        except (TypeError, ValueError, KeyError, ZeroDivisionError):
            continue
        if m > 0:
            fm.append((c, m))
    if fm:
        ratios = sorted(c / m for c, m in fm if m > 0)
        edge = [(c - m) * 100 - _ec.COMMISSION for c, m in fm]   # was a hardcoded 1.30
        out["fill_model"] = round(ratios[len(ratios) // 2], 3)
        out["edge_per_contract"] = round(sum(edge) / len(edge), 2)
        out["edge_pct_risk"] = round(100 * sum(edge) / wag, 2)
        out["realized_over_edge"] = round((pnl / n) / (sum(edge) / len(edge)), 2) if sum(edge) else None
    return out


# 2026-10-01 (user): 1/2 Kelly dropped from the chart and the selector -- too many lines. The payload
# still carries every halfk_* field and the halfk series, so restoring it is this one tuple.
# 2026-10-01 (user: "remove kelly from the backtest oot and plot"): flat arms only. The payloads still
# carry quarterk_* / halfk_* and qty_q4 / qty_h2, so restoring an arm is one tuple here.
_SIZE_ARMS = (("q1", "qty 1", "qty1", "#1D9E75"), ("q2", "qty 2", "strategy", "#378ADD"))
_SIZE_TEXT = {"q1": "qty=1 per pick", "q2": "qty=2 per pick",
              "q4": "\u00bc Kelly on the carry-adjusted stake, 1-5 contracts per pick"}


def _size_choice() -> str:
    """Sizing arm for Backtest/OOT/Plot: ?size= wins, else the cookie, else qty 1 (user 2026-10-01)."""
    keys = {a[0] for a in _SIZE_ARMS}
    v = (request.args.get("size") or request.cookies.get("gepo_size") or "q1").strip().lower()
    return v if v in keys else "q1"


def _size_view(payload: dict, arm: str) -> dict:
    """Present a Backtest/OOT/Plot payload at one sizing arm (user 2026-10-01).

    The builders book the week tables at qty 2 (pnl = 2 x pnl_per_contract, exactly) and carry the
    per-trade Kelly contracts (qty_q4 / qty_h2), so every arm is exact: per-trade pnl = contracts x
    pnl_per_contract, week pnl / credit / risk re-summed, the running bank rebuilt from the starting
    bankroll. The summary carries all four arms; `head` is the chosen one. The shipped JSON is untouched."""
    if not payload:
        return payload
    s = payload.get("summary") or {}
    trades = payload.get("trades") or []
    have_kelly = bool(trades) and all(("qty_q4" in t and "qty_h2" in t) for t in trades[:50])
    arms = [a for a in _SIZE_ARMS if f"{a[2]}_final" in s and (a[0] in ("q1", "q2") or have_kelly)]
    def _dd_dollar(series_key):
        # Deepest peak-to-trough fall in dollars on that arm's equity points (user 2026-11-13: the max
        # drawdown card carries the amount beside the percent).
        peak, dd = None, 0.0
        for p in payload.get("points") or []:
            v = p.get(series_key)
            if v is None:
                continue
            v = float(v); peak = v if peak is None else max(peak, v); dd = max(dd, peak - v)
        return round(dd, 2)
    if "qty1_final" not in s or not arms:
        # Legacy / euro payloads: one arm only, shown as booked.
        payload["head"] = {k: s.get(f"strategy_{k}") for k in ("final", "total_return", "cagr", "yield", "sharpe_dollar", "max_dd")}
        payload["head"]["max_dd_dollar"] = _dd_dollar("strategy")
        payload["arms"] = []; payload["arm"] = None; payload["arm_label"] = None
        return payload
    if arm not in {a[0] for a in arms}:
        arm = "q1"
    key, label, prefix, _c = next(a for a in arms if a[0] == arm)

    def _q(t):
        return {"q1": 1, "q2": 2, "q4": int(t.get("qty_q4") or 1), "h2": int(t.get("qty_h2") or 1)}[arm]

    def _one(t):
        base = max(int(t.get("_q0") or t.get("qty") or 1), 1)
        pc = float(t.get("pnl") or 0.0) / base
        q = _q(t)
        t["qty"] = q; t["pnl"] = round(q * pc, 2)

    for t in trades:
        _one(t)
    bank = float((payload.get("config") or {}).get("starting_bankroll") or 10000.0)
    for w in payload.get("weeks") or []:
        tr = w.get("trades") or []
        for t in tr:
            _one(t)
        w["pnl"] = round(sum(t["pnl"] for t in tr), 2)
        w["credit"] = round(sum(float(t.get("credit") or 0) * t["qty"] for t in tr) * 100, 2)
        w["risk"] = round(sum(float(t.get("max_loss") or 0) * t["qty"] for t in tr) * 100, 2)
        w["pre_bank"] = round(bank, 2)
        bank += w["pnl"]
        w["post_bank"] = round(bank, 2)
    if isinstance(payload.get("config"), dict):
        payload["config"]["sizing"] = _SIZE_TEXT[arm]
    payload["head"] = {k: s.get(f"{prefix}_{k}") for k in ("final", "total_return", "cagr", "yield", "sharpe_dollar", "max_dd")}
    payload["head"]["max_dd_dollar"] = _dd_dollar(prefix)
    def _fill(hx):   # the arm's own colour at low alpha, so the shaded area matches its line
        return "rgba(%d,%d,%d,0.10)" % tuple(int(hx[i:i + 2], 16) for i in (1, 3, 5))
    payload["arms"] = [{"key": a[0], "label": a[1], "prefix": a[2], "color": a[3], "fill": _fill(a[3]), "active": a[0] == arm,
                        "final": s.get(f"{a[2]}_final"), "yield": s.get(f"{a[2]}_yield"),
                        "sharpe": s.get(f"{a[2]}_sharpe_dollar"), "max_dd": s.get(f"{a[2]}_max_dd")} for a in arms]
    payload["arm"] = arm; payload["arm_label"] = label
    return payload


_SIZED_HTML: dict = {}


WEEK_CARDS_DEFAULT = 12   # week cards rendered by default on Backtest/OOT/Plot; charts are unaffected


def _sized_page(template: str, data_file: str, **ctx):
    """Render a Backtest/OOT/Plot page at the chosen sizing and remember the choice."""
    arm = _size_choice()
    # Week cards are capped (user 2026-10-06: make the pages load faster). Backtest rendered all 264
    # weeks -- 6,054 table rows, 6.9 MB -- on every open. The charts and the summary still cover
    # every week; only the week-by-week cards are limited.  ?weeks=N / ?weeks=all
    raw_weeks = (request.args.get("weeks") or "").strip().lower()
    if raw_weeks in ("all", "0"):
        week_limit = None
    else:
        try:
            week_limit = max(int(raw_weeks), 1)
        except ValueError:
            week_limit = WEEK_CARDS_DEFAULT
    # The page is a pure function of the payload file and the sizing arm, so the rendered HTML is
    # kept until the file changes (user 2026-10-01: tabs slow to open; Backtest is 6.9 MB).
    path = _data_path(data_file)
    try:
        st = path.stat(); key = (template, data_file, arm, week_limit, st.st_mtime_ns, st.st_size, repr(sorted(ctx.items())))
    except OSError:
        key = None
    html = _SIZED_HTML.get(key) if key else None
    if html is None:
        payload = _read_json(path)
        weeks_chart = []
        if payload:
            # Same two trade cards as the IBKR tab (user 2026-11-13): settled spreads by outcome (WIN past
            # the short strike, LOSS past the long, PARTIAL between) and by the sign of their P&L. Counts,
            # so the sizing arm does not change them.
            _tr = payload.get("trades") or []
            _done = [t for t in _tr if t.get("outcome") != "OPEN"]
            payload["tally"] = {
                "n_win": sum(t.get("outcome") == "WIN" for t in _done),
                "n_loss": sum(t.get("outcome") == "LOSS" for t in _done),
                "n_partial": sum(t.get("outcome") == "PARTIAL" for t in _done),
                "up_trades": sum((t.get("pnl") or 0) > 0 for t in _done),
                "down_trades": sum((t.get("pnl") or 0) < 0 for t in _done),
                "n_closed": len(_done), "n_open": len(_tr) - len(_done),
            }
            payload["wagering"] = _wagering(payload)
            payload = _size_view(payload, arm)
            # The charts read five fields per week; shipping whole weeks put every trade in the
            # page a second time as JSON (2 MB of inline script on Backtest).
            weeks_chart = [{k: w.get(k) for k in ("start", "pnl", "direction", "n_bull_put", "n_bear_call")}
                           for w in (payload.get("weeks") or [])]
        html = render_template(template, data=payload, week_limit=week_limit,
                               weeks_chart=weeks_chart, **ctx)
        if key:
            if len(_SIZED_HTML) >= 16:
                _SIZED_HTML.clear()
            _SIZED_HTML[key] = html
    resp = make_response(html)
    if request.args.get("size"):
        resp.set_cookie("gepo_size", arm, max_age=180 * 24 * 3600, samesite="Lax")
    return resp


@app.route("/backtest")
def backtest():
    """Backtest tab: the vendor 2021-25 book (live/data/backtest_equity.json), at the chosen sizing."""
    return _sized_page("backtest.html", "backtest_equity.json")


@app.route("/oot")
def oot():
    """2026 out-of-time book (live/data/oot_equity.json), at the chosen sizing."""
    return _sized_page("oot.html", "oot_equity.json")


@app.route("/plot")
def plot():
    """History as today's canon would have picked it (user 2026-10-17): every archived snapshot day
    re-ranked with the current code on History's schedule and logic -- 15:15 freeze, 15:30 and 15:45
    top-ups by what he held in Actuals, combo quote first (else leg mids) -- booked at 1.00 x model. Payload written by
    research/fable_canon_2026_09_30/build_payload_canon_history.py to live/data/ibkr_replay_equity.json."""
    return _sized_page("oot.html", "ibkr_replay_equity.json", page_title="GEPO canon history",
                       page_heading="GEPO History, Current Canon", page_prefix="IBKR snapshots, current canon",
                       hide_fill_sens=True)


@app.route("/ibkr")
def ibkr():
    """The account's real results from IBKR daily Activity Statements, laid out like Plot (user
    2026-10-23): NAV equity curve vs SPY, weekly P&L and every spread by week. Payload written by
    live/build_ibkr_payload.py to live/data/ibkr_actual_equity.json. Booked as traded, so no
    sizing toggle and no wagering block (its per-$10k normalisation is the model books')."""
    raw_weeks = (request.args.get("weeks") or "").strip().lower()
    try:
        week_limit = None if raw_weeks in ("all", "0") else max(int(raw_weeks or WEEK_CARDS_DEFAULT), 1)
    except ValueError:
        week_limit = WEEK_CARDS_DEFAULT
    payload = _read_json(_data_path(_stores.IBKR[_stores.site()]))
    weeks_chart = [{k: w.get(k) for k in ("start", "pnl", "direction", "n_bull_put", "n_bear_call")}
                   for w in ((payload or {}).get("weeks") or [])]
    return render_template("ibkr.html", data=payload, week_limit=week_limit, weeks_chart=weeks_chart)


def _cal_months(points):
    """Month grids for the Cal tab from the IBKR payload's NAV points: one dict per month, newest first.
    A day's figure is that close's NAV less the previous close's; Saturday carries the NAV so far."""
    import calendar as _calendar
    pts = [(ddate.fromisoformat(p["date"]), float(p["strategy"]), bool(p.get("tentative")))
           for p in (points or []) if p.get("strategy") is not None]
    if len(pts) < 2:
        return []
    by_month = {}
    for (d0, v0, _), (d1, v1, tent) in zip(pts, pts[1:]):
        m = by_month.setdefault((d1.year, d1.month), {"start": v0, "start_day": d0, "days": {}})
        m["days"][d1.day] = (round(v1 - v0, 2), tent)
        m["end"], m["end_day"], m["end_tentative"] = v1, d1, tent
    last_day = pts[-1][0]
    out = []
    for (y, mo), m in sorted(by_month.items(), reverse=True):
        lead = (ddate(y, mo, 1).weekday() + 1) % 7                 # Sunday-first column of the 1st
        ndays = _calendar.monthrange(y, mo)[1]
        nav, cells = m["start"], []
        for i in range(-lead, ndays + (-(lead + ndays) % 7)):
            day = i + 1
            if day < 1 or day > ndays:
                cells.append(None); continue
            d = ddate(y, mo, day)
            chg = m["days"].get(day)
            if chg:
                nav += chg[0]
            sat = d.weekday() == 5
            cells.append({"day": day, "pnl": chg[0] if chg else None, "tentative": bool(chg and chg[1]),
                          "start": m["start"] if day == 1 else None,
                          # the week's total once the week has begun (no totals on weeks still ahead)
                          "total": nav if sat and (d - last_day).days < 7 else None})
        chg = m["end"] - m["start"]
        out.append({"name": ddate(y, mo, 1).strftime("%B"), "year": y, "cells": cells,
                    "start": m["start"], "start_label": m["start_day"].strftime("%b %-d"),
                    "end": m["end"], "end_label": m["end_day"].strftime("%b %-d"),
                    "end_tentative": m["end_tentative"], "change": chg,
                    "change_pct": 100 * chg / m["start"] if m["start"] else None,
                    "complete": (y, mo) != (last_day.year, last_day.month)})
    return out


@app.route("/cal")
def cal():
    """Month P&L calendars (user 2026-11-19: 'add one tab called cal ... all calendar artifacts up to
    date'): the whiteboard month grid of his claude.ai calendar artifacts, drawn from the IBKR
    payload's daily NAV points so it follows every statement and tentative point by itself."""
    payload = _read_json(_data_path(_stores.IBKR[_stores.site()])) or {}
    return render_template("cal.html", months=_cal_months(payload.get("points")),
                           currency=(payload.get("config") or {}).get("base_currency") or "CAD")


@app.route("/qr")
def qr():
    default_site = ("https://gepo-euro-backtest.peter.cloudmallinc.com/"
                    if IS_EURO_PROFILE
                    else "https://gepo-debit-ticker.peter.cloudmallinc.com/" if IS_DEBIT_SITE
                    else "https://gepo-ticker.peter.cloudmallinc.com/")
    return render_template(
        "qr.html",
        site_url=os.environ.get("GEPO_SITE_URL", default_site),
    )


MARKET_OPEN_HHMM  = "0930"
MARKET_CLOSE_HHMM = "1600"


def _in_market_hours(hhmm: str, day=None) -> bool:
    """True for a scan fired inside the regular session, 09:30 <= t < 16:00
    (< 13:00 when ``day``, the scan's date, is an early-close day).

    Ad-hoc and after-hours runs (00:19, 16:00, 16:30, 20:11 are all in the
    store) are not comparable with a normal scan -- frozen quotes, no volume,
    partial universe -- so they are excluded from the Snapshots page rather
    than deleted from disk (user, 2026-09-20).
    """
    if not hhmm or len(hhmm) < 4 or not hhmm[:4].isdigit():
        return False
    close = market_hours.shift(MARKET_CLOSE_HHMM, day) if day else MARKET_CLOSE_HHMM
    return MARKET_OPEN_HHMM <= hhmm[:4] < close


def _round_hhmm(hhmm: str) -> str:
    """Bucket an HHMM to its cron slot by flooring to a quarter hour.

    Cron fires at :00/:15/:30/:45 (`0,15,30,45 9-15`) and the snapshot
    timestamp drifts a few minutes LATER (10:04, 14:33), so flooring recovers
    the slot that actually fired.

    This used to round to the NEAREST HALF hour, which was wrong twice over:
    the docstring described a :01/:31 cron that no longer exists, it merged the
    :15 and :45 slots into their neighbours, and rounding UP pushed 15:45,
    15:46 and 15:55 into a phantom "16:00" bucket -- an aggregate row for a
    time no in-hours scan ever runs at.
    """
    try:
        total = int(hhmm[:2]) * 60 + int(hhmm[2:4])
    except (ValueError, IndexError):
        return hhmm
    total = (total // 15) * 15
    return f"{total // 60:02d}{total % 60:02d}"


SNAPSHOT_DAYS_DEFAULT = 1    # day cards rendered by default (15 -> 7 user 2026-09-14; 7 -> 1 user 2026-11-10: 1.38 MB/0.94 s -> 0.14 MB/0.26 s); "show 7 more" / "show all" links stay; aggregate is unaffected


@app.route("/snapshots")
def snapshots():
    """Every :01/:31 scan's qualified picks, settled at expiry. Purpose:
    test whether the GROUND threshold picks well at ANY time of day or
    only at the 15:01 freeze that mirrors the backtest's EOD basis."""
    picks_dir = Path(live_config.ROOT_DIR) / "intraday_picks"

    # Day cards are capped; the aggregate below still runs over EVERY day.
    # The page rendered its whole history as one document: 1.35 MB across 45
    # days on 2026-09-02, and the 15-minute cron took a day from 13 scans to
    # 29, so it was heading for ~5 MB in a month and ~46 MB in a year. The
    # aggregate-by-scan-time table is what the page exists for, so it keeps
    # full history; only the day-by-day cards are limited.
    #   ?days=N    show the N most recent days
    #   ?days=all  show everything (slow, kept for analysis)
    raw_limit = (request.args.get("days") or "").strip().lower()
    if raw_limit in ("all", "0"):
        limit = None
    else:
        try:
            limit = max(int(raw_limit), 1)
        except ValueError:
            limit = SNAPSHOT_DAYS_DEFAULT

    # Stats start (user 2026-10-01): everything before SNAPSHOT_STATS_START is archive --
    # out of the aggregate, the counts and the day cards unless ?archive=1.
    stats_start = str(getattr(live_config, "SNAPSHOT_STATS_START", "") or "")
    show_archive = (request.args.get("archive") or "").strip() in ("1", "true", "yes")
    archived_days = 0
    all_days = []
    agg_only_days = []      # debit site: credit-only days, in the by-time table but not the cards
    for fp in sorted(picks_dir.glob("*.json"), reverse=True):
        if stats_start and fp.stem < stats_start and not show_archive:
            archived_days += 1
            continue
        # No Fridays (user 2026-10-09: "don't show Fridays on the snap page"). Dropped here, with the
        # out-of-hours scans below, so a Friday leaves the day cards, the counts AND the by-time
        # aggregate. Nothing is deleted from disk.
        try:
            if datetime.strptime(fp.stem, "%Y-%m-%d").weekday() == 4:
                continue
        except ValueError:
            pass
        d = _read_json(fp)
        if d:
            # Drop out-of-hours scans (00:19, 16:00, 16:30, 20:11 are all in the
            # store) before anything downstream sees them, so they leave both the
            # day cards AND the by-time aggregate. Filtered on the RAW time, not
            # the bucket: 15:45/15:46/15:55 are in-hours scans and must survive.
            # Nothing is deleted from disk.
            kept = [sc for sc in d.get("scans", []) if _in_market_hours(sc.get("hhmm", ""), fp.stem) and not sc.get("_debit_empty")
                    and not (IS_DEBIT_SITE and not sc.get("picks"))]      # debit book starts 2026-11-02; no empty cards before
            _agg_only = False
            if not kept and IS_DEBIT_SITE:
                # A day from before the debit book (no twins on file): no card, but its picks count in
                # the by-time table as the credit book settled them, so the table covers the same days
                # as the credit site's (user 2026-11-25: 'add all the snap performance stats from credit
                # site to the debit site too' -> 'Add the Oct days').
                d = _read_json(fp, raw=True) or {}
                kept = [sc for sc in d.get("scans", []) if _in_market_hours(sc.get("hhmm", ""), fp.stem)]
                _agg_only = True
            if not kept:
                continue
            # Under-floor rows kept-for-the-record before 2026-10-14 stay on disk but off the page (user:
            # nothing under the 1 bp GROUND floor on Snap). Qualified picks are never dropped.
            _gm = getattr(__import__("config"), "FABLE_GROUND_MIN", None)
            if _gm is not None:
                for sc in kept:
                    # _idx = position in the file, which the "+" (add_actual_from_snapshot) indexes.
                    for _i, _p in enumerate(sc.get("picks") or []):
                        _p["_idx"] = _i
                    sc["picks"] = [p for p in (sc.get("picks") or [])
                                   if p.get("qualified") is not False
                                   or (p.get("GROUND") is not None and float(p["GROUND"]) >= float(_gm))]
                    # 2026-11-10 (user: "the snap should just show the top 6 from live"): the top FABLE_TOP_N
                    # by GROUND, in GROUND order. Scans captured before that day hold up to 9.
                    _cap6 = int(getattr(__import__("config"), "FABLE_TOP_N", 6))
                    _gk = lambda p: float(p["GROUND"]) if p.get("GROUND") is not None else float("-inf")
                    sc["picks"] = sorted(sc["picks"], key=_gk, reverse=True)[:_cap6]
            d["scans"] = kept
            for scan in kept:
                hhmm = scan.get("hhmm", "")
                scan["hhmm_actual"] = hhmm
                scan["hhmm_round"] = _round_hhmm(hhmm)
            (agg_only_days if _agg_only else all_days).append(d)

    total_days = len(all_days)
    days = all_days if limit is None else all_days[:limit]

    # One quote per spread (user 2026-10-14: CME showed 1.30 and 1.33 on the same page). A spread the
    # stream does not hold shows the NEWEST scan quote for it on every row, not each row's own scan quote:
    # the live board first, else the latest of today's scans carrying it.
    def _qkey(x):
        try:
            return (x.get("ticker"), x.get("spread_type"), str(x.get("expiry_date") or "")[:10],
                    float(x.get("short_strike")), float(x.get("long_strike")))
        except (TypeError, ValueError):
            return None
    _cur_q = {}
    if days:
        for _sc in sorted(days[0].get("scans") or [], key=lambda s: s.get("hhmm", "")):
            for _p in _sc.get("picks") or []:
                if _p.get("net_credit") is not None:
                    _cur_q[_qkey(_p)] = (float(_p["net_credit"]), _sc.get("hhmm", ""))
        _bd = _live_board() or {}
        _bts = str(_bd.get("snapshot_ts") or "")
        if _bts[:10] == days[0].get("date"):
            for _r in _bd.get("ticker") or []:
                if _r.get("net_credit") is not None:
                    _cur_q[_qkey(_r)] = (float(_r["net_credit"]), _bts[11:16].replace(":", ""))
    # Only the days actually rendered need a live badge computed.
    for d in days:
        for scan in d.get("scans", []):
            for pk in scan.get("picks") or []:
                # Open rows go through the SAME overlay as History and Actuals (user 2026-10-07), so a
                # spread shows one spot, one mark, one badge and one P&L on every tab. Snap used to
                # render whatever the last scan stored: on 2026-10-06 all 73 rows it shared with
                # Actuals showed a different spot, and GS 902.5/900 read L at a 15-minute-old mark.
                # min / target; an open row's off the stream's mark (user 2026-11-19), a settled row's as it was
                _attach_targets(pk, live_mark=(pk.get("pnl") is None and not pk.get("outcome")
                                               and pk.get("expiry_close") is None))
                # GROUND floor at the row's own scan, the Live tab's ground_ok (user 2026-10-14).
                _gm = getattr(__import__("config"), "FABLE_GROUND_MIN", None)
                if _gm is not None and pk.get("GROUND") is not None:
                    pk["ground_ok"] = float(pk["GROUND"]) >= float(_gm)
                if pk.get("pnl") is None and not pk.get("outcome") and pk.get("expiry_close") is None:
                    # Mark = IBKR's leg mark on the debit site, quote cell stays the bag quote (user
                    # 2026-11-12: "put mark as valuation in snap and history too").
                    _lt, _ = _stream_overlay(pk, pk.get("live"), None, None, prefer_stream=True,
                                             ibkr_mark=IS_DEBIT_SITE)
                    if isinstance(_lt, dict):
                        pk["live"] = _lt
                    # Row shade, History's rule: the live quote against the model floor when the stream
                    # holds the spread, else the scan quote against it (2dp as shown, a tie clears).
                    _g = (_lt or {}).get("gate_ok") if isinstance(_lt, dict) else None
                    if _g is None:
                        _cq = _cur_q.get(_qkey(pk))
                        if _cq is not None:
                            pk["cur_quote"], pk["cur_quote_hhmm"] = _cq
                        try:
                            _wa = (pk.get("credit_targets") or {}).get("walkaway_credit")
                            _qv = pk.get("cur_quote", pk.get("net_credit"))
                            if _wa is not None and _qv is not None:
                                _g = _gate_clears(pk, _qv, _wa)
                        except (TypeError, ValueError):
                            _g = None
                    if _g is not None:
                        pk["gate_ok"] = bool(_g)
                lv = pk.get("live")
                if lv:
                    lv.setdefault("live_status", _live_status(
                        pk.get("spread_type"), lv.get("underlying_price"),
                        pk.get("short_strike"), pk.get("long_strike")))

    # Aggregate settled picks by scan time-of-day, rounded to the half hour.
    by_time = {}
    for d in all_days + agg_only_days:
        for scan in d.get("scans", []):
            key = scan["hhmm_round"]
            slot = by_time.setdefault(key, {
                "hhmm": key, "n": 0, "settled": 0,
                "pnl": 0.0, "wins": 0, "scans": 0,
            })
            slot["scans"] += 1
            for p in scan.get("picks", []):
                # Rows kept for the record only (qualified False, from 2026-10-13) stay out of the
                # stats; a pick stored before the flag existed is a qualified pick.
                if p.get("qualified") is False:
                    continue
                slot["n"] += 1
                if p.get("pnl") is not None:
                    slot["settled"] += 1
                    slot["pnl"] += float(p["pnl"])
                    if p["pnl"] > 0:
                        slot["wins"] += 1
    agg = sorted(by_time.values(), key=lambda s: s["hhmm"])
    for s in agg:
        s["pnl"] = round(s["pnl"], 2)
        s["win_rate"] = round(100.0 * s["wins"] / s["settled"], 1) if s["settled"] else None
        s["per_trade"] = round(s["pnl"] / s["settled"], 2) if s["settled"] else None
    import config as backtest_config
    # ?fragment=1: the newest day card alone, from the SAME include the page uses, for the poll.
    if request.args.get("fragment"):
        if not days:
            return ""
        return render_template("_snap_day.html", d=days[0],
                               fill_mult=getattr(__import__("ent_canon"), "FILL_MULT", None))
    return render_template("snapshots.html", days=days, agg=agg,
                           poll_seconds=live_config.WEBAPP_POLL_SECONDS,
                           thr=backtest_config.GROUND_THRESHOLD,
                           fill_mult=getattr(__import__("ent_canon"), "FILL_MULT", None),
                           shown_days=len(days), total_days=total_days,
                           day_limit=limit, stats_start=stats_start,
                           show_archive=show_archive, archived_days=archived_days)


@app.route("/history")
def history():
    # The template reads the LAST tracker sample for spot/status, and the tracker
    # only runs per scan -- so History showed CVX at 203.68 (15:31 sample) while
    # Actuals and the live tab showed 204.07 off combo_stream, seconds old. Append
    # a synthetic tracker sample from the stream for any UNSETTLED pick so all
    # three tabs agree on the underlying. Stream-only: nothing is written to disk.
    # Load today's close alert (if any) so the template can show a
    # banner with rec_debit prices for any open expiring picks.
    today_iso = datetime.now().date().isoformat()
    close_alert = _read_json(
        Path(live_config.NOTIFICATIONS_DIR) / f"close_alert_{today_iso}.json"
    )
    entries = _frozen_history()
    # Same overlay Actuals uses, so the two tabs cannot report different spots or
    # marks for the same spread. The template reads the LAST tracking sample, so
    # append the freshly-computed one.
    for _e in entries:
        _tracking = _e.get("tracking")
        if not isinstance(_tracking, dict):
            continue
        # A settled day records its results under outcome.results, and leaves
        # pick["pnl"] as None -- so testing the pick alone treats a closed row as
        # open and overlays a live spot onto it. The template happens to prefer
        # outcome_row, but the tracking array must not be fed live data either.
        _settled = set((( _e.get("outcome") or {}).get("results") or {}).keys())
        for _p in (_e.get("top_picks") or []):
            _tk = _p.get("ticker")
            _arr = _tracking.get(_tk)
            # Settled picks keep their expiry close; only open rows move.
            if (_p.get("pnl") is not None or _tk in _settled
                    or not isinstance(_arr, list) or not _arr):
                continue
            _fresh, _ = _stream_overlay(_p, _arr[-1], None, None, prefer_stream=True,
                                        ibkr_mark=IS_DEBIT_SITE)   # mark = IBKR leg mark (2026-11-12)
            if isinstance(_fresh, dict) and _fresh is not _arr[-1]:
                _arr.append(_fresh)
            # Row shade (user 2026-10-01): white when the pick clears the quote gate, grey when not --
            # on the live quote when the stream holds it, else as it stood at the scan.
            if isinstance(_fresh, dict) and _fresh.get("gate_ok") is not None:
                _p["gate_ok"] = bool(_fresh["gate_ok"])
            else:
                _p["gate_ok"] = bool(_p.get("above_min", True)) and _p.get("quote_ok") is not False
        # The day total is the sum of the rows AS RENDERED. It was summed in _frozen_history, before
        # the overlay above moved the open rows, so an unsettled day's header and its rows were two
        # different moments (2026-10-07 08:37: header +$46 over rows summing to +$23).
        if _settled or _e.get("mock"):
            continue
        _tot = None
        for _p in (_e.get("top_picks") or []):
            _rows = _tracking.get(_p.get("ticker")) or []
            _v = next((r.get("unrealized_pnl_per_contract") for r in reversed(_rows)
                       if isinstance(r, dict) and r.get("unrealized_pnl_per_contract") is not None), None)
            if _v is not None:
                _tot = (_tot or 0.0) + float(_v) * max(1, int(_p.get("suggested_qty") or 1))
        if _tot is not None:
            _e["day_total_pnl_per_contract"] = round(_tot, 2)
    # ?fragment=1 (2026-11-10): the open day cards alone, rendered by the SAME template without the
    # page chrome (_bare.html), for the poll above. Settled days do not move, so they stay out.
    _frag = bool(request.args.get("fragment"))
    if _frag:
        entries = [e for e in entries
                   if not ((e.get("outcome") or {}).get("results")) and not e.get("mock")]
    return render_template("history.html",
                           entries=entries,
                           close_alert=close_alert,
                           fragment=_frag,
                           poll_seconds=live_config.WEBAPP_POLL_SECONDS)


# How stale an assignment payload may be before the page ignores it.
ASSIGN_MAX_AGE_H = 18


def _assignment_lookup() -> dict:
    """Today's flagged positions, keyed for matching against Actuals rows.

    live/assignment_risk.py runs every scan and writes
    live/notifications/assignment_risk_<date>.json for any HELD position that
    is either in its pin zone (short assigned, long expires worthless, real
    shares delivered) or has a rational early-exercise case (the dividend or
    carry the holder gains exceeds the extrinsic they forfeit).

    The payload also carries WATCH rows — ITM short legs whose extrinsic has
    collapsed below the threshold with no rational exercise case yet. They are
    distinguished by pos["at_risk"] being False, and the template renders those
    static amber rather than flashing.

    Today's file first. If it does not exist yet, fall back to the most recent
    one within ASSIGN_MAX_AGE_H — otherwise the page goes blank every night at
    midnight and stays blank until the first scan of the new day, losing both
    the risk colours and the quoted spot exactly when positions are expiring.

    Age-bounded rather than unbounded: a flag from a previous expiry would be
    worse than none. Position keys include the expiry, so a genuinely old file
    also fails to match any current row, but the age cap is the explicit guard.
    The chosen file's ts is returned as _ts so the page can show how fresh it is.
    """
    dirp = Path(live_config.NOTIFICATIONS_DIR)
    today = datetime.now().date().isoformat()
    payload = _read_json(dirp / f"assignment_risk_{today}.json")
    if payload is None:
        for fp in sorted(dirp.glob("assignment_risk_*.json"), reverse=True):
            cand = _read_json(fp)
            ts = (cand or {}).get("ts")
            if not ts:
                continue
            try:
                age_h = (datetime.now() - datetime.fromisoformat(ts)).total_seconds() / 3600
            except ValueError:
                continue
            if 0 <= age_h <= ASSIGN_MAX_AGE_H:
                payload = cand
                break
    out = {"_ts": (payload or {}).get("ts")}
    for pos in ((payload or {}).get("positions") or []):
        try:
            key = (pos["ticker"], pos["spread_type"], str(pos["expiry"])[:10],
                   round(float(pos["short_strike"]), 4),
                   round(float(pos["long_strike"]), 4))
        except (KeyError, TypeError, ValueError):
            continue
        out[key] = pos
    return out


def _actuals_row_pnl(row: dict):
    """Per-contract P&L for one actuals row, realized if settled else marked.

    Same precedence the Actuals table renders: a settled trade's actual fill
    P&L beats its modelled P&L, and an open trade falls back to the live
    mark-to-market. Returns (value, is_realized); value is None when the trade
    has neither an outcome nor a mark.
    """
    pick = row.get("pick") or {}
    actual = pick.get("actual_credit")
    outcome_row = row.get("outcome_row") or {}

    # Closed on the site (user 2026-11-05): the P&L locked at the click, per contract, realized.
    _cl = row.get("closed") or {}
    if _cl.get("pnl_per_contract") is not None:
        return float(_cl["pnl_per_contract"]), True

    # A fill the user typed in wins over the modelled credit everywhere.
    if actual is not None:
        spot = outcome_row.get("underlying_price")
        if spot is not None and pick.get("spread_type"):
            # Settled: recompute the realized result against the real fill.
            try:
                aml = float(pick.get("actual_max_loss") or 0)
                # Settled against the expiry close -> canon settlement, which
                # halves a partial WIN. The open-position branch below is a
                # mark-to-market and must NOT be haircut.
                pps = spreads.settle_pnl(float(spot), float(pick["short_strike"]),
                                         float(pick["long_strike"]), float(actual),
                                         aml, pick["spread_type"])
                return round(float(pps) * 100, 2), True
            except (KeyError, TypeError, ValueError):
                pass
        track = row.get("last_track") or {}
        mark = track.get("current_mark")
        if mark is not None:
            # Open: P&L is what you actually collected minus the cost to close.
            return round((float(actual) - float(mark)) * 100, 2), False

    if outcome_row.get("actual_pnl_per_contract") is not None:
        return float(outcome_row["actual_pnl_per_contract"]), True
    if outcome_row.get("pnl_per_contract") is not None:
        return float(outcome_row["pnl_per_contract"]), True
    track = row.get("last_track") or {}
    if track.get("unrealized_pnl_per_contract") is not None:
        return float(track["unrealized_pnl_per_contract"]), False
    return None, False


def _actuals_weeks(rows: list[dict]) -> list[dict]:
    """Group actuals by the Friday they expire on, with a P&L total per week.

    Every pick in a week shares an expiry, so the group total is the number
    that matters for the week: realized where a trade has settled, marked
    where it is still open. Weeks sort newest expiry first; a trade missing an
    expiry_date lands in an "unknown" bucket rather than being dropped.
    """
    buckets: dict[str, dict] = {}
    for row in rows:
        pick = row.get("pick") or {}
        expiry = str(pick.get("expiry_date") or "")[:10] or "unknown"
        wk = buckets.setdefault(expiry, {
            "expiry": expiry, "rows": [], "n": 0, "settled": 0, "open": 0,
            "realized": 0.0, "unrealized": 0.0, "total": 0.0,
            "credit": 0.0, "max_loss": 0.0, "has_pnl": False,
        })
        wk["rows"].append(row)
        wk["n"] += 1
        qty = int(pick.get("suggested_qty") or 1)
        tgt = (pick.get("fill_targets") or [{}])[0]
        credit = pick.get("actual_credit")
        if credit is None:
            credit = tgt.get("credit")
            max_loss = tgt.get("max_loss")
        else:
            max_loss = pick.get("actual_max_loss")
        wk["credit"] += float(credit or 0) * 100 * qty
        wk["max_loss"] += float(max_loss or 0) * 100 * qty
        pnl, realized = _actuals_row_pnl(row)
        if pnl is None:
            continue
        wk["has_pnl"] = True
        pnl *= qty
        wk["total"] += pnl
        if realized:
            wk["settled"] += 1
            wk["realized"] += pnl
        else:
            wk["open"] += 1
            wk["unrealized"] += pnl

    out = []
    for wk in buckets.values():
        try:
            d = datetime.strptime(wk["expiry"], "%Y-%m-%d")
            wk["expiry_dow"] = d.strftime("%a")
            wk["expiry_label"] = d.strftime("%b %-d, %Y")
            # The closing bell that day, "4pm" or "1pm" on an early close (user 2026-11-23: 'add expiry
            # time to actuals headers expires Nov 27 Friday 1pm').
            try:
                _hh, _mm = (int(x) for x in market_hours.close_hhmm(d).split(":"))
                wk["expiry_time"] = f"{(_hh - 1) % 12 + 1}{'' if not _mm else ':%02d' % _mm}{'am' if _hh < 12 else 'pm'}"
            except (TypeError, ValueError):
                wk["expiry_time"] = None
        except ValueError:
            wk["expiry_dow"] = None
            wk["expiry_label"] = wk["expiry"]
        for k in ("realized", "unrealized", "total", "credit", "max_loss"):
            wk[k] = round(wk[k], 2)
        if not wk["has_pnl"]:
            wk["total"] = None
        # Result as a share of the capital at RISK -- the card's own "risk $" (user 2026-10-09;
        # was a share of the credit collected).
        wk["pct_of_risk"] = (round(100.0 * wk["total"] / wk["max_loss"], 1)
                             if wk["total"] is not None and wk["max_loss"] else None)
        # The page header's fill ratios again, over this card's rows only (user 2026-12-15: 'I wanna
        # see my fill stats on actuals for every week's card too for that week').
        wk["fill_stats"] = _fill_stats(wk["rows"])
        out.append(wk)
    return sorted(out, key=lambda w: w["expiry"], reverse=True)


FILL_STATS_RECENT = 20      # fills in the 'last N' ratio on the Actuals header (user 2026-11-16)


def _fill_stats(rows: list[dict]) -> dict:
    """Your fills against the model and the IBKR quote (D_ent canon, 2026-09-13). This is the
    number that decides the live selection basis: if fill/quoted runs under ~0.95 for a couple of
    weeks, the quote is inflated and LIVE_SELECTION_CREDIT should go back to "model".

    Each ratio is the simple average of the per-fill ratios, every fill counting the same (user
    2026-12-08: 'I want simple averages it makes more sense'; a ratio of sums until then), given twice (user 2026-11-16: 'it doesnt really change much when i enter'): over the last
    FILL_STATS_RECENT fills entered, where one entry moves it, and over every fill. Each count is
    the number of fills that ratio is made of -- 26 of 168 rows carry no model credit.
    Quoted = the scan's own quote for a Snap + (whose quoted_credit is the booked credit), else the
    quote the row was saved at."""
    fm, fq, fk, below, n = [], [], [], 0, 0
    for r in sorted(rows, key=lambda x: str(x.get("added_at") or "")):
        p = r.get("pick") or {}
        a = p.get("actual_credit")
        if a is None:
            continue
        try:
            a = float(a)
        except (TypeError, ValueError):
            continue
        n += 1
        mc = p.get("model_credit")
        if p.get("credit_source") == "snap_booked":
            qc = p.get("scan_quoted_credit")
        else:
            qc = p.get("quoted_credit") or p.get("net_credit")
        # Debit site (user 2026-11-23: 'flip fill vs model and fill vs quote so its the <1 version debit
        # side'): both ratios on the debit, width - credit, so paying less than the model reads under 1.
        _wd = None
        if IS_DEBIT_SITE:
            try:
                _wd = abs(float(p["short_strike"]) - float(p["long_strike"]))
            except (KeyError, TypeError, ValueError):
                _wd = None
        _side = (lambda x: _wd - float(x)) if _wd else float
        if mc and (not _wd or 0 < float(mc) < _wd): fm.append((_side(a), _side(mc)))
        if qc and (not _wd or 0 < float(qc) < _wd): fq.append((_side(a), _side(qc)))
        # vs IBKR's mark at the + (user 2026-11-23: 'we should show credit x mark as a stat too'), on
        # entry_mark and on the same side as the two above ('and fill vs mark', same day).
        try:
            if p.get("entry_mark") is not None and float(p["entry_mark"]) > 0 and (not _wd or float(p["entry_mark"]) < _wd):
                fk.append((_side(a), _side(p["entry_mark"])))
        except (TypeError, ValueError):
            pass
        tg = p.get("credit_targets") or {}
        if tg.get("min_credit") is not None and a < float(tg["min_credit"]): below += 1
    def _ratio(pairs):
        rs = [x / m for x, m in pairs if m > 0]
        return round(sum(rs) / len(rs), 3) if rs else None
    k = FILL_STATS_RECENT
    return {"n_fills": n, "n_model": len(fm), "n_quoted": len(fq),
            "recent_n_model": min(k, len(fm)), "recent_n_quoted": min(k, len(fq)),
            "fill_over_model": _ratio(fm), "fill_over_model_recent": _ratio(fm[-k:]),
            "fill_over_quoted": _ratio(fq), "fill_over_quoted_recent": _ratio(fq[-k:]),
            "n_mark": len(fk), "fill_over_mark": _ratio(fk),
            "below_min": below}


def _lock_closed_row(r: dict) -> None:
    """A row closed on the site (user 2026-11-05): no live spot, status or mark; the P&L, mark and
    spot are the ones locked at the click, so the row reads exactly as it did when he closed it."""
    cl = r.get("closed") or {}
    r["row_pnl"], r["row_pnl_realized"] = _actuals_row_pnl(r)
    _q = max(1, int((r.get("pick") or {}).get("suggested_qty") or 1))
    if r["row_pnl"] is not None and _q != 1:
        r["row_pnl"] = round(r["row_pnl"] * _q, 2)
    lt = dict(r.get("last_track") or {}) if isinstance(r.get("last_track"), dict) else {}
    if cl.get("spot") is not None:
        lt["underlying_price"] = cl["spot"]
    if cl.get("mark") is not None:
        lt["current_mark"] = cl["mark"]
        lt["mark_basis"] = "exit" if cl.get("exit") is not None else "closed"
        lt["ts"] = cl.get("at")
        r["last_marked"] = lt
    lt.pop("live_status", None)
    r["last_track"] = lt


def _actuals_view():
    """The Actuals rows exactly as the page renders them (live spot, status, mark, row P&L x qty).
    Shared by the /actuals route and the close endpoint, so what gets locked is what he sees."""
    rows = _actuals_rows()
    risk = _assignment_lookup()
    _stream = _read_json(Path(live_config.RANKED_DIR) / "combo_stream.json") or {}
    _stream_spots = _stream.get("spots") or {}
    _scan_spots = {}
    try:
        _snapf = sorted((Path(live_config.ROOT_DIR) / "snapshots" / ddate.today().isoformat()).glob("[0-9][0-9][0-9][0-9].parquet"))
        if _snapf:
            import pandas as _pd
            _sdf = _pd.read_parquet(_snapf[-1], columns=["Symbol", "UnderlyingPrice"])
            _scan_spots = {k: float(v) for k, v in _sdf.groupby("Symbol").UnderlyingPrice.first().items() if v == v and v > 0}
    except Exception as _e:
        print(f"[actuals] scan spots unavailable: {_e}", flush=True)
    for r in rows:
        pk = r.get("pick") or {}
        try:
            key = (pk.get("ticker"), pk.get("spread_type"),
                   str(pk.get("expiry_date"))[:10],
                   round(float(pk.get("short_strike")), 4),
                   round(float(pk.get("long_strike")), 4))
        except (TypeError, ValueError):
            key = None
        ar = risk.get(key) if key else None
        r["assign_risk"] = ar
        if r.get("closed"):
            _lock_closed_row(r)
            continue
        # The card header sums _actuals_row_pnl; give the template the SAME
        # number so a row can never disagree with the total above it.
        r["row_pnl"], r["row_pnl_realized"] = _actuals_row_pnl(r)
        _q = max(1, int((r.get("pick") or {}).get("suggested_qty") or 1))
        if r["row_pnl"] is not None and _q != 1:
            r["row_pnl"] = round(r["row_pnl"] * _q, 2)

        # Single source of truth for spot on an OPEN row. assignment_risk
        # quotes each position's own underlying every run; last_track carries
        # the spot from the last SCAN, which can be hours old and goes missing
        # entirely once a position drifts outside the scan's strike band.
        #
        # Overwrite the DATA rather than the display, so everything derived
        # from spot moves together. Patching only the Spot cell left SBUX
        # showing 105.80 while its status still read PARTIAL off the stale
        # 106.25 — the page disagreeing with itself is worse than being stale.
        # Prefer the STREAMED spot over the assignment-risk payload's. That
        # payload is written by a cron job (15:16:21 today) while combo_stream is
        # seconds old, so Actuals was showing CVX at 204.99 while History and the
        # live tab showed 204.70 off the same underlying -- up to a full scan
        # interval stale, and the two tabs disagreeing with each other.
        # Fallbacks in order of freshness: streamed spot (seconds), the assignment-risk payload, then
        # the last scan's spot for that name (<= 15 min) -- a position outside the 26-spread stream
        # with no assignment-risk row yet had no spot at all and badged a flat "open" (GOOGL 2026-10-01).
        _spot = (_stream_spots.get(pk.get("ticker")) or (ar or {}).get("spot")
                 or _scan_spots.get(pk.get("ticker")))
        # After-hours spot on an expiry-day row (user 2026-11-06: 'keep streaming spots until 7pm
        # for after market movement awareness'; no cutoff since 2026-11-11: "If the stream is open the live
        # spots"). Once the settle runs the row shows the 16:00
        # close; from then on it also carries the live stream spot, and ah_flip says
        # the spot has crossed a strike since the close (pinned, or a debit spread now fully ITM),
        # which is the after-hours assignment case he wants to see. Settled P&L is untouched.
        _sts = str(_stream.get("ts") or "")
        if (r.get("outcome_row") and _spot and _sts[:10] == ddate.today().isoformat()
                and market_hours.close_hhmm(_sts) <= _sts[11:16]
                and str(pk.get("expiry_date") or "")[:10] == ddate.today().isoformat()):
            try:
                _cl = float((r.get("outcome_row") or {}).get("underlying_price"))
                _st0 = pk.get("spread_type"); _ss0 = pk.get("short_strike"); _ls0 = pk.get("long_strike")
                r["ah_spot"] = float(_spot)
                r["ah_status"] = _live_status(_st0, float(_spot), _ss0, _ls0)
                r["ah_flip"] = r["ah_status"] != _live_status(_st0, _cl, _ss0, _ls0)
                # Direction vs the close, on the two decimals the page prints (user 2026-11-06:
                # 'red if lower than closing, green if higher, white if equal').
                _d = round(float(_spot), 2) - round(_cl, 2)
                r["ah_dir"] = "up" if _d > 0 else ("down" if _d < 0 else "flat")
            except (TypeError, ValueError):
                pass
        # A HELD mark (no quote now -- after the bell) keeps the spot it was quoted at, already set by
        # _stream_overlay; a later spot beside it would badge the row off a different moment than
        # its P&L, and Actuals would disagree with History, which has no override here.
        _lt0 = r.get("last_track")
        _held = False     # intrinsic pricing (2026-10-07): the mark follows whatever spot the row shows
        if _spot and not r.get("outcome_row") and not _held:
            lt = r.get("last_track")
            if not isinstance(lt, dict):
                # No tracker row yet (a pick added from Snapshots has none), so
                # there was nothing to overwrite and the row fell back to the
                # entry spot. Create it.
                lt = {}
                r["last_track"] = lt
            if isinstance(lt, dict):
                lt["underlying_price"] = _spot
                # The ticker tooltip quoted the cron payload's spot (AMGN 426.11) beside a
                # streamed 425.80 in the Spot cell (2026-10-14). Restate it off the row's spot.
                if ar and ar.get("spot") is not None and ar.get("spot") != _spot:
                    _old = f"spot {float(ar['spot']):.2f}"
                    ar = dict(ar, spot=_spot,
                              reasons=[s.replace(_old, f"spot {_round_half_up(float(_spot), 2):.2f}") for s in (ar.get("reasons") or [])])
                    r["assign_risk"] = ar
                st = (r.get("pick") or {}).get("spread_type")
                ss = (r.get("pick") or {}).get("short_strike")
                ls = (r.get("pick") or {}).get("long_strike")
                new_status = _live_status(st, _spot, ss, ls)
                if new_status:
                    lt["live_status"] = new_status
                    # Keep the older tracker flag in step; the template falls
                    # back to it for the row highlight.
                    try:
                        exp_d = datetime.fromisoformat(
                            str((r.get("pick") or {}).get("expiry_date", ""))).date()
                    except (ValueError, TypeError):
                        exp_d = None
                    today_d = ddate.today()
                    # Same rule as the tracker flag above: short ITM AND long
                    # OTM. Both legs ITM settles to cash and is not a delivery.
                    short_itm = ((st == "bull_put" and _spot < float(ss)) or
                                 (st == "bear_call" and _spot > float(ss)))
                    long_otm = ((st == "bull_put" and _spot > float(ls)) or
                                (st == "bear_call" and _spot < float(ls)))
                    lt["assignment_risk"] = bool(
                        exp_d == today_d and today_d.weekday() == 4
                        and short_itm and long_otm)
        # PURE INTRINSIC (user 2026-10-07), re-applied at the spot this row ends up showing, and the
        # row P&L re-read so the card header still sums exactly what the rows display.
        #
        # DEBIT SITE (user 2026-11-03: "i want p&l to be the real quote of the name x N contracts, and
        # mark to be % of max win"): the open row keeps the QUOTE mark _stream_overlay gave it -- the
        # streamed debit bag mid (credit-equivalent, width - debit), else mark_actuals' own-leg mark,
        # else the held last quote -- so P&L = (fill - quote) x 100 x N, i.e. what closing at the
        # quote would realise. max_win_total = (width - debit paid) x 100 x N feeds the Mark cell.
        _lt1 = r.get("last_track")
        if isinstance(_lt1, dict) and not r.get("outcome_row"):
            if _stores.site() == "debit":
                _pk1 = r.get("pick") or {}
                _ac1 = _pk1.get("actual_credit")
                try:
                    _bc1 = float(_ac1) if _ac1 is not None else credit_basis.entry_credit(_pk1)
                except (TypeError, ValueError):
                    _bc1 = None
                if _lt1.get("current_mark") is not None and _bc1 is not None:
                    # P&L off the mark AS DISPLAYED (user 2026-11-03: "shouldn't it be mark - debit?"): the
                    # debit rounded to the cent, then back to the credit scale, so (mark - debit) x 100 x N
                    # on the page's own numbers is exactly the P&L cell. The raw quote 0.435 showed $0.44
                    # beside a P&L computed off 0.435, a dollar out on every row.
                    try:
                        _w1 = abs(float(_pk1["short_strike"]) - float(_pk1["long_strike"]))
                        _dm1 = _round_half_up(_w1 - float(_lt1["current_mark"]), 2)
                        _lt1["current_mark"] = round(_w1 - _dm1, 4)
                    except (KeyError, TypeError, ValueError):
                        pass
                    _lt1["unrealized_pnl_per_contract"] = round((_bc1 - float(_lt1["current_mark"])) * 100, 2)
                    r["last_marked"] = _lt1
                _q = max(1, int(_pk1.get("suggested_qty") or 1))
                r["max_win_total"] = round(_bc1 * 100 * _q, 2) if _bc1 else None
            else:
                _apply_intrinsic(_lt1, r.get("pick") or {})
                if _lt1.get("current_mark") is not None:
                    r["last_marked"] = _lt1
            r["row_pnl"], r["row_pnl_realized"] = _actuals_row_pnl(r)
            _q = max(1, int((r.get("pick") or {}).get("suggested_qty") or 1))
            if r["row_pnl"] is not None and _q != 1:
                r["row_pnl"] = round(r["row_pnl"] * _q, 2)
    for r in rows:
        r["pct"] = _pct_of_width(r)
        # Green (and the Telegram alert) only on a row still OPEN: not closed on the site, not settled.
        r["pct_green"] = _pct_green(r)
    return rows, risk, _stream


@app.route("/actuals")
def actuals():
    rows, risk, _stream = _actuals_view()
    fill_stats = _fill_stats(rows)
    ctx = dict(fill_stats=fill_stats, rows=rows, weeks=_actuals_weeks(rows),
               assign_ts=risk.get("_ts"),
               # Time of the streamed spots the open rows are marked from (user 2026-10-09:
               # "i need timestamp on updates"). The stream's own stamp, not the render time:
               # the page re-renders every poll whether or not a quote moved.
               stream_ts=str(_stream.get("ts") or ""),
               today_iso=ddate.today().isoformat(),
               poll_seconds=live_config.WEBAPP_POLL_SECONDS)
    # ?fragment=1 returns just the cards, rendered by the SAME template the full
    # page includes, so the polled markup cannot drift from the loaded markup.
    if request.args.get("fragment"):
        return render_template("_actuals_cards.html", **ctx)
    return render_template("actuals.html", **ctx)


_SNAP_CACHE: dict = {}


def _track_from_snapshot(pick: dict):
    """Mark one spread with the SAME code History uses -- track_frozen._track_pick against
    the most recent snapshot parquet. Cached per request; returns None when the strikes are
    not in today's chain (a position that ran deep ITM stops being fetched)."""
    # Module-level cache keyed by path, NOT flask.g: this runs from request handlers
    # and from scripts, and a g lookup outside an app context raised into the caller's
    # bare except, silently reverting to the stored-IV path this was meant to replace.
    global _SNAP_CACHE
    if "df" not in _SNAP_CACHE:          # NOT `df == "miss"`: comparing a DataFrame to a
        df = None                        # sentinel raises "truth value is ambiguous"
        try:
            import glob as _glob
            import pandas as _pd
            from live import track_frozen as _tf
            p = _tf._latest_snapshot_parquet(ddate.today())
            if p is None:
                days = sorted(_glob.glob(str(Path(live_config.SNAPSHOTS_DIR) / "2*")), reverse=True)
                for d_ in days:
                    fs = sorted(_glob.glob(d_ + "/*.parquet"))
                    if fs:
                        p = Path(fs[-1]); break
            if p is not None:
                df = _pd.read_parquet(p)
        except Exception:
            df = None
        _SNAP_CACHE["df"] = df
    df = _SNAP_CACHE["df"]
    if df is None:
        return None
    from live import track_frozen as _tf
    return _tf._track_pick(df, pick)


def _held_shorts() -> dict:
    """(ticker, spread_type, expiry) -> the short strikes held for that expiry.

    EXPIRED positions are included (user, 2026-09-21). History shows past weeks
    and must colour them against what was held AT THE TIME; filtering to
    unexpired left every row before the current week with a plain +. The key
    carries the expiry, so an expired holding can never match a live pick --
    a Sep 18 position and a Sep 25 pick are different keys.
    """
    out = {}
    for t in (_actuals_store().get("trades") or []):
        p = t.get("pick") or {}
        exp = str(p.get("expiry_date") or "")[:10]
        if not exp:
            continue
        try:
            out.setdefault((p.get("ticker"), p.get("spread_type"), exp), []).append(float(p["short_strike"]))
        except (TypeError, ValueError, KeyError):
            continue
    return out


def _held_keys() -> set:
    """(ticker, spread_type, short, long, expiry) of every actuals row.

    IBKR refuses a second order on an option you already hold, so the live tab
    paints those names blue (user 2026-09-15). Expired rows are kept so History
    can colour past weeks against what was held at the time; the expiry is part
    of the key, so they cannot match a live pick.
    """
    out = set()
    for t in (_actuals_store().get("trades") or []):
        p = t.get("pick") or {}
        exp = str(p.get("expiry_date") or "")[:10]
        if not exp:
            continue
        try:
            out.add((p.get("ticker"), p.get("spread_type"), round(float(p.get("short_strike")), 2),
                     round(float(p.get("long_strike")), 2), exp))
        except (TypeError, ValueError):
            continue
    return out


def _overlay_stream(payload: dict) -> None:
    """Overlay live combo quotes from live/combo_stream.json (written by
    live/combo_stream.py, which holds the subscriptions open) onto the ranked rows.

    Combo quotes take 2-3s to arrive on a cold subscription, so a scan's quotes are
    as old as the scan. The daemon keeps them current; this shows them. GROUND and
    the model credit are untouched -- only the quote, the credit derived from it and
    above_min move, so the min/target comparison on the page is against a price that
    exists right now."""
    import config as backtest_config          # module-level name is function-local elsewhere
    try:
        st = _read_json(Path(live_config.RANKED_DIR) / "combo_stream.json") or {}
        quotes = st.get("quotes") or {}
        spots = st.get("spots") or {}
        # Before the empty-stream return: with an empty board and no open positions the
        # stream holds nothing, yet it is still the proof IB is up (2026-10-05, Monday
        # pre-open showed red with the stream connected).
        payload["stream_ts"] = st.get("ts")
        # Written by combo_stream each second; absent on files from before 2026-09-30.
        payload["stream_connected"] = st.get("connected")
        if not quotes and not spots:
            return
        n = 0
        _mbw = getattr(backtest_config, "QUOTE_MAX_BOOK_W", None)   # None = rule off
        _r2l = _r2                                                   # proper rounding (user 2026-11-02)
        def _book_ok(qq, w):
            # Same credible-book rule as the scan (2026-10-01): a streamed book wider than
            # QUOTE_MAX_BOOK_W x the spread width is not a price.
            if _mbw is None or not w:
                return True
            try:
                return abs(float(qq["ask"]) - float(qq["bid"])) <= float(_mbw) * float(w) + 1e-9
            except (TypeError, ValueError, KeyError):
                return True
        for lst in (payload.get("ticker") or [], payload.get("top_picks") or []):
            for r in lst:
                try:
                    k = _stores.qkey(r)
                except (KeyError, TypeError, ValueError):
                    continue
                sp = spots.get(r.get("ticker"))
                if sp:
                    r["entry_price"] = sp
                is_deb = k.endswith("|debit")
                ko = k[:-6] if is_deb else k + "|debit"      # the other book's bag (union gate, 2026-11-02)
                q, qo = quotes.get(k), quotes.get(ko)
                if q is not None and q.get("mid") is None:
                    q = None
                if qo is not None and qo.get("mid") is None:
                    qo = None
                w = r.get("spread_width")
                # Mark basis (user 2026-11-19): this row's levels, and so the check mark below, come off
                # the IBKR mark stamped on it when the scan snapped; a row with no stamp stays on the smile.
                if getattr(ec, "TARGET_BASIS", "model") == "mark" and isinstance(r.get("credit_targets"), dict):
                    _m5 = (q or {}).get("mark5")           # refreshed every 5 minutes, frozen in between
                    _tm = _mark_basis(r, r["credit_targets"], _m5 if _m5 is not None else r.get("snap_mark"))
                    r["credit_targets"] = _tm if _tm is not r["credit_targets"] else {**_tm, "basis": "model_fallback"}
                # Best-book star (user 2026-11-02: 'just show star when one is the best price'): the two
                # sites' SHOWN prices, whatever each is priced off; a tie stars both. Scan defaults here,
                # the shown live prices overwrite them below.
                def _scan_twin():
                    _tw = r.get("twin_combo_credit_mid")
                    try:
                        if _tw is None or float(_tw) <= 0 or (w and float(_tw) >= float(w) - 1e-9):
                            _tw = r.get("twin_leg_credit")
                            if _tw is not None and _mbw is not None and w:
                                _bwl = sum(abs(float(r.get(a) or 0) - float(r.get(b) or 0))
                                           for a, b in (("par_short_ask", "par_short_bid"), ("par_long_ask", "par_long_bid")))
                                if _bwl > float(_mbw) * float(w) + 1e-9 or not (float(r.get("par_short_bid") or 0) > 0 and float(r.get("par_long_bid") or 0) > 0):
                                    _tw = None
                    except (TypeError, ValueError):
                        _tw = None
                    return _tw
                if not is_deb:
                    r.setdefault("credit_px", r.get("net_credit"))
                    r.setdefault("debit_px", _scan_twin())
                # Like with like (user 2026-11-02: 'put the stars back appropriately'): both bags streamed ->
                # live vs live; neither -> the same scan's credit quote vs twin quote; one live and one
                # scan-old -> no star on either site.
                _qc, _qd = (qo, q) if is_deb else (q, qo)
                if _qc is None and _qd is None:
                    r["best_src"] = "scan"; _best_book(r)
                    continue
                if _qc is None or _qd is None:
                    r["best_src"] = None; r["best_book"] = None
                else:
                    r["best_src"] = "live"
                # Debit site, same logic as the credit site (user 2026-11-02: 'it has to be the same logic
                # as the credit site'): a debit row whose twin bag the stream does not hold is priced LIVE
                # off the credit bag through parity, width - the live credit, instead of the scan's leg
                # mids (VZ 45/45.5 showed a 0.37 debit off a 0.33/0.58 scan leg against the app's 0.28).
                # The gate below still judges the debit book on its own (scan twin verdict).
                # (Parity pricing of unstreamed debit rows was removed the same day -- user: 'PRICE BY
                # DEBIT THEN'. A debit row without a twin stream quote keeps its scan twin price.)
                tg = r.get("credit_targets") or {}
                wa = tg.get("walkaway_credit")
                own_above = other_above = None
                if q is not None:
                    r["combo_bid"], r["combo_ask"] = q["bid"], q["ask"]
                    r["combo_credit_mid"] = q["mid"]
                    r["quoted_credit"] = r["net_credit"] = q["mid"]
                    r["credit_source"] = "stream_parity" if q.get("_parity") else "stream_mid"
                    r["quote_ts"] = q["ts"]
                    # The table renders fill_targets[0] (mmCredit/mmMaxLoss), written by
                    # _enrich_payload before this overlay runs -- leaving it stale showed the
                    # scan credit next to a live quote clock (HD 1.16 vs 1.09, 2026-09-16).
                    if w:
                        r["max_loss"] = round(float(w) - q["mid"], 4)
                        r["fill_targets"] = [{"credit": q["mid"], "max_loss": r["max_loss"]}]
                        r["credit_ratio"] = round(q["mid"] / r["max_loss"], 4) if r["max_loss"] > 0 else None
                    if wa is not None:
                        # The check mark judges the price shown (user 2026-11-02). A debit row is judged on
                        # the debit scale, rounded as the page rounds it: debit at 2dp <= max debit at 2dp.
                        r["quote_ok"] = _book_ok(q, w)
                        own_above = _gate_clears(r, q["mid"], wa) and r["quote_ok"]
                    n += 1
                if r.get("best_src") == "live":
                    r["credit_px"], r["debit_px"] = _qc["mid"], _qd["mid"]
                    _best_book(r)
                if qo is not None and wa is not None:
                    _other_row = {**r, "structure": ("credit" if is_deb else "debit")}
                    other_above = _gate_clears(_other_row, qo["mid"], wa) and _book_ok(qo, w)
                if wa is None:
                    continue
                # Union gate: this book's live verdict, the other book's live verdict when the stream
                # holds it, else each book's verdict from the scan.
                c_scan, d_scan = r.get("credit_above_min"), r.get("debit_above_min")
                if c_scan is None and d_scan is None:
                    c_scan = r.get("above_min")          # payload from before the union gate
                if is_deb:
                    d = own_above if own_above is not None else d_scan
                    c = other_above if other_above is not None else c_scan
                else:
                    c = own_above if own_above is not None else c_scan
                    d = other_above if other_above is not None else d_scan
                c, d = bool(c), bool(d)
                r["credit_above_min"], r["debit_above_min"] = c, d
                r["above_min"] = d if is_deb else c           # its own book (user 2026-11-02)
                r["gate_via"] = "both" if (c and d) else "credit" if c else "debit" if d else None
                if getattr(backtest_config, "SELECTION_MODE", "ground") != "fable":
                    r["qualified"] = bool(r.get("GROUND", 0) >= backtest_config.GROUND_THRESHOLD) and r["above_min"]
                else:
                    # Fable (user 2026-10-01): the scan picks the set, but a pick whose LIVE quote has
                    # fallen below model is no longer fillable -- un-qualify it until the quote recovers.
                    r["qualified"] = bool(r.get("qualified")) and bool(r["above_min"])
        payload["stream_n"] = n
        if getattr(backtest_config, "SELECTION_MODE", "ground") == "fable":
            payload["top_picks"] = [r for r in (payload.get("top_picks") or [])
                                    if r.get("qualified") is not False or r.get("freeze_filler")]
    except Exception as e:
        print(f"[overlay_stream] {e}", flush=True)
        return


def _mark_held(payload: dict) -> None:
    keys = _held_keys()
    shortmap = _held_shorts()
    for lst in (payload.get("ticker") or [], payload.get("top_picks") or []):
        for r in lst:
            try:
                k = (r.get("ticker"), r.get("spread_type"), round(float(r.get("short_strike")), 2),
                     round(float(r.get("long_strike")), 2), str(r.get("expiry_date") or "")[:10])
            except (TypeError, ValueError):
                r["held"] = False; continue
            r["held"] = k in keys
            # Same name and side, different strike (user 2026-09-15): green when the new
            # short sits AWAY from the adverse direction relative to the one already held,
            # red when it has moved WITH the stock -- selling into the move. ABT held short
            # 102C, suggested 103C: the stock ran up, the suggestion followed it, so red.
            if r["held"]:
                r["held_cmp"] = "same"
            else:
                try:
                    shorts = shortmap.get((r.get("ticker"), r.get("spread_type"),
                                           str(r.get("expiry_date") or "")[:10]))
                    if shorts:
                        ks = float(r["short_strike"])
                        ref = max(shorts) if r["spread_type"] == "bear_call" else min(shorts)
                        adverse = (ks > ref) if r["spread_type"] == "bear_call" else (ks < ref)
                        r["held_cmp"] = "same" if ks == ref else ("worse" if adverse else "better")
                    else:
                        r["held_cmp"] = None
                except (TypeError, ValueError, KeyError):
                    r["held_cmp"] = None


def _live_board() -> dict | None:
    """The payload the live tab shows: latest.json, except that once a scan LATER than the
    kept end-of-day board (live_frozen.json, the 15:45 scan) has replaced it on the same day,
    the kept board is served instead, flagged frozen (user 2026-10-05: the 16:00 scan ranks a
    closing market and dropped every ticker). A new day's first scan takes over again. The +
    on the live tab reads through here too, so its row index is the row on screen."""
    payload = _read_json(Path(live_config.RANKED_DIR) / "latest.json")
    if payload is None:
        return None
    payload["frozen"] = False
    keep = _read_json(Path(live_config.RANKED_DIR) / "live_frozen.json")
    ts, kts = str(payload.get("snapshot_ts") or ""), str((keep or {}).get("snapshot_ts") or "")
    if keep and kts and ts[:10] == kts[:10] and ts > kts:
        keep["frozen"] = True
        keep["frozen_at"] = market_hours.shift(str(getattr(live_config, "LIVE_BOARD_FREEZE_AT", "15:45")), kts)
        return keep
    return payload


def _server_now_et() -> str:
    """Server wall clock in ET, naive like snapshot_ts. The live tab times its status dot
    and stale banner off this, never the device clock (user 2026-10-05)."""
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/New_York")).replace(tzinfo=None).isoformat(timespec="seconds")


def _scan_status() -> dict:
    """live/ranked/scan_status.json, written by pull_now_parallel.sh at scan start (scanning
    true) and exit (false) and pushed to Mya each time. A true flag older than 10 minutes is
    reported false: the clearing push failed, and no scan runs that long."""
    st = _read_json(Path(live_config.RANKED_DIR) / "scan_status.json") or {}
    try:
        if st.get("scanning") and time.time() - float(st.get("started_epoch") or 0) > 600:
            st = dict(st, scanning=False, aged_out=True)
    except (TypeError, ValueError):
        st = dict(st, scanning=False)
    return st


@app.route("/api/latest.json")
def latest_json():
    """Return the latest ranked snapshot.

    The live tab keeps refreshing off the latest scan all day (user 2026-09-14:
    "I want to see it keep refreshing for all the picks during the day"). It no
    longer swaps to the 15:01 frozen payload after the freeze -- that record is
    the History tab's job. `?frozen=1` still returns the frozen payload for
    anything that wants the official picks of the day.
    """
    if request.args.get("frozen") == "1" and _is_past_freeze():
        frozen = _frozen_payload_today()
        if frozen is not None:
            frozen["frozen"] = True
            frozen.setdefault("frozen_at", market_hours.shift(live_config.FREEZE_AT))
            # Override baked-in regime with the live one so the subheader
            # tracks the IBKR tick (and the chip + subheader agree).
            frozen["regime"] = current_regime()
            _enrich_payload(frozen)
            _overlay_stream(frozen)
            _mark_held(frozen)
            frozen["server_now"] = _server_now_et()
            frozen["session_close"] = market_hours.close_hhmm()
            return jsonify(frozen)

    payload = _live_board()
    if payload is None:
        return jsonify({
            "snapshot_ts": None,
            "snapshot_file": None,
            "n_candidates": 0,
            "config": None,
            "top_picks": [],
            "ticker": [],
            "regime": current_regime(),
            "week_notice": trading_calendar.week_notice(),
            "expiry_notice": _expiry_notice([]),
            "server_now": _server_now_et(),
            "session_close": market_hours.close_hhmm(),
            "error": "no ranked snapshot found yet — run the fetcher + ranker",
        })
    # Always re-evaluate regime against the freshest data on disk, so the
    # subheader matches the SPY chip even if `latest.json` was baked earlier.
    payload["regime"] = current_regime()
    _enrich_payload(payload)
    _overlay_stream(payload)
    _mark_held(payload)
    payload["scan_status"] = _scan_status()
    payload["server_now"] = _server_now_et()
    payload["session_close"] = market_hours.close_hhmm()
    return jsonify(payload)


@app.route("/api/spy/latest.json")
def spy_latest():
    """Most recent live SPY tick (from local IBKR fetcher). Returns 404
    with an explanatory body if no fetch has been written yet."""
    path = Path(live_config.RANKED_DIR) / "spy_intraday.json"
    payload = _read_json(path)
    if payload is None:
        return jsonify({
            "error": "no SPY intraday snapshot yet — run `python3 -m live.fetch_spy_intraday`",
        }), 404
    return jsonify(payload)


@app.route("/api/actuals/wins.json")
def actuals_wins_json():
    """The Actuals rows the page paints GREEN right now (pct >= ACTUALS_GREEN_PCT), for
    live/win_alert.py on Mya (user 2026-11-10: 'add an alert for the green highlights in actuals ...
    90% or whatever we had it light up green'). Built from the SAME _actuals_view the page renders,
    so an alert can only fire on a row he would see green."""
    rows, _risk, _stream = _actuals_view()
    out = []
    for r in rows:
        if not r.get("pct_green"):
            continue
        p = r.get("pick") or {}
        lm = r.get("last_marked") or {}
        st = p.get("spread_type") or ""
        is_deb = p.get("structure") == "debit"
        label = (("bull call" if st == "bull_put" else "bear put") if is_deb else st.replace("_", " "))
        try:
            w = abs(float(p["short_strike"]) - float(p["long_strike"]))
        except (KeyError, TypeError, ValueError):
            w = None
        out.append({
            "id": r.get("id"), "ticker": p.get("ticker"), "spread_type": st, "label": label,
            "short_strike": p.get("short_strike"), "long_strike": p.get("long_strike"),
            "expiry_date": str(p.get("expiry_date") or "")[:10], "width": w,
            "pct": r.get("pct"), "mark": _px(lm.get("current_mark"), p), "mark_ts": lm.get("ts"),
            "fill": _px(p.get("actual_credit"), p) if p.get("actual_credit") is not None else None,
            "qty": p.get("suggested_qty") or 1, "row_pnl": r.get("row_pnl"),
        })
    return jsonify({"ts": datetime.now().isoformat(timespec="seconds"),
                    "stream_ts": str(_stream.get("ts") or ""), "site": _stores.site(),
                    "green_pct": ACTUALS_GREEN_PCT, "green_pct_after_hours": ACTUALS_GREEN_PCT_AH,
                    "wins": out})


@app.route("/api/notifications/latest")
def notifications_latest():
    """Most recent notification payload. Mya can poll this endpoint, or watch
    the live/notifications/ directory directly."""
    base = Path(live_config.NOTIFICATIONS_DIR)
    if not base.exists():
        return jsonify({"error": "no notifications directory"}), 404
    files = sorted(base.glob("*.json"), reverse=True)
    if not files:
        return jsonify({"error": "no notifications yet"}), 404
    payload = _read_json(files[0])
    if payload is None:
        abort(500)
    payload["_filename"] = files[0].name
    return jsonify(payload)


@app.before_request
def _actuals_lock():
    """Every Actuals write holds the store's lock for the whole request, so neither the Mac's sync
    (actuals_merge.merge_into) nor a second tap can save over it (user 2026-12-17)."""
    if request.method in ("POST", "DELETE") and request.path.startswith("/api/actuals/"):
        try:
            g.actuals_lock = actuals_merge.lock(_actuals_path())
        except TimeoutError:
            return jsonify({"error": "Actuals is busy, try again"}), 503


@app.teardown_request
def _actuals_unlock(_exc=None):
    f = g.pop("actuals_lock", None)
    if f is not None:
        f.close()


@app.route("/api/frozen/<date>.json")
def frozen_by_date(date: str):
    payload = _read_json(Path(live_config.FROZEN_DIR) / f"{date}.json")
    if payload is None:
        abort(404)
    return jsonify(payload)


@app.route("/api/actuals/from_frozen/<date>/<int:index>", methods=["POST"])
def add_actual_from_frozen(date: str, index: int):
    payload = _read_json(Path(live_config.FROZEN_DIR) / f"{date}.json")
    if payload is None:
        abort(404)
    picks = payload.get("top_picks") or []
    if index < 0 or index >= len(picks):
        abort(404)
    pick = _pick_as_shown(picks[index])
    source = {"kind": "frozen", "date": date, "index": index}
    row, added = _save_actual_from_source(
        source,
        pick,
        "history",
        _source_time_from_frozen(payload, pick),
    )
    return jsonify({"ok": True, "added": added, "actual": row})


@app.route("/api/actuals/from_snapshot/<date>/<hhmm>/<int:index>", methods=["POST"])
def add_actual_from_snapshot(date: str, hhmm: str, index: int):
    _payload, scan = _find_snapshot_scan(date, hhmm)
    if scan is None:
        abort(404)
    picks = scan.get("picks") or []
    if index < 0 or index >= len(picks):
        abort(404)
    # The Snap + saves the scan's own quote, the credit the row had when it snapped (user
    # 2026-10-29: NFLX 62/61 snapped 15:16 at 0.475 and Actuals showed the 15:17 stream mid 0.49).
    # This reverses the 2026-10-22 overlay for Snap rows only; History and Live keep _pick_as_shown.
    pick = _json_clone(picks[index])
    # ...and the credit saved is the one the Snap row's P&L books at (credit_basis.entry_credit:
    # model x FILL_MULT), not the raw scan quote: GE 312.5/310 at 14:46 had a 2.58/4.30 short leg,
    # so its leg-mid "quote" was 1.63 against a 1.17 book (user: "no way that GE was 1.63").
    _booked = credit_basis.entry_credit({k: v for k, v in pick.items() if k != "actual_credit"})
    if _booked and _booked > 0:
        _apply_quote(pick, round(float(_booked), 4), "snap_booked")
    source = {"kind": "snapshot", "date": date, "hhmm": hhmm, "index": index}
    row, added = _save_actual_from_source(
        source,
        pick,
        "snapshots",
        f"{hhmm[:2]}:{hhmm[2:]}" if len(hhmm) == 4 else hhmm,
    )
    return jsonify({"ok": True, "added": added, "actual": row})


@app.route("/api/actuals/from_live/<int:index>", methods=["POST"])
def add_actual_from_live(index: int):
    """The + on the live tab (user 2026-09-15). Index is the row's position in
    /api/latest.json's `ticker` list. If the same pick was captured by
    snapshot_picks (every qualified pick of a scan is), the row is saved through
    the snapshot path so marks and settlement attach as usual; otherwise it is
    saved as kind "live" with the full ranked row -- displays and takes a typed
    fill, but nothing tracks or settles it. ?dry=1 returns the resolved source
    without saving."""
    payload = _live_board()
    # Overlay the live stream exactly as /api/latest.json does before picking the
    # row. Without it the + saved the SCAN's credit while the page displayed the
    # streamed one: EOG 143/142 on 2026-09-23 showed 0.53 (stream_mid) and was
    # saved at 0.43 (leg_mid from the scan), taking its fill targets with it.
    # What gets stored has to be what he was looking at.
    if payload:
        _overlay_stream(payload)
    rows = (payload or {}).get("ticker") or []
    if index < 0 or index >= len(rows):
        abort(404)
    pick = rows[index]
    ident = _pick_identity(pick)
    snap = str(payload.get("snapshot_file") or "")
    date = str(payload.get("snapshot_ts") or "")[:10]
    hhmm = Path(snap).stem if snap else str(payload.get("snapshot_ts") or "")[11:16].replace(":", "")
    source, label, stime = None, "live", None
    # Link to the snapshot record ONLY when the capture is from THIS scan (same
    # snapshot_ts). 2026-09-15: matching by identity across earlier scans saved an
    # hour-old CSX pick (13:01 quote 0.275) for a + pressed on the 14:01 row (0.20).
    # The pick saved is always the live row the user was looking at.
    ip = _read_json(Path(live_config.ROOT_DIR) / "intraday_picks" / f"{date}.json") or {}
    cur_ts = str(payload.get("snapshot_ts") or "")
    for scan in reversed(ip.get("scans") or []):
        if str(scan.get("snapshot_ts") or "") != cur_ts:
            continue
        for j, q in enumerate(scan.get("picks") or []):
            if _pick_identity(q) == ident:
                source = {"kind": "snapshot", "date": date, "hhmm": str(scan.get("hhmm")), "index": j}
                label, stime = "snapshots", f"{str(scan.get('hhmm'))[:2]}:{str(scan.get('hhmm'))[2:]}"
                break
        break
    if source is None:
        source = {"kind": "live", "date": date, "hhmm": hhmm, "index": index}
        stime = f"{hhmm[:2]}:{hhmm[2:]}" if len(hhmm) == 4 else hhmm
    if request.args.get("dry") == "1":
        return jsonify({"ok": True, "dry": True, "source": source, "ticker": pick.get("ticker")})
    row, added = _save_actual_from_source(source, pick, label, stime)
    return jsonify({"ok": True, "added": added, "actual": row, "source": source})


@app.route("/api/actuals/<path:trade_id>", methods=["DELETE"])
def delete_actual(trade_id: str):
    store = _actuals_store()
    before = len(store.get("trades") or [])
    store["trades"] = [t for t in store.get("trades") or [] if t.get("id") != trade_id]
    if len(store["trades"]) == before:
        abort(404)
    # Tombstone (2026-10-14): upload_to_mya.sh unions the mini's copy with Mya's, so a
    # removal with no record came back on the next scan's upload (UPS re-appeared after X).
    if trade_id not in (store.setdefault("deleted", [])):
        store["deleted"].append(trade_id)
    store["updated_at"] = datetime.now().isoformat(timespec="seconds")
    _atomic_write_json(_actuals_path(), store)
    return jsonify({"ok": True, "removed": trade_id})


@app.route("/api/actuals/<path:trade_id>/close", methods=["POST"])
def close_actual(trade_id: str):
    """X -> Closed (user 2026-11-05): grey the row and lock its P&L as is. Stores what the page
    shows at the click -- P&L per contract, mark, spot -- on the trade; carried across the Mac/Mya
    sync like the fill (upload_to_mya USER_KEYS). The stream, marker, tracker and settlement skip
    closed rows."""
    rows, _, _ = _actuals_view()
    row = next((r for r in rows if r.get("id") == trade_id), None)
    if row is None:
        abort(404)
    if row.get("closed"):
        return jsonify({"error": "already closed"}), 400
    if row.get("row_pnl") is None:
        return jsonify({"error": "no mark on this row yet, nothing to lock"}), 400
    q = max(1, int((row.get("pick") or {}).get("suggested_qty") or 1))
    lm = row.get("last_marked") or {}
    lt = row.get("last_track") or {}
    closed = {"at": datetime.now().isoformat(timespec="seconds"),
              "pnl_per_contract": round(float(row["row_pnl"]) / q, 2), "qty": q,
              "mark": lm.get("current_mark"), "mark_basis": lm.get("mark_basis"),
              "spot": lt.get("underlying_price")}
    store = _actuals_store()
    trade = next((t for t in store.get("trades") or [] if t.get("id") == trade_id), None)
    if trade is None:
        abort(404)
    trade["closed"] = closed
    store["updated_at"] = datetime.now().isoformat(timespec="seconds")
    _atomic_write_json(_actuals_path(), store)
    return jsonify({"ok": True, "id": trade_id, "closed": closed})


@app.route("/api/actuals/<path:trade_id>/reopen", methods=["POST"])
def reopen_actual(trade_id: str):
    """Undo a close. The key is set to None, not removed: the Mac/Mya merge copies the key when
    present, so a removed key would let the Mac's copy bring the close back on the next upload."""
    store = _actuals_store()
    trade = next((t for t in store.get("trades") or [] if t.get("id") == trade_id), None)
    if trade is None:
        abort(404)
    trade["closed"] = None
    store["updated_at"] = datetime.now().isoformat(timespec="seconds")
    _atomic_write_json(_actuals_path(), store)
    return jsonify({"ok": True, "id": trade_id, "closed": None})


@app.route("/api/actuals/<path:trade_id>/exit", methods=["POST"])
def set_actual_exit(trade_id: str):
    """Closed row: the price he really exited at (user 2026-11-12: "for closed trades in actuals you need
    to let me edit the mark so i can enter my true exit price and adjust the P&L accordingly").
    Body {"exit": 1.35} in the store's basis (the page posts width - debit for a debit row, as the fill
    edit does) or {"exit": null} to go back to the mark locked at the click. P&L per contract =
    (fill - exit) x 100 in credit terms, which is (exit - fill) x 100 as he reads a debit; the modelled
    credit stands in when no fill was typed. Lives inside the trade's "closed" dict, so the Mac/Mya
    merge carries it with the close (upload_to_mya USER_KEYS)."""
    body = request.get_json(silent=True) or {}
    raw = body.get("exit")
    store = _actuals_store()
    trade = next((t for t in store.get("trades") or [] if t.get("id") == trade_id), None)
    if trade is None:
        abort(404)
    cl = trade.get("closed")
    if not isinstance(cl, dict):
        return jsonify({"error": "row is not closed"}), 400
    pick = trade.get("pick") or {}
    try:
        w = abs(float(pick["short_strike"]) - float(pick["long_strike"]))
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "spread width unknown for this pick"}), 400
    if raw in (None, ""):
        if "locked_pnl_per_contract" in cl:                      # back to the mark locked at the click
            cl["pnl_per_contract"] = cl.pop("locked_pnl_per_contract")
            cl["mark"] = cl.pop("locked_mark", None)
            cl["mark_basis"] = cl.pop("locked_mark_basis", None)
        cl.pop("exit", None)
    else:
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return jsonify({"error": "exit must be numeric or null"}), 400
        if val < 0 or val > w:
            return jsonify({"error": f"exit must be between 0 and the width {w:g}"}), 400
        entry = (trade.get("actual_credit") if trade.get("actual_credit") is not None else pick.get("actual_credit"))
        if entry is None:
            entry = pick.get("net_credit") or pick.get("entry_credit")
        if entry is None:
            return jsonify({"error": "no fill or modelled credit on this row"}), 400
        if "locked_pnl_per_contract" not in cl:
            cl["locked_pnl_per_contract"] = cl.get("pnl_per_contract")
            cl["locked_mark"] = cl.get("mark")
            cl["locked_mark_basis"] = cl.get("mark_basis")
        cl["exit"] = cl["mark"] = round(val, 4)
        cl["mark_basis"] = "exit"
        cl["pnl_per_contract"] = round((float(entry) - val) * 100, 2)
    store["updated_at"] = datetime.now().isoformat(timespec="seconds")
    _atomic_write_json(_actuals_path(), store)
    return jsonify({"ok": True, "id": trade_id, "exit": cl.get("exit"),
                    "pnl_per_contract": cl.get("pnl_per_contract")})


@app.route("/api/actuals/<path:trade_id>/qty", methods=["POST"])
def set_actual_trade_qty(trade_id: str):
    """Set the number of contracts on an Actuals trade (user 2026-11-02). Body: {"qty": 2}. Stored on
    the trade (survives the pick being re-read from its source) and carried across the Mac/Mya sync
    like the fill (upload_to_mya USER_KEYS)."""
    body = request.get_json(silent=True) or {}
    try:
        q = int(body.get("qty"))
    except (TypeError, ValueError):
        return jsonify({"error": "qty must be an integer"}), 400
    if q < 1 or q > 999:
        return jsonify({"error": "qty must be between 1 and 999"}), 400
    store = _actuals_store()
    trade = next((t for t in store.get("trades") or [] if t.get("id") == trade_id), None)
    if trade is None:
        abort(404)
    trade["qty"] = q
    trade.setdefault("pick", {})["suggested_qty"] = q
    store["updated_at"] = datetime.now().isoformat(timespec="seconds")
    _atomic_write_json(_actuals_path(), store)
    return jsonify({"ok": True, "id": trade_id, "qty": q})


@app.route("/api/actuals/<path:trade_id>/actual_credit", methods=["POST"])
def set_actual_trade_credit(trade_id: str):
    """Set or clear the real fill credit on an Actuals trade.

    Body: {"actual_credit": 0.42} or {"actual_credit": null} to clear.

    Mirrors /api/frozen/<date>/<ticker>/actual_credit but writes to the
    actuals store instead of a frozen file, because an actuals row may come
    from a snapshot scan that has no frozen file at all. Stored on the trade's
    own pick so it survives the row being re-read from its source each render.
    """
    body = request.get_json(silent=True) or {}
    raw = body.get("actual_credit")
    if raw in (None, ""):
        new_val = None
    else:
        try:
            new_val = float(raw)
        except (TypeError, ValueError):
            return jsonify({"error": "actual_credit must be numeric or null"}), 400

    store = _actuals_store()
    trade = next((t for t in store.get("trades") or [] if t.get("id") == trade_id), None)
    if trade is None:
        abort(404)

    pick = trade.setdefault("pick", {})
    mid_credit = float(pick.get("net_credit") or pick.get("entry_credit") or 0)
    mid_ml = float(pick.get("max_loss") or 0)
    spread_w = float(pick.get("spread_width") or (mid_credit + mid_ml) or 0)
    if spread_w <= 0:
        return jsonify({"error": "spread width unknown for this pick"}), 400

    if new_val is None:
        trade.pop("actual_credit", None)
        trade.pop("actual_max_loss", None)
        pick.pop("actual_credit", None)
        pick.pop("actual_max_loss", None)
    else:
        if new_val <= 0 or new_val >= spread_w:
            return jsonify({"error": f"actual_credit must be between 0 and spread width {spread_w}"}), 400
        trade["actual_credit"] = pick["actual_credit"] = round(new_val, 4)
        trade["actual_max_loss"] = pick["actual_max_loss"] = round(spread_w - new_val, 4)

    store["updated_at"] = datetime.now().isoformat(timespec="seconds")
    _atomic_write_json(_actuals_path(), store)
    return jsonify({"ok": True, "id": trade_id,
                    "actual_credit": trade.get("actual_credit"),
                    "actual_max_loss": trade.get("actual_max_loss")})


@app.route("/api/frozen/<date>/<ticker>/actual_credit", methods=["POST"])
def set_actual_credit(date: str, ticker: str):
    """Set or clear the actual broker fill credit for a frozen pick.

    Body: {"actual_credit": 2.80}  or  {"actual_credit": null}  to clear.
    Updates pick.actual_credit + actual_max_loss. If the day is settled,
    also recomputes outcome.results[ticker].actual_pnl_per_* and the
    day-level outcome.total_pnl_per_contract_actual.
    """
    body = request.get_json(silent=True) or {}
    raw = body.get("actual_credit")
    if raw in (None, ""):
        new_val = None
    else:
        try:
            new_val = float(raw)
        except (TypeError, ValueError):
            return jsonify({"error": "actual_credit must be numeric or null"}), 400

    fp = Path(live_config.FROZEN_DIR) / f"{date}.json"
    if not fp.exists():
        abort(404)
    payload = _read_json(fp)
    if payload is None:
        return jsonify({"error": "could not read frozen file"}), 500

    picks = payload.get("top_picks") or []
    target = next((p for p in picks if p.get("ticker") == ticker), None)
    if target is None:
        abort(404)

    mid_credit = float(target.get("net_credit") or 0)
    mid_ml = float(target.get("max_loss") or 0)
    spread_w = mid_credit + mid_ml
    if spread_w <= 0:
        return jsonify({"error": "spread width unknown for this pick"}), 400

    if new_val is None:
        target.pop("actual_credit", None)
        target.pop("actual_max_loss", None)
    else:
        if new_val <= 0 or new_val >= spread_w:
            return jsonify({"error": f"actual_credit must be between 0 and spread width {spread_w}"}), 400
        target["actual_credit"] = round(new_val, 4)
        target["actual_max_loss"] = round(spread_w - new_val, 4)

    outcome = payload.get("outcome")
    if outcome and isinstance(outcome.get("results"), dict):
        results = outcome["results"]
        row = results.get(ticker)
        if row is not None:
            spot = row.get("underlying_price")
            stype = target.get("spread_type")
            ss = float(target.get("short_strike") or 0)
            ls = float(target.get("long_strike") or 0)
            if new_val is None or spot is None or stype is None or ss == 0 or ls == 0:
                row.pop("actual_pnl_per_share", None)
                row.pop("actual_pnl_per_contract", None)
            else:
                actual_ml = spread_w - new_val
                # Settled against the expiry close -> canon settlement.
                actual_pps = spreads.settle_pnl(float(spot), ss, ls,
                                                float(new_val), actual_ml, stype)
                row["actual_pnl_per_share"] = round(float(actual_pps), 4)
                row["actual_pnl_per_contract"] = round(float(actual_pps) * 100, 2)

        any_actual = False
        total_actual = 0.0
        for p in picks:
            tk = p.get("ticker")
            r = results.get(tk) or {}
            ap = r.get("actual_pnl_per_contract")
            if ap is not None:
                total_actual += float(ap)
                any_actual = True
            else:
                theo = r.get("pnl_per_contract")
                if theo is not None:
                    total_actual += float(theo)
        if any_actual:
            outcome["total_pnl_per_contract_actual"] = round(total_actual, 2)
        else:
            outcome.pop("total_pnl_per_contract_actual", None)

    _atomic_write_json(fp, payload)
    return jsonify({
        "ok": True,
        "actual_credit": target.get("actual_credit"),
        "actual_max_loss": target.get("actual_max_loss"),
    })


def main() -> int:
    # Env-var overrides for production (e.g., Mya bind 0.0.0.0:8080).
    host = os.environ.get("WEBAPP_HOST", live_config.WEBAPP_HOST)
    port = int(os.environ.get("WEBAPP_PORT", live_config.WEBAPP_PORT))
    app.run(host=host, port=port, debug=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
