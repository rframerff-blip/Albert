#!/usr/bin/env python3
"""
drug_store.py -- the one place that knows how drugs, courses and log entries are
stored and validated. The relational counterpart to patient_store.py.

MODEL (see the chat that added the drug database)
    drugs         masterlist of drug FACTS; surrogate drug_id, name UNIQUE.
    drug_courses  one patient's run of one drug. Links patient_id + drug_id BY ID
                  (never by name, so a masterlist rename can't orphan history).
                  cycle_flag is INTENT ('Y' bounded cycle | 'C' continual);
                  end_date is REALITY (NULL = ongoing, a date = the day it stopped)
                  and applies to BOTH types, so a continual drug can still be stopped.
    drug_log      dated diary under a course (refills, dose changes, reactions, notes).

Patient identity / age live in patient_store; this module never re-implements them.
Every function takes a live cursor -- the caller owns the transaction/commit -- and
assumes a dict row factory (psycopg dict_row), like the drug UI uses.
"""

import datetime
import re

# Allowed values for drug_courses.cycle_flag, with human labels for the UI.
CYCLE_FLAGS = {"Y": "Bounded cycle (has an end)", "C": "Continual (open-ended)"}

# Masterlist classification (stored as the label; CHECK enforces the same set).
CLASSIFICATIONS = (
    "Prescription",
    "Non-Prescription",
    "Steroid",
    "Peptide",
    "Vitamin/Mineral",
)


def parse_date(value):
    """A DATE column's value from user input. Accepts a date, ISO 'YYYY-MM-DD', or
    US 'MM-DD-YYYY' / 'MM/DD/YYYY'. Blank -> None. Junk RAISES (dates here are not
    guessed): a required field surfaces the error instead of silently dropping it."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime.date):
        return value
    s = str(value).strip()
    if s == "":
        return None
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", s)                  # ISO
    if m:
        y, mo, d = map(int, m.groups())
    else:
        m = re.match(r"^(\d{1,2})[-/](\d{1,2})[-/](\d{4})$", s)    # US mm-dd-yyyy
        if not m:
            raise ValueError(f"unrecognized date {value!r} — use YYYY-MM-DD")
        mo, d, y = map(int, m.groups())
    try:
        return datetime.date(y, mo, d)
    except ValueError:
        raise ValueError(f"not a real date: {value!r}")


def _n(text):
    """Trim to a value or None (empty box -> NULL, matching the rest of the system)."""
    t = (text or "").strip()
    return t or None


def _norm_classification(value):
    """Blank -> None; otherwise must be one of CLASSIFICATIONS."""
    if value is None or str(value).strip() == "":
        return None
    s = str(value).strip()
    if s not in CLASSIFICATIONS:
        raise ValueError(
            f"classification must be one of: {', '.join(CLASSIFICATIONS)}")
    return s


# ----------------------------------------------------------------------- drugs
def list_drugs(cur):
    """Every masterlist drug with how many courses reference it (course_count guards
    whether a delete would be safe). Ordered by name."""
    cur.execute(
        """SELECT d.drug_id, d.name, d.classification, d.description,
                  d.recommended_dosages, d.comments,
                  count(c.course_id) AS course_count
             FROM drugs d
             LEFT JOIN drug_courses c ON c.drug_id = d.drug_id
            GROUP BY d.drug_id
            ORDER BY lower(d.name)""")
    return cur.fetchall()


def drug_choices(cur):
    """(drug_id, name) pairs for a pulldown -- the UI never lets you type a free name,
    and the FK on drug_courses.drug_id enforces the same rule at the DB."""
    cur.execute("SELECT drug_id, name FROM drugs ORDER BY lower(name)")
    return [(r["drug_id"], r["name"]) for r in cur.fetchall()]


def get_drug(cur, drug_id):
    cur.execute("SELECT drug_id, name, classification, description, "
                "recommended_dosages, comments "
                "FROM drugs WHERE drug_id = %s", (drug_id,))
    return cur.fetchone()


def add_drug(cur, name, description, recommended_dosages, comments,
             classification=None):
    """Insert a masterlist drug. Name is required and unique (case-insensitive)."""
    nm = (name or "").strip()
    if not nm:
        raise ValueError("a drug needs a name")
    cls = _norm_classification(classification)
    cur.execute("SELECT 1 FROM drugs WHERE lower(name) = lower(%s)", (nm,))
    if cur.fetchone():
        raise ValueError(f"a drug named {nm!r} is already on the masterlist")
    cur.execute(
        "INSERT INTO drugs (name, classification, description, "
        "recommended_dosages, comments) "
        "VALUES (%s,%s,%s,%s,%s) RETURNING drug_id",
        (nm, cls, _n(description), _n(recommended_dosages), _n(comments)))
    return cur.fetchone()["drug_id"]


def update_drug(cur, drug_id, name, description, recommended_dosages, comments,
                classification=None):
    """Edit a masterlist drug in place. The drug_id is untouched, so every course
    pointing at it stays linked even if the name changes."""
    nm = (name or "").strip()
    if not nm:
        raise ValueError("a drug needs a name")
    cls = _norm_classification(classification)
    cur.execute("SELECT 1 FROM drugs WHERE lower(name) = lower(%s) AND drug_id <> %s",
                (nm, drug_id))
    if cur.fetchone():
        raise ValueError(f"another drug is already named {nm!r}")
    cur.execute(
        "UPDATE drugs SET name=%s, classification=%s, description=%s, "
        "recommended_dosages=%s, comments=%s "
        "WHERE drug_id=%s",
        (nm, cls, _n(description), _n(recommended_dosages), _n(comments), drug_id))


# --------------------------------------------------------------------- courses
def _resolve_course(cur, patient_id, drug_id, start_date, cycle_flag, end_date):
    """Validate + normalize a course's fields. Returns (patient_id, drug_id, start,
    flag, end). Nice errors instead of raw FK / CHECK violations."""
    try:
        pid = int(patient_id)
    except (TypeError, ValueError):
        raise ValueError("choose a patient")
    try:
        did = int(drug_id)
    except (TypeError, ValueError):
        raise ValueError("choose a drug")
    sd = parse_date(start_date)
    if sd is None:
        raise ValueError("a course needs a start date")
    flag = (cycle_flag or "C").strip().upper()
    if flag not in CYCLE_FLAGS:
        raise ValueError("cycle flag must be Y (bounded cycle) or C (continual)")
    ed = parse_date(end_date)                       # may be None (still ongoing)
    if ed is not None and ed < sd:
        raise ValueError("the end date can't be before the start date")
    cur.execute("SELECT 1 FROM patients WHERE patient_id = %s", (pid,))
    if not cur.fetchone():
        raise ValueError("that patient no longer exists")
    cur.execute("SELECT 1 FROM drugs WHERE drug_id = %s", (did,))
    if not cur.fetchone():
        raise ValueError("that drug is not on the masterlist")
    return pid, did, sd, flag, ed


def list_courses(cur, patient_id=None):
    """Courses flattened with patient + drug names and a derived `active` flag
    (ongoing as of today). Newest / active first. Optionally scoped to one patient."""
    where, args = "", []
    if patient_id:
        where, args = "WHERE c.patient_id = %s", [patient_id]
    cur.execute(
        f"""SELECT c.course_id, c.patient_id, p.first_name, p.last_name,
                   c.drug_id, d.name AS drug_name,
                   c.start_date, c.dosage, c.comment, c.cycle_flag, c.end_date,
                   (c.end_date IS NULL OR c.end_date >= CURRENT_DATE) AS active
              FROM drug_courses c
              JOIN patients p ON p.patient_id = c.patient_id
              JOIN drugs    d ON d.drug_id    = c.drug_id
              {where}
             ORDER BY active DESC, c.start_date DESC, c.course_id DESC""", args)
    return cur.fetchall()


def get_course(cur, course_id):
    cur.execute(
        """SELECT c.course_id, c.patient_id, p.first_name, p.last_name,
                  c.drug_id, d.name AS drug_name,
                  c.start_date, c.dosage, c.comment, c.cycle_flag, c.end_date,
                  (c.end_date IS NULL OR c.end_date >= CURRENT_DATE) AS active
             FROM drug_courses c
             JOIN patients p ON p.patient_id = c.patient_id
             JOIN drugs    d ON d.drug_id    = c.drug_id
            WHERE c.course_id = %s""", (course_id,))
    return cur.fetchone()


def add_course(cur, patient_id, drug_id, start_date, dosage, comment, cycle_flag, end_date):
    """Start a new course for a patient. Guards the (patient, drug, start_date) dedup
    with a friendly message before the DB's UNIQUE constraint would fire."""
    pid, did, sd, flag, ed = _resolve_course(
        cur, patient_id, drug_id, start_date, cycle_flag, end_date)
    cur.execute("SELECT 1 FROM drug_courses WHERE patient_id=%s AND drug_id=%s AND start_date=%s",
                (pid, did, sd))
    if cur.fetchone():
        raise ValueError("that patient already has a course of that drug starting on that date")
    cur.execute(
        """INSERT INTO drug_courses
               (patient_id, drug_id, start_date, dosage, comment, cycle_flag, end_date)
           VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING course_id""",
        (pid, did, sd, _n(dosage), _n(comment), flag, ed))
    return cur.fetchone()["course_id"]


def update_course(cur, course_id, patient_id, drug_id, start_date, dosage, comment,
                  cycle_flag, end_date):
    """Edit an existing course. patient/drug can be re-pointed via the pulldowns."""
    pid, did, sd, flag, ed = _resolve_course(
        cur, patient_id, drug_id, start_date, cycle_flag, end_date)
    cur.execute("""SELECT 1 FROM drug_courses
                    WHERE patient_id=%s AND drug_id=%s AND start_date=%s AND course_id<>%s""",
                (pid, did, sd, course_id))
    if cur.fetchone():
        raise ValueError("another course for that patient+drug already starts on that date")
    cur.execute(
        """UPDATE drug_courses
              SET patient_id=%s, drug_id=%s, start_date=%s, dosage=%s, comment=%s,
                  cycle_flag=%s, end_date=%s
            WHERE course_id=%s""",
        (pid, did, sd, _n(dosage), _n(comment), flag, ed, course_id))


def delete_course(cur, course_id):
    """Remove a course (its log rows go too, via ON DELETE CASCADE)."""
    cur.execute("DELETE FROM drug_courses WHERE course_id = %s", (course_id,))


# ------------------------------------------------------------------------- log
def list_log(cur, course_id):
    cur.execute("SELECT log_id, entry_date, dosage, note FROM drug_log "
                "WHERE course_id = %s ORDER BY entry_date, log_id", (course_id,))
    return cur.fetchall()


def add_log(cur, course_id, entry_date, dosage, note):
    """A dated event under a course. Needs a date and at least a note or a dosage."""
    ed = parse_date(entry_date)
    if ed is None:
        raise ValueError("a log entry needs a date")
    dose, nt = _n(dosage), _n(note)
    if not dose and not nt:
        raise ValueError("a log entry needs a note or a dosage")
    cur.execute("INSERT INTO drug_log (course_id, entry_date, dosage, note) "
                "VALUES (%s,%s,%s,%s)", (course_id, ed, dose, nt))


def delete_log(cur, log_id):
    cur.execute("DELETE FROM drug_log WHERE log_id = %s", (log_id,))


# -------------------------------------------------------------- daily calendar
def list_active_courses(cur, patient_id=None, on_date=None):
    """Courses active on on_date (default: today) — current cycle for the calendar.
    A course is active when start_date <= on_date and (end_date is NULL or
    end_date >= on_date). Ordered by drug name."""
    on_date = on_date or datetime.date.today()
    where = ["c.start_date <= %s",
             "(c.end_date IS NULL OR c.end_date >= %s)"]
    args = [on_date, on_date]
    if patient_id:
        where.append("c.patient_id = %s")
        args.append(patient_id)
    cur.execute(
        f"""SELECT c.course_id, c.patient_id, p.first_name, p.last_name,
                   c.drug_id, d.name AS drug_name,
                   c.start_date, c.dosage, c.comment, c.cycle_flag, c.end_date
              FROM drug_courses c
              JOIN patients p ON p.patient_id = c.patient_id
              JOIN drugs    d ON d.drug_id    = c.drug_id
             WHERE {' AND '.join(where)}
             ORDER BY lower(d.name), c.course_id""", args)
    return cur.fetchall()


def log_dates_in_range(cur, course_ids, start_date, end_date):
    """Set of (course_id, entry_date) that already have a log row in [start, end]."""
    if not course_ids:
        return set()
    cur.execute(
        """SELECT course_id, entry_date FROM drug_log
            WHERE course_id = ANY(%s)
              AND entry_date BETWEEN %s AND %s""",
        (list(course_ids), start_date, end_date))
    return {(r["course_id"], r["entry_date"]) for r in cur.fetchall()}


def _previous_log_fields(cur, course_id, before_date):
    """Most recent log before before_date — (dosage, note) to copy for a new day."""
    cur.execute(
        """SELECT dosage, note FROM drug_log
            WHERE course_id = %s AND entry_date < %s
            ORDER BY entry_date DESC, log_id DESC LIMIT 1""",
        (course_id, before_date))
    return cur.fetchone()


def sync_daily_checks(cur, course_id, checked_dates, window_start, window_end):
    """Align drug_log with calendar checkmarks for one course in the date window.
    Checked days without a log get a new entry (dosage/note copied from the day
    before when possible, else the course dosage + note 'taken'). Unchecked days
    lose their log rows in that window."""
    course = get_course(cur, course_id)
    if course is None:
        raise ValueError(f"course {course_id} not found")
    checked = {parse_date(d) for d in checked_dates}
    checked.discard(None)

    cur.execute(
        """SELECT log_id, entry_date FROM drug_log
            WHERE course_id = %s AND entry_date BETWEEN %s AND %s""",
        (course_id, window_start, window_end))
    existing = {r["entry_date"]: r["log_id"] for r in cur.fetchall()}

    day = window_start
    while day <= window_end:
        # Outside this course's run — never invent / leave alone if somehow present.
        if day < course["start_date"] or (
                course["end_date"] is not None and day > course["end_date"]):
            day += datetime.timedelta(days=1)
            continue
        want = day in checked
        have = day in existing
        if want and not have:
            prev = _previous_log_fields(cur, course_id, day)
            if prev:
                dose, note = _n(prev["dosage"]), _n(prev["note"]) or "taken"
            else:
                dose, note = _n(course["dosage"]), "taken"
            if not dose and not note:
                note = "taken"
            cur.execute(
                "INSERT INTO drug_log (course_id, entry_date, dosage, note) "
                "VALUES (%s,%s,%s,%s)",
                (course_id, day, dose, note))
        elif not want and have:
            cur.execute("DELETE FROM drug_log WHERE course_id = %s AND entry_date = %s",
                        (course_id, day))
        day += datetime.timedelta(days=1)
