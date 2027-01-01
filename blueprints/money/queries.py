"""The panels on the Money Machine screen. Read-only."""
import datetime as dt
import math
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from money_machine.config import (
    DATA_CAP_USD, LLM_DAY_CAP_USD, LLM_MONTH_CAP_USD, LLM_WARN_FRACTION, SPCX_UNLOCKS)
from money_machine.trades import MONTH_NAMES, cost_basis

from blueprints.money.calendar import (
    countdown, deadline_label, deadline_manila, exit_session, is_session,
    next_entry_session, session_close, session_label, session_open, sessions_after)

MANILA = ZoneInfo("Asia/Manila")
ET = ZoneInfo("America/New_York")

# Header dots, in the order the screen shows them. Other jobs (grade, fred)
# still record rows; a red one of those is added so it isn't hidden.
HEADER_JOBS = ("prices", "edgar", "extract", "signals", "brief", "intraday")
JOB_DUE = {
    "prices": dt.time(16, 30),
    "grade": dt.time(16, 30),
    "edgar": dt.time(17, 0),
    "fred": dt.time(17, 0),
    "fundamentals": dt.time(17, 0),
    "extract": dt.time(17, 30),
    "signals": dt.time(18, 0),
    "brief": dt.time(18, 15),
}
SIGNAL_ORDER = ("manual", "baseline_coin", "baseline_mom20")
TOO_EARLY = 20


def _now(now):
    if now is None:
        return dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=dt.timezone.utc)
    return now


def _num(value):
    if value is None:
        return None
    if isinstance(value, Decimal):
        return float(value)
    return value


def manila_today(now=None):
    return _now(now).astimezone(MANILA).date()


def _last_due(job, now):
    """The most recent ET moment this job should already have finished. None if never due."""
    clock = JOB_DUE.get(job)
    if clock is None:
        return None
    now_et = _now(now).astimezone(ET)
    for back in range(0, 12):
        day = now_et.date() - dt.timedelta(days=back)
        if not is_session(day):
            continue
        due = dt.datetime.combine(day, clock, ET)
        if due <= now_et:
            return due
    return None


def _dot(latest, due):
    """green / yellow / red / grey, plus the hover text."""
    if latest is None:
        if due is None:
            return "grey", "No run yet."
        return "yellow", "No successful run yet. One was due " + due.strftime("%a %H:%M ET") + "."
    status = latest["status"]
    message = (latest["message"] or "").strip()
    started = latest["started_at"]
    if status == "error":
        return "red", message or "Last run failed."
    if status == "running":
        return "yellow", "Running."
    # ok
    if due is not None and started < due:
        return "yellow", "Last success was before the run due " + due.strftime("%a %H:%M ET") + "."
    hover = "OK"
    if message:
        hover = message
    elif latest["finished_at"] is not None:
        hover = "OK " + latest["finished_at"].astimezone(ET).strftime("%a %H:%M ET")
    return "green", hover


def status_bar(conn, now=None):
    now = _now(now)
    with conn.cursor() as cur:
        cur.execute(
            """SELECT DISTINCT ON (job) job, status, started_at, finished_at, message
                 FROM mm.job_runs
                ORDER BY job, started_at DESC""")
        latest = {row["job"]: row for row in cur.fetchall()}
    names = list(HEADER_JOBS)
    for job, row in latest.items():
        if job not in names and row["status"] == "error":
            names.append(job)
    dots = []
    for job in names:
        if job == "intraday":
            color, hover = intraday_dot(conn, now)
        else:
            color, hover = _dot(latest.get(job), _last_due(job, now))
        dots.append({"job": job, "color": color, "title": hover})
    return dots


def intraday_dot(conn, now=None):
    """Grey off-session or when the board is off. Green when the newest live bar is fresh."""
    now = _now(now)
    now_et = now.astimezone(ET)
    day = now_et.date()
    if not is_session(day):
        return "grey", "NYSE closed"
    opened = session_open(day).astimezone(ET)
    closed = session_close(day).astimezone(ET)
    if not (opened <= now_et < closed):
        return "grey", "NYSE closed"
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM mm.settings WHERE key = 'turns_power'")
            row = cur.fetchone()
    except Exception:
        return "grey", "off"
    if row is not None and row["value"] in (False, "false"):
        return "grey", "off"
    with conn.cursor() as cur:
        cur.execute(
            """SELECT max(ts) AS ts FROM mm.bars_1m
                WHERE feed = 'iex' AND ts >= %s AND ts < %s""",
            (opened, closed))
        newest = cur.fetchone()["ts"]
    if newest is None:
        if now_et < opened + dt.timedelta(minutes=3):
            return "grey", "waiting for the first bar"
        return "red", "No live bar yet"
    bar_end = newest.astimezone(ET) + dt.timedelta(minutes=1)
    age = now_et - bar_end
    label = bar_end.astimezone(MANILA).strftime("%I:%M:%S %p").lstrip("0") + " Manila"
    if age < dt.timedelta(minutes=3):
        return "green", f"live, newest bar {label}"
    return "red", f"newest bar {label} is late"


def _llm_refused(conn, now):
    """True when the spend guard logged a refusal today or this month (Manila)."""
    today = manila_today(now)
    month_start = today.replace(day=1)
    with conn.cursor() as cur:
        cur.execute(
            """SELECT 1 FROM mm.job_runs
                WHERE status = 'error'
                  AND message ILIKE 'LLM %%cap reached%%'
                  AND started_at >= %s
                LIMIT 1""",
            (dt.datetime.combine(month_start, dt.time.min, MANILA),))
        return cur.fetchone() is not None


def spend_line(conn, now=None):
    now = _now(now)
    today = manila_today(now)
    month_start = today.replace(day=1)
    with conn.cursor() as cur:
        cur.execute(
            """SELECT category,
                      COALESCE(SUM(usd) FILTER (WHERE spent_on >= %s), 0) AS month_usd,
                      COALESCE(SUM(usd) FILTER (WHERE spent_on = %s), 0) AS today_usd
                 FROM mm.spend
                WHERE category IN ('data', 'llm') AND spent_on >= %s
                GROUP BY category""",
            (month_start, today, month_start))
        rows = {row["category"]: row for row in cur.fetchall()}
    data = rows.get("data", {}).get("month_usd", 0) or 0
    llm_month = rows.get("llm", {}).get("month_usd", 0) or 0
    llm_today = rows.get("llm", {}).get("today_usd", 0) or 0
    refused = _llm_refused(conn, now)
    hot = (float(llm_today) >= LLM_WARN_FRACTION * LLM_DAY_CAP_USD
           or float(llm_month) >= LLM_WARN_FRACTION * LLM_MONTH_CAP_USD)
    if refused:
        level = "red"
    elif hot:
        level = "yellow"
    else:
        level = "ok"
    return {
        "data": _num(data), "data_cap": DATA_CAP_USD,
        "llm_today": _num(llm_today), "llm_day_cap": LLM_DAY_CAP_USD,
        "llm_month": _num(llm_month), "llm_month_cap": LLM_MONTH_CAP_USD,
        "level": level,
    }


def next_lock(now=None):
    now = _now(now)
    entry = next_entry_session(now)
    deadline = deadline_manila(entry)
    return {
        "entry_session": entry.isoformat(),
        "entry_label": session_label(entry),
        "weekday": entry.strftime("%A"),
        "deadline_manila": deadline.isoformat(),
        "deadline_label": deadline_label(deadline),
        "countdown": countdown(deadline, now),
    }


def open_calls(conn, now=None):
    now = _now(now)
    with conn.cursor() as cur:
        cur.execute(
            """SELECT p.id, p.symbol, p.horizon, p.direction, p.confidence,
                      p.entry_session, p.rationale,
                      e.open  AS entry_open,
                      l.close AS last_close,
                      l.session AS last_session
                 FROM mm.predictions p
                 LEFT JOIN mm.prices_daily e
                   ON e.symbol = p.symbol AND e.session = p.entry_session
                 LEFT JOIN LATERAL (
                   SELECT close, session FROM mm.prices_daily
                    WHERE symbol = p.symbol ORDER BY session DESC LIMIT 1
                 ) l ON true
                WHERE p.signal IN (SELECT name FROM mm.signals WHERE family = 'manual')
                  AND p.graded_at IS NULL
                ORDER BY p.entry_session, p.symbol""")
        rows = cur.fetchall()
    out = []
    for row in rows:
        item = {
            "id": row["id"],
            "symbol": row["symbol"],
            "horizon": row["horizon"],
            "direction": row["direction"],
            "confidence": _num(row["confidence"]),
            "entry_session": row["entry_session"].isoformat(),
            "entry_label": session_label(row["entry_session"]),
            "rationale": row["rationale"],
        }
        if row["entry_open"] is None:
            deadline = deadline_manila(row["entry_session"])
            item["state"] = "locked"
            item["locks_at"] = session_label(row["entry_session"]) + ", " + deadline_label(deadline) + " Manila"
        else:
            exit_day = exit_session(row["entry_session"], row["horizon"])
            last = row["last_session"]
            mark = None
            if row["last_close"] is not None and row["entry_open"]:
                mark = float(row["direction"]) * (float(row["last_close"]) / float(row["entry_open"]) - 1)
            item.update(
                state="open",
                mark=mark,
                mark_label="unofficial, as of last close.",
                last_session=None if last is None else last.isoformat(),
                days_left=row["horizon"] if last is None else sessions_after(last, exit_day),
                exit_session=exit_day.isoformat(),
            )
        out.append(item)
    return out


def _tstat(means):
    """t on the daily means. None when there is nothing to divide by."""
    values = [m for m in means if m is not None]
    n = len(values)
    if n < 2:
        return None
    avg = sum(values) / n
    var = sum((v - avg) ** 2 for v in values) / (n - 1)
    sd = math.sqrt(var)
    se = sd / math.sqrt(n)
    if se == 0:
        return None
    return round(avg / se, 2)


def _pack(rows, value_key, hit_key):
    """One scoreboard row per signal × horizon, from per-prediction rows."""
    groups = {}
    for row in rows:
        key = (row["signal"], row["horizon"])
        groups.setdefault(key, []).append(row)
    packed = []
    for (signal, horizon), items in groups.items():
        by_day = {}
        for item in items:
            by_day.setdefault(item["entry_session"], []).append(item)
        day_means = []
        hits = 0
        counted = 0
        for day, day_items in by_day.items():
            usable = [it for it in day_items if it[value_key] is not None]
            if not usable:
                continue
            day_means.append(sum(it[value_key] for it in usable) / len(usable))
            for it in usable:
                counted += 1
                if it[hit_key]:
                    hits += 1
        days = len(day_means)
        packed.append({
            "signal": signal,
            "horizon": horizon,
            "predictions": counted,
            "days": days,
            "hit_rate": None if not counted else round(hits / counted, 3),
            "mean_signed_excess": None if not day_means else round(sum(day_means) / len(day_means), 5),
            "t_stat": _tstat(day_means),
            "too_early": days < TOO_EARLY,
        })
    return packed


def _nonoverlapping(rows, value_key):
    """t-stat using entry days at least 20 sessions apart. 20-day calls only."""
    out = {}
    buckets = {}
    for row in rows:
        if row["horizon"] != 20 or row[value_key] is None:
            continue
        buckets.setdefault(row["signal"], {}).setdefault(row["entry_session"], []).append(row[value_key])
    for signal, days in buckets.items():
        kept = []
        last = None
        for day in sorted(days):
            if last is not None and sessions_after(last, day) < 20:
                continue
            values = days[day]
            kept.append(sum(values) / len(values))
            last = day
        out[signal] = _tstat(kept)
    return out


def scoreboard(conn):
    with conn.cursor() as cur:
        cur.execute(
            """SELECT name, description, status FROM mm.signals
                WHERE status <> 'retired' ORDER BY name""")
        signals = cur.fetchall()
        cur.execute(
            """SELECT p.signal, p.horizon, p.entry_session, i.illiquid,
                      (p.direction * p.ret) AS signed_ret,
                      (p.direction * p.ret) > 0 AS hit_abs,
                      p.direction * (p.ret - p.ret_spy) AS signed_excess_spy,
                      (p.direction * (p.ret - p.ret_spy)) > 0 AS hit_spy,
                      p.direction * (p.ret - p.ret_sector) AS signed_excess_sector,
                      (p.direction * (p.ret - p.ret_sector)) > 0 AS hit_sector
                 FROM mm.predictions p
                 JOIN mm.instruments i ON i.symbol = p.symbol
                WHERE p.graded_at IS NOT NULL""")
        graded = []
        for row in cur.fetchall():
            graded.append({k: (float(v) if isinstance(v, Decimal) else v) for k, v in row.items()})
    liquid = [r for r in graded if not r["illiquid"]]
    illiquid = [r for r in graded if r["illiquid"]]
    modes = {
        "abs": ("signed_ret", "hit_abs"),
        "spy": ("signed_excess_spy", "hit_spy"),
        "sector": ("signed_excess_sector", "hit_sector"),
    }

    def board(rows):
        built = {mode: _pack(rows, *keys) for mode, keys in modes.items()}
        nonoverlap = {mode: _nonoverlapping(rows, keys[0]) for mode, keys in modes.items()}
        return built, nonoverlap

    main, nonoverlap = board(liquid)
    side, _side_t = board(illiquid)
    order = {name: i for i, name in enumerate(SIGNAL_ORDER)}
    signal_rows = sorted(signals, key=lambda s: (order.get(s["name"], 100), s["name"]))
    return {
        "signals": [{"name": s["name"], "description": s["description"], "status": s["status"]}
                    for s in signal_rows],
        "boards": main,
        "illiquid": side,
        "t_stat_nonoverlap": nonoverlap,
        "too_early_days": TOO_EARLY,
    }


def thesis(conn, now=None):
    today = manila_today(now)
    with conn.cursor() as cur:
        cur.execute(
            """SELECT c.id, c.thesis, c.metric, c.baseline, c.baseline_on,
                      c.target, c.target_on, c.note,
                      v.value AS latest, v.as_of AS latest_on
                 FROM mm.checkpoints c
                 LEFT JOIN LATERAL (
                   SELECT value, as_of FROM mm.checkpoint_values
                    WHERE checkpoint_id = c.id ORDER BY as_of DESC LIMIT 1
                 ) v ON true
                ORDER BY c.thesis, c.id""")
        rows = cur.fetchall()
    items = []
    for row in rows:
        baseline, target = row["baseline"], row["target"]
        expected = actual = None
        state = "no reading"
        if row["baseline_on"] and row["target_on"] and target is not None and baseline is not None:
            span = (row["target_on"] - row["baseline_on"]).days or 1
            elapsed = (min(today, row["target_on"]) - row["baseline_on"]).days
            expected = max(0.0, min(1.0, elapsed / span))
            if row["latest"] is not None and target != baseline:
                actual = float(row["latest"] - baseline) / float(target - baseline)
                state = "on pace" if actual + 1e-9 >= expected else "behind"
        items.append({
            "thesis": row["thesis"],
            "metric": row["metric"],
            "baseline": _num(baseline),
            "baseline_on": None if row["baseline_on"] is None else row["baseline_on"].isoformat(),
            "target": _num(target),
            "target_on": None if row["target_on"] is None else row["target_on"].isoformat(),
            "latest": _num(row["latest"]),
            "latest_on": None if row["latest_on"] is None else row["latest_on"].isoformat(),
            "note": row["note"],
            "expected": expected,
            "actual": actual,
            "state": state,
        })
    upcoming = []
    nxt = None
    for text in SPCX_UNLOCKS:
        day = dt.date.fromisoformat(text)
        upcoming.append(text)
        if nxt is None and day >= today:
            nxt = text
    return {"checkpoints": items, "spcx_unlocks": upcoming, "spcx_next": nxt}


_ACTION_LABELS = {"sell": "sell", "buy_to_close": "buy to close"}


def _trade_row(r):
    local = r["traded_at"].astimezone(MANILA)
    what = " ".join(x for x in (r["order_type"], _ACTION_LABELS.get(r["action"], r["action"])) if x)
    return {
        "on": local.date().isoformat(),
        "label": f"{local:%b} {local.day}, {local:%Y}",
        "time": local.strftime("%I:%M %p").lstrip("0"),
        "symbol": r["symbol"],
        "what": what,
        "cohort": r["cohort"],
        "quantity": _num(r["quantity"]),
        "price": None if r["price"] is None else float(Decimal(r["price"]).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "gain": _num(r["realized_gain"]),
        "gain_pct": _num(r["gain_pct"]),
        "cost_basis": _num(cost_basis(r["action"], r["quantity"], r["price"],
                                      r["realized_gain"], r.get("gain_pct"))),
    }


def _row_basis(r):
    """Cost basis already on the row, or reconstructed from qty/price or the %."""
    if r.get("cost_basis") not in (None, 0):
        return r["cost_basis"]
    basis = cost_basis(r.get("action"), r.get("quantity"), r.get("price"),
                       r.get("gain"), r.get("gain_pct"))
    return None if basis is None else float(basis)


def _mean(values):
    return None if not values else sum(values) / len(values)


def _summary(rows):
    """Count, total, win rate, averages, payoff and size of one cohort's trades.

    New is recomputed from the rows on every page load; Old uses the same
    function on a fixed set of trades. Averages skip a trade that has no
    figure rather than inventing one."""
    empty = {"count": 0, "total": 0.0, "wins": 0, "losses": 0, "win_rate": None,
             "best": None, "worst": None, "first_on": None, "last_on": None,
             "avg_win": None, "avg_win_pct": None, "avg_loss": None, "avg_loss_pct": None,
             "payoff": None, "breakeven_win_rate": None,
             "avg_size_wins": None, "avg_size_losses": None, "largest_loss_share": None}
    if not rows:
        return empty
    gains = [r["gain"] for r in rows]
    win_rows = [r for r in rows if r["gain"] > 0]
    loss_rows = [r for r in rows if r["gain"] < 0]
    best = max(rows, key=lambda r: r["gain"])
    worst = min(rows, key=lambda r: r["gain"])
    pick = lambda r: {"symbol": r["symbol"], "gain": r["gain"], "on": r["on"]}   # noqa: E731

    def pcts(group):
        out = []
        for r in group:
            if r.get("gain_pct") is not None:
                out.append(r["gain_pct"])
                continue
            basis = _row_basis(r)
            if basis:
                out.append(r["gain"] / basis * 100)
        return out

    def sizes(group):
        return [b for b in (_row_basis(r) for r in group) if b]

    avg_win = _mean([r["gain"] for r in win_rows])
    avg_loss = _mean([r["gain"] for r in loss_rows])
    payoff = breakeven = None
    if avg_win and avg_loss:                          # both nonzero; avg_loss is negative
        payoff = avg_win / abs(avg_loss)
        breakeven = abs(avg_loss) / (avg_win + abs(avg_loss))
    loss_total = sum(r["gain"] for r in loss_rows)     # negative, or 0
    largest_share = None
    if loss_total:
        largest_share = min(r["gain"] for r in loss_rows) / loss_total   # both negative -> 0..1
    rnd = lambda v, n=2: None if v is None else round(v, n)              # noqa: E731
    return {
        "count": len(rows), "total": round(sum(gains), 2),
        "wins": len(win_rows), "losses": len(loss_rows),
        "win_rate": len(win_rows) / len(rows),
        "best": pick(best), "worst": pick(worst),
        "first_on": min(r["on"] for r in rows), "last_on": max(r["on"] for r in rows),
        "avg_win": rnd(avg_win), "avg_win_pct": rnd(_mean(pcts(win_rows))),
        "avg_loss": rnd(avg_loss), "avg_loss_pct": rnd(_mean(pcts(loss_rows))),
        "payoff": rnd(payoff), "breakeven_win_rate": rnd(breakeven, 4),
        "avg_size_wins": rnd(_mean(sizes(win_rows))),
        "avg_size_losses": rnd(_mean(sizes(loss_rows))),
        "largest_loss_share": rnd(largest_share, 4),
    }


def _month_key(year, month):
    return year * 12 + month - 1


def _month_label(year, month):
    return f"{MONTH_NAMES[month - 1]} {year}"


def month_view(conn, year, month, now=None):
    """One month of New trades, the way the card and the calendar show it:
    wins, losses and the running total, plus one box per day of the month
    (Manila close date) with that day's P&L, trade count and the running
    month total up to and including it. prev/next point at the neighbouring
    months that have New trades (the current month always counts)."""
    today = _now(now).astimezone(MANILA).date()
    with conn.cursor() as cur:
        cur.execute(
            """SELECT traded_at, symbol, action, quantity, price, realized_gain, gain_pct,
                      order_type, cohort
                 FROM mm.realized_trades
                WHERE cohort = 'new' AND trade_year = %s AND trade_month = %s
                ORDER BY traded_at DESC, id DESC""", (year, month))
        rows = [_trade_row(r) for r in cur.fetchall()]
        cur.execute("""SELECT DISTINCT trade_year, trade_month FROM mm.realized_trades
                        WHERE cohort = 'new'""")
        have = {_month_key(r["trade_year"], r["trade_month"]) for r in cur.fetchall()}
        closed_at = None
        cur.execute("SELECT closed_at FROM mm.monthly_summary WHERE year = %s AND month = %s", (year, month))
        got = cur.fetchone()
        if got:
            closed = got["closed_at"].astimezone(MANILA)
            closed_at = f"{closed:%b} {closed.day}, {closed:%Y}"
    have |= {_month_key(today.year, today.month), _month_key(year, month)}
    here = _month_key(year, month)
    before = [k for k in have if k < here]
    after = [k for k in have if k > here]

    def ym(k):
        return {"year": k // 12, "month": k % 12 + 1, "label": _month_label(k // 12, k % 12 + 1)}

    wins = [r for r in rows if r["gain"] > 0]
    losses = [r for r in rows if r["gain"] < 0]
    total = round(sum(r["gain"] for r in rows), 2)
    first = dt.date(year, month, 1)
    ndays = (dt.date(year + month // 12, month % 12 + 1, 1) - first).days
    by_day = {}
    for r in rows:
        by_day.setdefault(r["on"], []).append(r)
    days, running = [], 0.0
    for n in range(1, ndays + 1):
        d = first.replace(day=n)
        mine = by_day.get(d.isoformat(), [])
        pnl = round(sum(r["gain"] for r in mine), 2)
        running = round(running + pnl, 2)
        days.append({"day": n, "on": d.isoformat(), "count": len(mine), "pnl": pnl,
                     "running": running, "today": d == today, "future": d > today,
                     "state": "up" if mine and pnl >= 0 else "down" if mine else "none"})
    return {
        "year": year, "month": month, "label": _month_label(year, month),
        "is_current": (year, month) == (today.year, today.month),
        "closed_on": closed_at,
        "win_count": len(wins), "win_amount": round(sum(r["gain"] for r in wins), 2),
        "loss_count": len(losses), "loss_amount": round(sum(r["gain"] for r in losses), 2),
        "total": total, "trade_count": len(rows),
        "state": "up" if total >= 0 else "down",
        "lead": first.weekday() + 1 if first.weekday() != 6 else 0,   # Sunday first
        "days": days,
        "prev": ym(max(before)) if before else None,
        "next": ym(min(after)) if after else None,
    }


def day_view(conn, on):
    """The New trades closed on one Manila date, with that day's totals."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT traded_at, symbol, action, quantity, price, realized_gain, gain_pct,
                      order_type, cohort
                 FROM mm.realized_trades
                WHERE cohort = 'new' AND trade_year = %s AND trade_month = %s
                ORDER BY traded_at DESC, id DESC""", (on.year, on.month))
        rows = [r for r in (_trade_row(x) for x in cur.fetchall()) if r["on"] == on.isoformat()]
    total = round(sum(r["gain"] for r in rows), 2)
    return {"on": on.isoformat(), "label": f"{on:%A, %B} {on.day}, {on:%Y}", "rows": rows,
            "count": len(rows), "total": total, "state": "up" if total >= 0 else "down",
            "wins": sum(1 for r in rows if r["gain"] > 0),
            "losses": sum(1 for r in rows if r["gain"] < 0),
            "month": {"year": on.year, "month": on.month}}


def tax_view(conn, year, now=None):
    """A year's realized P&L for the tax screen: gains, losses, net, a
    month-by-month breakdown, and possible wash sales. Every trade is treated
    as short-term because mm.realized_trades has no opening date or holding
    period. Wash sales are only a flag: a loss whose symbol appears again
    within 30 Manila calendar days, on either side, in this same table
    (closing trades only; the opening buys are not stored)."""
    today = _now(now).astimezone(MANILA).date()
    months = [{"month": m, "label": MONTH_NAMES[m - 1], "count": 0,
               "gain_amount": 0.0, "loss_amount": 0.0, "net": 0.0, "state": "none"}
              for m in range(1, 13)]

    def empty():
        return {
            "year": year, "is_current": year == today.year,
            "trade_count": 0, "win_count": 0, "gain_amount": 0.0,
            "loss_count": 0, "loss_amount": 0.0, "net": 0.0,
            "holding_period_known": False,
            "short_term": {"gain_amount": 0.0, "loss_amount": 0.0, "net": 0.0, "count": 0},
            "long_term": {"gain_amount": 0.0, "loss_amount": 0.0, "net": 0.0, "count": 0},
            "months": months, "washes": [], "wash_count": 0,
            "years": [today.year], "prev": None, "next": None,
            "default_rate": 22,
        }

    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT id, traded_at, symbol, action, quantity, price, realized_gain, gain_pct,
                          order_type, cohort
                     FROM mm.realized_trades
                    ORDER BY traded_at, id""")
            raw = list(cur.fetchall())
    except Exception:                                   # noqa: BLE001 -- table not created yet
        conn.rollback()
        return empty()

    all_rows = []
    for r in raw:
        row = _trade_row(r)
        row["id"] = r["id"]
        all_rows.append(row)

    have = sorted({dt.date.fromisoformat(r["on"]).year for r in all_rows} | {today.year})
    rows = [r for r in all_rows if dt.date.fromisoformat(r["on"]).year == year]
    wins = [r for r in rows if r["gain"] > 0]
    losses = [r for r in rows if r["gain"] < 0]
    gain_amount = round(sum(r["gain"] for r in wins), 2)
    loss_amount = round(sum(r["gain"] for r in losses), 2)
    net = round(sum(r["gain"] for r in rows), 2)

    for r in rows:
        m = months[dt.date.fromisoformat(r["on"]).month - 1]
        m["count"] += 1
        if r["gain"] > 0:
            m["gain_amount"] = round(m["gain_amount"] + r["gain"], 2)
        elif r["gain"] < 0:
            m["loss_amount"] = round(m["loss_amount"] + r["gain"], 2)
        m["net"] = round(m["net"] + r["gain"], 2)
        m["state"] = "up" if m["net"] >= 0 and m["count"] else "down" if m["count"] else "none"

    washes = []
    for loss in losses:
        d = dt.date.fromisoformat(loss["on"])
        nearby = []
        for other in all_rows:
            if other["id"] == loss["id"] or other["symbol"] != loss["symbol"]:
                continue
            days = (dt.date.fromisoformat(other["on"]) - d).days
            if abs(days) <= 30:
                nearby.append({
                    "on": other["on"], "label": other["label"], "symbol": other["symbol"],
                    "what": other["what"], "gain": other["gain"], "days": days,
                    "when": ("same day" if days == 0 else
                             f"{abs(days)} day{'s' if abs(days) != 1 else ''} "
                             f"{'before' if days < 0 else 'after'}"),
                })
        if nearby:
            nearby.sort(key=lambda x: (x["on"], x["days"]))
            washes.append({
                "on": loss["on"], "label": loss["label"], "symbol": loss["symbol"],
                "what": loss["what"], "quantity": loss["quantity"], "price": loss["price"],
                "gain": loss["gain"], "nearby": nearby,
            })

    prev_years = [y for y in have if y < year]
    next_years = [y for y in have if y > year]
    return {
        "year": year, "is_current": year == today.year,
        "trade_count": len(rows), "win_count": len(wins), "gain_amount": gain_amount,
        "loss_count": len(losses), "loss_amount": loss_amount, "net": net,
        "holding_period_known": False,
        "short_term": {"gain_amount": gain_amount, "loss_amount": loss_amount,
                       "net": net, "count": len(rows)},
        "long_term": {"gain_amount": 0.0, "loss_amount": 0.0, "net": 0.0, "count": 0},
        "months": months, "washes": washes, "wash_count": len(washes),
        "years": have,
        "prev": max(prev_years) if prev_years else None,
        "next": min(next_years) if next_years else None,
        "default_rate": 22,
        "taxable": max(net, 0.0),
    }


def realized_trades(conn, now=None):
    """the user's closing trades (mm.realized_trades), newest first, split into
    New (his trading experiment, from config.NEW_EXPERIMENT_START on, live)
    and Old (before it, a fixed record), each with its summary. Dates are
    Manila dates, the way the Robinhood app shows them to him."""
    empty = {"new": {"rows": [], "summary": _summary([])}, "old": {"rows": [], "summary": _summary([])},
             "count": 0, "total": 0.0, "month": None}
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT traded_at, symbol, action, quantity, price, realized_gain, gain_pct,
                          order_type, cohort
                     FROM mm.realized_trades ORDER BY traded_at DESC, id DESC""")
            rows = [_trade_row(r) for r in cur.fetchall()]
    except Exception:                                   # noqa: BLE001 -- table not created yet
        conn.rollback()
        return empty
    out = {"count": len(rows), "total": round(sum(r["gain"] for r in rows), 2)}
    for cohort in ("new", "old"):
        mine = [r for r in rows if r["cohort"] == cohort]
        out[cohort] = {"rows": mine, "summary": _summary(mine)}
    today = _now(now).astimezone(MANILA).date()
    try:
        out["month"] = month_view(conn, today.year, today.month, now)
    except Exception:                                   # noqa: BLE001 -- month columns not migrated yet
        conn.rollback()
        out["month"] = None
    return out


def panels(conn, now=None):
    return {
        "trades": realized_trades(conn, now),
        "status": status_bar(conn, now),
        "spend": spend_line(conn, now),
        "next_lock": next_lock(now),
        "open_calls": open_calls(conn, now),
        "scoreboard": scoreboard(conn),
        "thesis": thesis(conn, now),
    }


def brief_payload(conn, session=None):
    """One brief plus the neighbouring session dates. None when there are none."""
    with conn.cursor() as cur:
        if session is None:
            cur.execute(
                """SELECT id, session, subject, html, text_body, created_at, sent_at
                     FROM mm.briefs ORDER BY session DESC LIMIT 1""")
        else:
            cur.execute(
                """SELECT id, session, subject, html, text_body, created_at, sent_at
                     FROM mm.briefs WHERE session = %s""",
                (session,))
        row = cur.fetchone()
        if row is None:
            return None
        cur.execute("SELECT max(session) AS s FROM mm.briefs WHERE session < %s", (row["session"],))
        prev_row = cur.fetchone()
        cur.execute("SELECT min(session) AS s FROM mm.briefs WHERE session > %s", (row["session"],))
        next_row = cur.fetchone()
    return {
        "session": row["session"].isoformat(),
        "subject": row["subject"],
        "html": row["html"],
        "text_body": row["text_body"],
        "sent_at": None if row["sent_at"] is None else row["sent_at"].isoformat(),
        "prev": None if prev_row["s"] is None else prev_row["s"].isoformat(),
        "next": None if next_row["s"] is None else next_row["s"].isoformat(),
    }
