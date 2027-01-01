#!/usr/bin/env python3
"""
patient_store.py -- the one place that knows how a patient is identified and stored.

WHY A SURROGATE KEY (see the chat that added multi-patient support)
    A patient is keyed by an opaque auto-increment patient_id, NOT by name/age/birthdate.
    Age was explicitly kept OUT of any key because age is not immutable -- it changes
    every birthday, which would silently orphan every lab_report stamped with the old
    value. So: birthdate is stored as a real DATE, and AGE IS DERIVED for display only
    (compute_age). Name + birthdate is a natural *uniqueness* rule (so the same person
    isn't inserted twice and edits can find them), but the primary key is the id.

    Shared by load_labs (insert path), lab_intake (verify screen) and lab_edit (editor)
    so all three agree on identity, birthdate parsing, and age display.
"""

import datetime
import re

import albert_settings

# Seed / fallback patient. A report that arrives with no patient info is attributed
# here, preserving the single-user history while the system grows to many patients.
# Existing databases keep their current patient rows; new installs use generic
# defaults unless ALBERT_PATIENT_* or ALBERT_USER_NAME is set.
def default_patient():
    return albert_settings.patient_defaults()


DEFAULT_PATIENT = default_patient()


def parse_birthdate(value):
    """Accept a date, ISO 'YYYY-MM-DD', or US 'MM-DD-YYYY' / 'MM/DD/YYYY'; return a
    datetime.date or None. Deliberately strict-ish: unknown junk -> None, never a guess."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime.date):
        return value
    s = str(value).strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", s)                 # ISO
    if m:
        y, mo, d = map(int, m.groups())
    else:
        m = re.match(r"^(\d{1,2})[-/](\d{1,2})[-/](\d{4})$", s)   # US mm-dd-yyyy
        if not m:
            return None
        mo, d, y = map(int, m.groups())
    try:
        return datetime.date(y, mo, d)
    except ValueError:
        return None


def compute_age(birthdate, today=None):
    """Whole years between birthdate and today. None when birthdate is unknown.
    DERIVED on demand -- never stored -- so it can never go stale."""
    bd = parse_birthdate(birthdate)
    if bd is None:
        return None
    today = today or datetime.date.today()
    return today.year - bd.year - ((today.month, today.day) < (bd.month, bd.day))


def get_or_create_patient(cur, first_name, last_name, birthdate):
    """Return the patient_id for this person, inserting them if new. Identity is
    (last_name, first_name, birthdate); the id is a surrogate. Requires a last_name.
    `cur` is a live cursor -- the caller owns the transaction/commit."""
    last = (last_name or "").strip()
    if not last:
        raise ValueError("a patient needs at least a last name")
    first = (first_name or "").strip()
    bd = parse_birthdate(birthdate)

    # Match on identity first (NULL birthdate compares as distinct in a UNIQUE index,
    # so do the lookup explicitly rather than lean on ON CONFLICT alone).
    cur.execute(
        """SELECT patient_id FROM patients
            WHERE lower(last_name)=lower(%s) AND lower(first_name)=lower(%s)
              AND birthdate IS NOT DISTINCT FROM %s""",
        (last, first, bd))
    row = cur.fetchone()
    if row:
        return row[0] if not isinstance(row, dict) else row["patient_id"]

    cur.execute(
        "INSERT INTO patients (first_name, last_name, birthdate) VALUES (%s,%s,%s) "
        "RETURNING patient_id",
        (first, last, bd))
    row = cur.fetchone()
    return row[0] if not isinstance(row, dict) else row["patient_id"]


def fetch_patient(cur, patient_id):
    """The patient row for a lab report, as a dict (or None). Adds a derived 'age'."""
    if patient_id is None:
        return None
    cur.execute("SELECT patient_id, first_name, last_name, birthdate FROM patients "
                "WHERE patient_id = %s", (patient_id,))
    row = cur.fetchone()
    if row is None:
        return None
    p = row if isinstance(row, dict) else {
        "patient_id": row[0], "first_name": row[1], "last_name": row[2], "birthdate": row[3]}
    p["age"] = compute_age(p["birthdate"])
    return p


def default_patient_id(cur):
    """patient_id of the seed patient, creating them if the table is fresh.

    An existing install already has its patient rows, so reuse the oldest one
    instead of inserting the generic placeholder.
    """
    cur.execute("SELECT patient_id FROM patients ORDER BY patient_id LIMIT 1")
    row = cur.fetchone()
    if row is not None:
        return row["patient_id"] if isinstance(row, dict) else row[0]
    patient = default_patient()
    return get_or_create_patient(cur, patient["first_name"],
                                 patient["last_name"], patient["birthdate"])


def list_patients(cur):
    """Every patient with derived age and how many lab reports are attributed to them
    (report_count guides whether a delete is safe). Ordered by name."""
    cur.execute(
        """SELECT p.patient_id, p.first_name, p.last_name, p.birthdate,
                  count(r.id) AS report_count
             FROM patients p
             LEFT JOIN lab_reports r ON r.patient_id = p.patient_id
            GROUP BY p.patient_id
            ORDER BY lower(p.last_name), lower(p.first_name)""")
    out = []
    for row in cur.fetchall():
        p = row if isinstance(row, dict) else {
            "patient_id": row[0], "first_name": row[1], "last_name": row[2],
            "birthdate": row[3], "report_count": row[4]}
        p["age"] = compute_age(p["birthdate"])
        p["birthdate_iso"] = p["birthdate"].isoformat() if p["birthdate"] else ""
        out.append(p)
    return out


def split_patient_name(name):
    """Split a one-line name into (first_name, last_name).

    The last word is the last name; any earlier words are the first name.
    A single word is stored as the last name (required by the patients table).
    """
    parts = (name or "").strip().split()
    if not parts:
        return "", ""
    if len(parts) == 1:
        return "", parts[0]
    return " ".join(parts[:-1]), parts[-1]


def update_patient(cur, patient_id, first_name, last_name, birthdate):
    """Edit an existing patient's fields in place (the patient_id, and every lab_report
    pointing at it, are untouched). Raises ValueError on a missing last name or if the
    edit would duplicate another patient's identity."""
    last = (last_name or "").strip()
    if not last:
        raise ValueError("a patient needs at least a last name")
    first = (first_name or "").strip()
    bd = parse_birthdate(birthdate)
    cur.execute(
        """SELECT 1 FROM patients
            WHERE lower(last_name)=lower(%s) AND lower(first_name)=lower(%s)
              AND birthdate IS NOT DISTINCT FROM %s AND patient_id <> %s""",
        (last, first, bd, patient_id))
    if cur.fetchone():
        raise ValueError("another patient already has that name and birth date")
    cur.execute(
        "UPDATE patients SET first_name=%s, last_name=%s, birthdate=%s WHERE patient_id=%s",
        (first, last, bd, patient_id))
