"""Per-install identity and database defaults.

Bundled source stays generic. Existing installs keep their current database
name, email, and related settings through HIPPO_DB / secrets.env / the
environment. New installs use the defaults below.
"""
from pathlib import Path
import os
import re


DEFAULT_DB = "albert"
SETTINGS_PATH = Path.home() / ".config" / "hippocampus" / "secrets.env"


def hippo_db():
    return (os.environ.get("HIPPO_DB") or DEFAULT_DB).strip() or DEFAULT_DB


def ask_db():
    return (os.environ.get("ASK_DB") or hippo_db()).strip() or hippo_db()


def mm_db():
    return (os.environ.get("MM_DB") or hippo_db()).strip() or hippo_db()


def user_name():
    return (os.environ.get("ALBERT_USER_NAME") or "").strip()


def name_prompt_needed():
    if user_name():
        return False
    skipped = (os.environ.get("ALBERT_USER_NAME_SKIPPED") or "").strip().lower()
    return skipped not in {"1", "true", "yes"}


def user_email():
    for key in ("GMAIL_ADDRESS", "ALBERT_SMTP_USER", "ALBERT_EMAIL"):
        value = (os.environ.get(key) or "").strip()
        if value:
            return value
    return ""


def user_location():
    return (os.environ.get("ALBERT_LOCATION") or "").strip()


def delivery_address():
    return (os.environ.get("ALBERT_DELIVERY") or user_location() or "").strip()


def user_phones():
    raw = os.environ.get("ALBERT_PHONE") or ""
    phones = []
    for part in re.split(r"[,;]", raw):
        digits = re.sub(r"\D", "", part)
        if len(digits) >= 10:
            phones.append(digits)
    return phones


def patient_defaults():
    first = (os.environ.get("ALBERT_PATIENT_FIRST_NAME") or user_name() or "User").strip() or "User"
    last = (os.environ.get("ALBERT_PATIENT_LAST_NAME") or "Account").strip() or "Account"
    birth = (os.environ.get("ALBERT_PATIENT_BIRTHDATE") or "1970-01-01").strip() or "1970-01-01"
    return {"first_name": first, "last_name": last, "birthdate": birth}


def persona_text(core):
    """Fill the bundled persona with the configured name, or keep it generic."""
    name = user_name()
    who = name or "the user"
    possessive = f"{name}'s" if name else "the user's"
    text = core.replace("{{USER}}", who).replace("{{USER_POSSESSIVE}}", possessive)
    if name:
        text += f"\nThe user's name is {name}.\n"
    location = user_location()
    if location:
        text += f"The user is in {location}.\n"
    return text


def save_setting(key, value, path=None):
    """Write KEY=value into secrets.env without dropping existing keys."""
    path = Path(path or SETTINGS_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    written = False
    out = []
    for line in lines:
        stripped = line.strip()
        body = stripped[7:] if stripped.startswith("export ") else stripped
        if body.startswith(f"{key}="):
            out.append(f"{key}={value}")
            written = True
        else:
            out.append(line)
    if not written:
        if out and out[-1] != "":
            out.append("")
        out.append(f"{key}={value}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    os.environ.setdefault(key, value)


def remember_user_name(name):
    name = (name or "").strip()
    if not name:
        remember_name_skip()
        return
    save_setting("ALBERT_USER_NAME", name)
    os.environ["ALBERT_USER_NAME"] = name
    os.environ.pop("ALBERT_USER_NAME_SKIPPED", None)


def remember_name_skip():
    save_setting("ALBERT_USER_NAME_SKIPPED", "1")
    os.environ["ALBERT_USER_NAME_SKIPPED"] = "1"


def maybe_ask_user_name():
    """Never block server startup. Setup or the web UI may ask separately."""
    return
