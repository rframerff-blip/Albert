"""Slack first, email if Slack fails. Nothing is sent while the board is off."""
import datetime as dt
from zoneinfo import ZoneInfo

from money_machine import config
from money_machine.intraday.sizing import size_trade

ET = ZoneInfo("America/New_York")
MANILA = ZoneInfo("Asia/Manila")

ITEM_WORDS = {
    "8k_5.02": "an officer or director change",
    "8k_2.02": "results of operations",
    "8k_1.01": "entry into a material agreement",
}


def _clock(moment):
    text = moment.strftime("%I:%M %p")
    return text[1:] if text.startswith("0") else text


def manila_et(moment):
    moment = moment.astimezone(dt.timezone.utc) if moment.tzinfo is None else moment
    manila = moment.astimezone(MANILA)
    et = moment.astimezone(ET)
    return f"{_clock(manila)} Manila · {_clock(et)} ET"


def money(price):
    return f"${float(price):,.2f}"


def format_alert(symbol, event, risk_usd=None, max_position_usd=None, atr=None):
    """The Slack text. Line 2 is the stop and the share count."""
    direction = int(event["direction"])
    word = "UP" if direction == 1 else "DOWN"
    tests = (event.get("detail") or {}).get("tests") or []
    score = event.get("score") or 0
    names = ", ".join(tests)
    line1 = f"{symbol} turning {word} {score}/5 at {money(event['price'])}"
    if names:
        line1 += f" ({names})"
    side = "below" if direction == 1 else "above"
    sized = size_trade(event["price"], event["invalid_price"], risk_usd, max_position_usd, atr)
    pct = (sized["pct"] or 0) * 100
    if sized["shares"] is None:
        shares = "set your risk"
    else:
        shown = f"{float(risk_usd):g}" if risk_usd is not None else ""
        shares = f"{sized['shares']} shares for ${shown} risk"
        if sized["note"]:
            shares += ". " + sized["note"]
    line2 = f"Wrong {side} {money(event['invalid_price'])} ({pct:.1f}% away). {shares}."
    line3 = manila_et(event["fired_at"])
    return "\n".join((line1, line2, line3))


def format_filing(symbol, event_type, url):
    item = event_type.replace("8k_", "")
    words = ITEM_WORDS.get(event_type, "a current report")
    lines = [f"{symbol} filed an 8-K: item {item}, {words}."]
    if url:
        lines.append(url)
    return "\n".join(lines)


def format_shock(symbol, multiple, bench, headline, publisher, when):
    text = f"{multiple:+.1f}".replace("-", "−")
    line = f"{symbol} is {text}× a normal day versus {bench}."
    if headline:
        clock = manila_et(when) if when else ""
        who = f" ({publisher}, {clock})" if publisher or clock else ""
        line += f"\nNewest: \"{headline}\"{who}"
    return line


def deliver(text, *, power=True, poster=None, mailer=None):
    """Post to the alerts channel. Returns an error string, or None when it was sent.

    power False sends nothing and is not an error. A Slack failure falls back to email.
    """
    if not power:
        return None
    if not (text or "").strip():
        return None
    post = poster or _slack
    try:
        post(text)
        return None
    except Exception as err:
        send = mailer or _mail
        try:
            send(text)
            return None
        except Exception as mail_err:
            return f"slack: {err}; mail: {mail_err}"


def _slack(text):
    import slack_bridge
    name = config.ALERT_CHANNEL
    channel = name if name[:1] in ("C", "G", "D") else _channel_id(name)
    slack_bridge._api("chat.postMessage", channel=channel, text=text, unfurl_links="false")


def _channel_id(name):
    import slack_bridge
    cursor = ""
    while True:
        payload = slack_bridge._api(
            "conversations.list", types="public_channel,private_channel", limit=200,
            cursor=cursor or None, exclude_archived="true")
        for channel in payload.get("channels") or []:
            if channel.get("name") == name.lstrip("#"):
                return channel["id"]
        cursor = (payload.get("response_metadata") or {}).get("next_cursor") or ""
        if not cursor:
            break
    raise slack_bridge.SlackError(
        f"No Slack channel named {name}. Set MONEY_ALERT_CHANNEL and invite the bot.")


def _mail(text):
    if not config.BRIEF_TO:
        raise RuntimeError("MONEY_BRIEF_TO is not set")
    from gmail_actions import send
    send(config.BRIEF_TO, "Money Machine alert", text)
