"""Build the daily brief, store it, then try to email it.

The row is committed before the send. A failed send leaves the brief on the
screen and the job red. market_sources_spec.md §10.
"""
import datetime as dt
import html
from zoneinfo import ZoneInfo

from blueprints.money.calendar import next_entry_session, session_closed_by, session_label
from money_machine.config import BRIEF_TO, SPCX_UNLOCKS

ET = ZoneInfo("America/New_York")


def _esc(value):
    return html.escape("" if value is None else str(value))


def _pct(value):
    if value is None:
        return "—"
    return f"{float(value) * 100:+.1f}%"


def _section(title, body_html, body_text):
    return f"<h2>{_esc(title)}</h2>\n{body_html}", f"{title}\n{body_text}\n"


def build(conn, now=None):
    """(session, subject, html, text). Does not write."""
    if now is None:
        now = dt.datetime.now(dt.timezone.utc)
    session = session_closed_by(now)
    nxt = next_entry_session(now)
    parts_html = []
    parts_text = []

    def add(title, fragment_html, fragment_text):
        h, t = _section(title, fragment_html, fragment_text)
        parts_html.append(h)
        parts_text.append(t)

    with conn.cursor() as cur:
        add("Scoreboard", *_scoreboard(cur, session))
        add("Positions", *_positions(cur))
        add("Today's calls", *_calls(cur, nxt))
        add("Events", *_events(cur, session))
        add("Calendar", *_calendar(cur, session))
        add("What changed", *_changed(cur, session))

    subject = f"Money Machine — {session_label(session)}"
    style = ("body{font:15px/1.45 -apple-system,sans-serif;color:#1c1915}"
             "h2{font-size:15px;margin:16px 0 6px} table{border-collapse:collapse}"
             "td,th{padding:4px 8px;border-bottom:1px solid #e4ddd2;text-align:left}")
    document = ("<!doctype html><html><head><meta charset=utf-8>"
                f"<style>{style}</style></head><body>"
                f"<p><b>{_esc(subject)}</b></p>"
                + "\n".join(parts_html) + "</body></html>")
    return session, subject, document, "\n".join(parts_text).strip() + "\n"


def _scoreboard(cur, session):
    cur.execute(
        """SELECT signal, symbol, horizon, direction, ret, ret_spy, ret_sector
             FROM mm.predictions
            WHERE graded_at IS NOT NULL AND exit_session = %s
            ORDER BY signal, symbol, horizon""",
        (session,))
    rows = cur.fetchall()
    if not rows:
        return "<p>Nothing graded today.</p>", "Nothing graded today."
    lines = ["<table><tr><th>Signal</th><th>Symbol</th><th>Days</th><th>Call</th>"
             "<th>Abs</th><th>vs SPY</th><th>vs sector</th></tr>"]
    text = []
    for row in rows:
        direction = "up" if row["direction"] == 1 else "down"
        excess_spy = None if row["ret"] is None or row["ret_spy"] is None else row["ret"] - row["ret_spy"]
        excess_sec = None if row["ret"] is None or row["ret_sector"] is None else row["ret"] - row["ret_sector"]
        lines.append(
            "<tr><td>{s}</td><td>{y}</td><td>{h}</td><td>{d}</td><td>{a}</td><td>{p}</td><td>{c}</td></tr>".format(
                s=_esc(row["signal"]), y=_esc(row["symbol"]), h=row["horizon"], d=direction,
                a=_pct(row["ret"]), p=_pct(excess_spy), c=_pct(excess_sec)))
        text.append(f"{row['signal']} {row['symbol']} {row['horizon']}d {direction} "
                    f"abs {_pct(row['ret'])} spy {_pct(excess_spy)} sector {_pct(excess_sec)}")
    lines.append("</table>")
    return "\n".join(lines), "\n".join(text)


def _positions(cur):
    cur.execute(
        """SELECT symbol, shares, cost_basis, exit_note FROM mm.positions ORDER BY symbol""")
    rows = cur.fetchall()
    if not rows:
        return ("<p>No positions entered. Add rows to mm.positions (shares, cost basis, exit note). "
                "Nothing here is read from a broker.</p>",
                "No positions entered.")
    lines = ["<table><tr><th>Symbol</th><th>Shares</th><th>Day</th><th>Since cost</th><th>Exit</th></tr>"]
    text = []
    flagged = []
    for row in rows:
        cur.execute(
            """SELECT session, close FROM mm.prices_daily
                WHERE symbol = %s ORDER BY session DESC LIMIT 2""",
            (row["symbol"],))
        prices = cur.fetchall()
        day = total = None
        if len(prices) >= 1 and prices[0]["close"]:
            if len(prices) >= 2 and prices[1]["close"]:
                day = prices[0]["close"] / prices[1]["close"] - 1
            if row["cost_basis"]:
                total = prices[0]["close"] / row["cost_basis"] - 1
        note = row["exit_note"] or ""
        if note:
            flagged.append(f"{row['symbol']}: {note}")
        lines.append("<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>".format(
            _esc(row["symbol"]), _esc(row["shares"]), _pct(day), _pct(total), _esc(note)))
        text.append(f"{row['symbol']} shares {row['shares']} day {_pct(day)} since cost {_pct(total)} {note}")
    lines.append("</table>")
    if flagged:
        lines.insert(0, "<p><b>Near an exit:</b> " + _esc("; ".join(flagged)) + "</p>")
    return "\n".join(lines), "\n".join(text)


def _calls(cur, nxt):
    cur.execute(
        """SELECT signal, symbol, horizon, direction, confidence, rationale
             FROM mm.predictions
            WHERE entry_session = %s
            ORDER BY signal, symbol, horizon""",
        (nxt,))
    rows = cur.fetchall()
    if not rows:
        return "<p>No calls locked for the next session.</p>", "No calls locked for the next session."
    text = []
    items = []
    for row in rows:
        direction = "up" if row["direction"] == 1 else "down"
        line = (f"{row['symbol']} {row['horizon']}d {direction} {row['confidence']} "
                f"({row['signal']}). {row['rationale'] or ''}")
        items.append(f"<li>{_esc(line)}</li>")
        text.append(line)
    return "<ul>" + "".join(items) + "</ul>", "\n".join(text)


def _events(cur, session):
    start = dt.datetime.combine(session, dt.time.min, ET)
    end = start + dt.timedelta(days=1)
    cur.execute(
        """SELECT symbol, event_type, direction, public_at
             FROM mm.events
            WHERE public_at >= %s AND public_at < %s
            ORDER BY public_at
            LIMIT 40""",
        (start, end))
    rows = cur.fetchall()
    if not rows:
        return "<p>No new events stored for this session.</p>", "No new events stored."
    items = []
    for row in rows:
        direction = {1: "up", -1: "down"}.get(row["direction"], "flat")
        items.append(f"<li>{_esc(row['symbol'] or '—')} {_esc(row['event_type'])} {direction}</li>")
    return "<ul>" + "".join(items) + "</ul>", "\n".join(
        f"{row['symbol'] or '—'} {row['event_type']}" for row in rows)


def _calendar(cur, session):
    upcoming = []
    for text in SPCX_UNLOCKS:
        day = dt.date.fromisoformat(text)
        if day >= session:
            upcoming.append(text)
    line = "SPCX unlocks: " + (", ".join(upcoming) if upcoming else "none left on the list") + "."
    line += " Earnings dates show up here once the filings collector has them."
    return f"<p>{_esc(line)}</p>", line


def _changed(cur, session):
    cur.execute(
        """SELECT name, status, description FROM mm.signals
            WHERE started_on = %s OR review_on = %s
            ORDER BY name""",
        (session, session))
    rows = cur.fetchall()
    if not rows:
        return "<p>No signal was promoted, retired, or re-versioned.</p>", "No signal changes."
    items = [f"<li>{_esc(row['name'])} is { _esc(row['status']) }. {_esc(row['description'])}</li>"
             for row in rows]
    return "<ul>" + "".join(items) + "</ul>", "\n".join(f"{row['name']} {row['status']}" for row in rows)


def publish(conn, now=None):
    """Write the brief, commit it, then email. Returns the session date.

    Raises after the commit when the email cannot be sent, so the job goes red
    and the brief stays on the screen.
    """
    session, subject, document, text = build(conn, now)
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO mm.briefs (session, subject, html, text_body)
               VALUES (%s, %s, %s, %s)
               ON CONFLICT (session) DO UPDATE
                 SET subject = EXCLUDED.subject, html = EXCLUDED.html, text_body = EXCLUDED.text_body
               RETURNING id""",
            (session, subject, document, text))
    conn.commit()
    if not BRIEF_TO:
        raise RuntimeError("MONEY_BRIEF_TO is not set; the brief is on screen but was not emailed")
    import gmail_actions
    gmail_actions.send(BRIEF_TO, subject, text)
    with conn.cursor() as cur:
        cur.execute("UPDATE mm.briefs SET sent_at = now() WHERE session = %s", (session,))
    return session
