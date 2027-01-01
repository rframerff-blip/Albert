"""The Money Machine screen and its three call endpoints."""
import datetime as dt
import json
import secrets
from decimal import Decimal
from pathlib import Path

from flask import jsonify, redirect, render_template, request, url_for

import exit_nav
from blueprints.money import money_bp
from blueprints.money import calls, queries
from money_machine.db import connect, connect_ui
from money_machine.trades import close_finished_months

_CSRF_FILE = Path.home() / ".config" / "hippocampus" / "money_csrf_secret"


def _json_default(value):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    raise TypeError(f"not JSON: {type(value)}")


def _dump(payload, status=200):
    return json.dumps(payload, default=_json_default), status, {"Content-Type": "application/json"}


def _body():
    data = request.get_json(silent=True)
    if isinstance(data, dict):
        return data
    return request.form


def install_csrf(app):
    """CSRF on this blueprint's POSTs only. Every other view is exempt.

    Called after the app has registered all of its routes, so a new POST added
    later in another blueprint must be exempted too (or it will be rejected).
    """
    from flask_wtf.csrf import CSRFProtect

    if not app.secret_key:
        app.secret_key = _csrf_secret()
    app.config.setdefault("WTF_CSRF_TIME_LIMIT", 60 * 60 * 12)
    csrf = CSRFProtect(app)
    for endpoint, view in list(app.view_functions.items()):
        if not endpoint.startswith("money."):
            csrf.exempt(view)
    return csrf


def _csrf_secret():
    if _CSRF_FILE.is_file():
        text = _CSRF_FILE.read_text().strip()
        if text:
            return text
    _CSRF_FILE.parent.mkdir(parents=True, exist_ok=True)
    text = secrets.token_hex(32)
    _CSRF_FILE.write_text(text + "\n")
    _CSRF_FILE.chmod(0o600)
    return text


def _roll_months():
    """Save any finished month of New trades (idempotent). Needs the owner
    connection (the screen's own is read-only); never lets a failure break
    the page."""
    try:
        with connect() as conn:
            if close_finished_months(conn):
                conn.commit()
    except Exception:                                         # noqa: BLE001
        pass


@money_bp.get("/")
def index():
    from flask_wtf.csrf import generate_csrf

    pending = None
    setup_error = None
    panel = None
    brief = None
    token = (request.args.get("pending") or "").strip()
    _roll_months()
    try:
        with connect_ui() as conn:
            if token:
                pending = calls.pending_preview(conn, token)
            panel = queries.panels(conn)
            brief = queries.brief_payload(conn)
    except Exception as err:                                  # noqa: BLE001 -- show it, don't 500 a blank page
        setup_error = str(err).split("\n", 1)[0]
    return render_template(
        "money/index.html",
        csrf_token=generate_csrf(),
        exit_url=exit_nav.url(default="home", module="money"),
        pending=pending,
        panels=panel,
        brief=brief,
        setup_error=setup_error,
    )


@money_bp.post("/call/preview")
def preview():
    text = (_body().get("text") or "").strip()
    if not text:
        return _dump({"ok": False, "errors": ["Type a call first."], "suggestions": []}, 400)
    with connect_ui() as conn:
        result = calls.preview_text(conn, text, "screen")
        if result.get("ok"):
            conn.commit()
    status = 200 if result.get("ok") or result.get("duplicate") else 400
    return _dump(result, status)


@money_bp.post("/call/confirm")
def confirm():
    token = (_body().get("token") or "").strip()
    if not token:
        return _dump({"ok": False, "error": "unknown"}, 400)
    with connect_ui() as conn:
        result = calls.confirm_token(conn, token)
        if result.get("ok") or result.get("error") == "deadline":
            conn.commit()
    if result.get("ok"):
        return _dump(result, 200)
    if result.get("error") == "deadline":
        return _dump(result, 409)
    status = 404 if result.get("error") == "unknown" else 409
    return _dump(result, status)


@money_bp.post("/call/cancel")
def cancel():
    token = (_body().get("token") or "").strip()
    with connect_ui() as conn:
        result = calls.cancel_token(conn, token)
        conn.commit()
    return _dump(result, 200 if result.get("ok") else 404)


@money_bp.get("/brief")
def brief():
    session = (request.args.get("session") or "").strip() or None
    if session:
        try:
            session = dt.date.fromisoformat(session)
        except ValueError:
            return jsonify({"error": "bad session"}), 400
    with connect_ui() as conn:
        payload = queries.brief_payload(conn, session)
    if payload is None:
        return _dump({"brief": None})
    return _dump({"brief": payload})


@money_bp.get("/panels")
def panels():
    with connect_ui() as conn:
        return _dump(queries.panels(conn))


def _local_today():
    from zoneinfo import ZoneInfo
    return dt.datetime.now(ZoneInfo("Asia/Manila")).date()


@money_bp.get("/calendar")
def trade_calendar():
    """Month grid of the New trades: a box per day, green or red, with the
    day's P&L and trade count. ?year=2026&month=11 picks a month."""
    today = _local_today()
    try:
        year = int(request.args.get("year") or today.year)
        month = int(request.args.get("month") or today.month)
        dt.date(year, month, 1)
    except ValueError:
        return "Bad month.", 400
    _roll_months()
    view, error = None, None
    try:
        with connect_ui() as conn:
            view = queries.month_view(conn, year, month)
    except Exception as err:                                  # noqa: BLE001
        error = str(err).split("\n", 1)[0]
    return render_template("money/calendar.html", view=view, error=error,
                           exit_url=exit_nav.url(default="home", module="money"))


@money_bp.get("/day/<on>")
def trade_day(on):
    """The New trades closed on one day (Manila), opened from the calendar."""
    try:
        day = dt.date.fromisoformat(on)
    except ValueError:
        return "Bad date.", 400
    view, error = None, None
    try:
        with connect_ui() as conn:
            view = queries.day_view(conn, day)
    except Exception as err:                                  # noqa: BLE001
        error = str(err).split("\n", 1)[0]
    return render_template("money/day.html", view=view, error=error, on=day,
                           exit_url=exit_nav.url(default="home", module="money"))



_RULES = Path(__file__).resolve().parents[2] / "config" / "the_rules.txt"


def _rules_paragraphs(text):
    body = text.replace("\r\n", "\n")
    if body.endswith("\n"):
        body = body[:-1]
    return [part for part in body.split("\n\n")]


@money_bp.get("/rules")
def rules():
    """the user's trade rules, read from config/the_rules.txt on every request."""
    missing = not _RULES.is_file()
    paragraphs = [] if missing else _rules_paragraphs(_RULES.read_text(encoding="utf-8"))
    return render_template(
        "money/rules.html",
        missing=missing,
        paragraphs=paragraphs,
        exit_url=exit_nav.url(default="home", module="money"),
    )


@money_bp.get("/tax")
def tax():
    """Yearly tax view of all realized trades (Old and New): gains, losses,
    possible wash sales, and a rough estimate. ?year=2026 picks a year."""
    today = _local_today()
    try:
        year = int(request.args.get("year") or today.year)
        if year < 1900 or year > 2100:
            raise ValueError
    except ValueError:
        return "Bad year.", 400
    view, error = None, None
    try:
        with connect_ui() as conn:
            view = queries.tax_view(conn, year)
    except Exception as err:                                  # noqa: BLE001
        error = str(err).split("\n", 1)[0]
    return render_template("money/tax.html", view=view, error=error,
                           exit_url=exit_nav.url(default="home", module="money"))


def _money_exit():
    return exit_nav.url(default="home", module="money")


def _flag(value):
    if isinstance(value, bool):
        return value
    return str(value).lower() in ("1", "true", "on", "yes")


def _optional_number(value):
    if value is None or value == "":
        return None
    return float(value)


@money_bp.get("/turns")
def turns():
    """The Turn board: live state, focus list, scoreboard, history."""
    from flask_wtf.csrf import generate_csrf
    from blueprints.money import turn_queries

    view, error = None, None
    try:
        with connect_ui() as conn:
            view = _turns_view(conn, turn_queries)
    except Exception as err:                                  # noqa: BLE001
        error = str(err).split("\n", 1)[0]
    return render_template(
        "money/turns.html", view=view, error=error,
        csrf_token=generate_csrf(), exit_url=_money_exit(),
    )


def _turns_view(conn, turn_queries):
    session = turn_queries.current_session()
    args = request.args
    source = args.get("scores") or "replay"
    if source not in ("replay", "live", "backfill"):
        source = "replay"
    hist_source = args.get("hist_source") or "replay"
    symbol = (args.get("stock") or "").upper()
    try:
        page = int(args.get("page") or 1)
    except ValueError:
        page = 1
    entry = _optional_number(args.get("entry"))
    stop = _optional_number(args.get("stop"))
    size_symbol = (args.get("size") or "NVDA").upper()
    from money_machine.intraday.store import setting_number
    risk = setting_number(conn, "risk_per_trade_usd")
    cap = setting_number(conn, "max_position_usd")
    quote = None
    if entry is not None and stop is not None:
        quote = turn_queries.sizer_quote(conn, size_symbol, entry, stop, risk, cap)
    return {
        "board": turn_queries.board(conn),
        "focus": turn_queries.focus_list(conn),
        "scores": turn_queries.scoreboard(conn, source, symbol),
        "score_source": source,
        "score_symbol": symbol,
        "history": turn_queries.history(
            conn, symbol=args.get("hist_symbol") or "",
            start=args.get("hist_from") or None, end=args.get("hist_to") or None,
            detector=args.get("hist_test") or "", source=hist_source, page=page),
        "hist_source": hist_source,
        "rule5": turn_queries.rule5(conn),
        "quote": quote, "size_symbol": size_symbol,
        "entry": args.get("entry") or "", "stop": args.get("stop") or "",
        "risk": risk, "cap": cap,
        "session": session.isoformat(),
        "r_note": turn_queries.R_NOTE,
        "focus_error": args.get("focus_error") or "",
        "ideas": [s for s in (args.get("ideas") or "").split(",") if s],
    }


@money_bp.get("/turns/state")
def turns_state():
    from blueprints.money.turn_queries import state_json
    with connect_ui() as conn:
        return _dump(state_json(conn))


@money_bp.post("/turns/power")
def turns_power():
    on = _flag(_body().get("on"))
    with connect_ui() as conn:
        conn.execute("SELECT mm.setting_set('turns_power', %s::jsonb)", (json.dumps(on),))
        conn.commit()
    if _body().get("on") is not None and request.is_json:
        return _dump({"ok": True, "on": on})
    return redirect(url_for("money.turns"))


@money_bp.post("/turns/focus/add")
def turns_focus_add():
    from blueprints.money.focus import add_text
    from money_machine.intraday.feed import lookup_asset
    text = (_body().get("text") or "").strip()
    with connect_ui() as conn:
        result = add_text(conn, text, lookup_asset)
        if result.get("ok"):
            conn.commit()
        else:
            conn.rollback()
    if request.is_json or request.headers.get("X-Requested-With") == "fetch":
        return _dump(result, 200 if result.get("ok") else 400)
    if not result.get("ok"):
        return redirect(url_for(
            "money.turns", focus_error=result.get("error") or "",
            ideas=",".join(result.get("suggestions") or [])))
    return redirect(url_for("money.turns"))


@money_bp.post("/turns/focus/remove")
def turns_focus_remove():
    from blueprints.money.focus import remove
    symbol = (_body().get("symbol") or "").strip()
    with connect_ui() as conn:
        result = remove(conn, symbol)
        conn.commit()
    if request.is_json:
        return _dump(result)
    return redirect(url_for("money.turns"))


@money_bp.post("/turns/settings")
def turns_settings():
    body = _body()
    with connect_ui() as conn:
        for key in ("risk_per_trade_usd", "max_position_usd"):
            if key not in body or body.get(key) in (None, ""):
                continue
            conn.execute(
                "SELECT mm.setting_set(%s, %s::jsonb)",
                (key, json.dumps(float(body[key]))))
        conn.commit()
    if request.is_json:
        return _dump({"ok": True})
    return redirect(url_for("money.turns"))


@money_bp.get("/turns/history.csv")
def turns_history_csv():
    from flask import Response
    from blueprints.money.turn_queries import history_csv
    with connect_ui() as conn:
        text = history_csv(
            conn, symbol=request.args.get("hist_symbol") or "",
            start=request.args.get("hist_from") or None,
            end=request.args.get("hist_to") or None,
            detector=request.args.get("hist_test") or "",
            source=request.args.get("hist_source") or "replay")
    return Response(text, mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=turn-history.csv"})


@money_bp.get("/turns/day/<symbol>/<on>")
def turns_day(symbol, on):
    from blueprints.money.turn_queries import day_chart
    try:
        day = dt.date.fromisoformat(on)
    except ValueError:
        return "Bad date.", 400
    source = request.args.get("source") or "replay"
    if source not in ("replay", "live", "backfill"):
        source = "replay"
    view, error = None, None
    try:
        with connect_ui() as conn:
            view = day_chart(conn, symbol.upper(), day, source)
    except Exception as err:                                  # noqa: BLE001
        error = str(err).split("\n", 1)[0]
    return render_template("money/turn_day.html", view=view, error=error, exit_url=_money_exit())
