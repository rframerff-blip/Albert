"""The one door for a hosted-model call. market_sources_spec.md §9.

Refuses before the call when today (Manila) plus the estimate would pass $5,
or the month plus the estimate would pass $50. One retry, after 60 seconds,
and the retry is checked again. Nothing retries on its own after that.
"""
import datetime as dt
import time
from zoneinfo import ZoneInfo

from money_machine.config import (
    DEFAULT_MODEL_PRICE, LLM_DAY_CAP_USD, LLM_MONTH_CAP_USD, MODEL_PRICES)

MANILA = ZoneInfo("Asia/Manila")


class LLMCapError(RuntimeError):
    """The guard refused the call. Nothing should retry this automatically."""


def estimate_usd(model, prompt_tokens, max_output):
    table = DEFAULT_MODEL_PRICE
    name = (model or "").lower()
    for key, prices in MODEL_PRICES.items():
        if key in name:
            table = prices
            break
    return (prompt_tokens * table["input"] + max_output * table["output"]) / 1_000_000


def _today(now):
    if now is None:
        now = dt.datetime.now(dt.timezone.utc)
    return now.astimezone(MANILA).date()


def spent(conn, day):
    """(today_usd, month_usd) for category llm."""
    month_start = day.replace(day=1)
    with conn.cursor() as cur:
        cur.execute(
            """SELECT COALESCE(SUM(usd) FILTER (WHERE spent_on = %s), 0) AS today_usd,
                      COALESCE(SUM(usd) FILTER (WHERE spent_on >= %s), 0) AS month_usd
                 FROM mm.spend
                WHERE category = 'llm' AND spent_on >= %s""",
            (day, month_start, month_start))
        row = cur.fetchone()
    return float(row["today_usd"]), float(row["month_usd"])


def _refuse(conn, message):
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO mm.job_runs (job, finished_at, status, message)
               VALUES ('llm', now(), 'error', %s)""",
            (message,))
    raise LLMCapError(message)


def _check(conn, day, estimate):
    today_usd, month_usd = spent(conn, day)
    if today_usd + estimate > LLM_DAY_CAP_USD:
        _refuse(conn, "LLM daily cap reached")
    if month_usd + estimate > LLM_MONTH_CAP_USD:
        _refuse(conn, "LLM monthly cap reached")


def _cost(model, usage, estimate):
    if isinstance(usage, (int, float)):
        return float(usage)
    if isinstance(usage, dict):
        return estimate_usd(model, int(usage.get("input_tokens") or 0),
                            int(usage.get("output_tokens") or 0))
    return estimate


def llm_call(conn, model, prompt, call, max_output=2000, prompt_tokens=None, now=None,
             sleep=time.sleep):
    """Run call() once the guard allows it.

    call() returns (value, usage). usage is a usd number or
    {"input_tokens", "output_tokens"}. The actual cost is written to mm.spend.
    """
    day = _today(now)
    if prompt_tokens is None:
        prompt_tokens = max(1, len(prompt or "") // 4)
    estimate = estimate_usd(model, prompt_tokens, max_output)
    _check(conn, day, estimate)

    def once():
        _check(conn, day, estimate)
        return call()

    try:
        value, usage = once()
    except LLMCapError:
        raise
    except Exception:
        sleep(60)
        value, usage = once()          # the guard runs again; a second failure propagates

    cost = _cost(model, usage, estimate)
    if cost < 0:
        cost = 0
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO mm.spend (spent_on, category, vendor, usd, note)
               VALUES (%s, 'llm', %s, %s, %s)""",
            (day, model or "unknown", cost, "hosted call"))
    return value
