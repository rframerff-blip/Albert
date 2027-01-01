#!/usr/bin/env python3
"""
workout_store.py -- exercises, routines, and workout logs.

MODEL
    exercises           masterlist of exercise FACTS (name UNIQUE): suggested
                        reps/sets/weight + notes.
    routines            named plans with optional start_date / end_date.
    routine_exercises   ordered link from a routine to exercises on the masterlist.
    workout_logs        one session: patient + routine + workout_date.
    workout_log_entries per-exercise row for a session (suggested snapshot + actuals).
    workout_sets        one row per set under an entry: set_no, weight, unit, reps.
                        The entry's actual_* text columns are a derived summary of
                        its sets (count / reps list / weight list), refreshed on
                        every set change so older views and queries keep working.

Every function takes a live cursor; the caller owns the transaction/commit.
Assumes a dict row factory (psycopg dict_row).
"""

import datetime
import re


def parse_date(value):
    """DATE from user input. ISO YYYY-MM-DD or US MM-DD-YYYY. Blank -> None."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime.date):
        return value
    s = str(value).strip()
    if s == "":
        return None
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", s)
    if m:
        y, mo, d = map(int, m.groups())
    else:
        m = re.match(r"^(\d{1,2})[-/](\d{1,2})[-/](\d{4})$", s)
        if not m:
            raise ValueError(f"unrecognized date {value!r} — use YYYY-MM-DD")
        mo, d, y = map(int, m.groups())
    try:
        return datetime.date(y, mo, d)
    except ValueError:
        raise ValueError(f"not a real date: {value!r}")


def _n(text):
    t = (text or "").strip()
    return t or None


# ------------------------------------------------------------------- exercises
def list_exercises(cur):
    cur.execute(
        """SELECT e.exercise_id, e.name, e.suggested_reps, e.suggested_sets,
                  e.suggested_weight, e.notes,
                  count(re.routine_exercise_id) AS routine_count
             FROM exercises e
             LEFT JOIN routine_exercises re ON re.exercise_id = e.exercise_id
            GROUP BY e.exercise_id
            ORDER BY lower(e.name)""")
    return cur.fetchall()


def exercise_choices(cur):
    cur.execute("SELECT exercise_id, name FROM exercises ORDER BY lower(name)")
    return [(r["exercise_id"], r["name"]) for r in cur.fetchall()]


def get_exercise(cur, exercise_id):
    cur.execute(
        """SELECT exercise_id, name, suggested_reps, suggested_sets,
                  suggested_weight, notes
             FROM exercises WHERE exercise_id = %s""", (exercise_id,))
    return cur.fetchone()


def add_exercise(cur, name, suggested_reps, suggested_sets, suggested_weight, notes):
    nm = (name or "").strip()
    if not nm:
        raise ValueError("an exercise needs a name")
    cur.execute("SELECT 1 FROM exercises WHERE lower(name) = lower(%s)", (nm,))
    if cur.fetchone():
        raise ValueError(f"an exercise named {nm!r} already exists")
    cur.execute(
        """INSERT INTO exercises
               (name, suggested_reps, suggested_sets, suggested_weight, notes)
           VALUES (%s,%s,%s,%s,%s) RETURNING exercise_id""",
        (nm, _n(suggested_reps), _n(suggested_sets), _n(suggested_weight), _n(notes)))
    return cur.fetchone()["exercise_id"]


def update_exercise(cur, exercise_id, name, suggested_reps, suggested_sets,
                    suggested_weight, notes):
    nm = (name or "").strip()
    if not nm:
        raise ValueError("an exercise needs a name")
    cur.execute(
        "SELECT 1 FROM exercises WHERE lower(name) = lower(%s) AND exercise_id <> %s",
        (nm, exercise_id))
    if cur.fetchone():
        raise ValueError(f"another exercise is already named {nm!r}")
    cur.execute(
        """UPDATE exercises
              SET name=%s, suggested_reps=%s, suggested_sets=%s,
                  suggested_weight=%s, notes=%s
            WHERE exercise_id=%s""",
        (nm, _n(suggested_reps), _n(suggested_sets), _n(suggested_weight),
         _n(notes), exercise_id))


def delete_exercise(cur, exercise_id):
    cur.execute("SELECT 1 FROM routine_exercises WHERE exercise_id = %s", (exercise_id,))
    if cur.fetchone():
        raise ValueError("that exercise is used in a routine — remove it there first")
    cur.execute("SELECT 1 FROM workout_log_entries WHERE exercise_id = %s", (exercise_id,))
    if cur.fetchone():
        raise ValueError("that exercise appears in workout logs — cannot delete")
    cur.execute("DELETE FROM exercises WHERE exercise_id = %s", (exercise_id,))


# -------------------------------------------------------------------- routines
def list_routines(cur):
    cur.execute(
        """SELECT r.routine_id, r.name, r.start_date, r.end_date,
                  count(re.routine_exercise_id) AS exercise_count
             FROM routines r
             LEFT JOIN routine_exercises re ON re.routine_id = r.routine_id
            GROUP BY r.routine_id
            ORDER BY lower(r.name)""")
    return cur.fetchall()


def routine_choices(cur):
    cur.execute("SELECT routine_id, name FROM routines ORDER BY lower(name)")
    return [(r["routine_id"], r["name"]) for r in cur.fetchall()]


def get_routine(cur, routine_id):
    cur.execute(
        """SELECT routine_id, name, start_date, end_date
             FROM routines WHERE routine_id = %s""", (routine_id,))
    return cur.fetchone()


def list_routine_exercises(cur, routine_id):
    """Exercises in a routine, with suggested fields from the masterlist."""
    cur.execute(
        """SELECT re.routine_exercise_id, re.exercise_id, re.sort_order,
                  e.name, e.suggested_reps, e.suggested_sets,
                  e.suggested_weight, e.notes
             FROM routine_exercises re
             JOIN exercises e ON e.exercise_id = re.exercise_id
            WHERE re.routine_id = %s
            ORDER BY re.sort_order, re.routine_exercise_id""", (routine_id,))
    return cur.fetchall()


def add_routine(cur, name, start_date=None, end_date=None):
    nm = (name or "").strip()
    if not nm:
        raise ValueError("a routine needs a name")
    sd, ed = parse_date(start_date), parse_date(end_date)
    if ed is not None and sd is not None and ed < sd:
        raise ValueError("the end date can't be before the start date")
    cur.execute("SELECT 1 FROM routines WHERE lower(name) = lower(%s)", (nm,))
    if cur.fetchone():
        raise ValueError(f"a routine named {nm!r} already exists")
    cur.execute(
        """INSERT INTO routines (name, start_date, end_date)
           VALUES (%s,%s,%s) RETURNING routine_id""",
        (nm, sd, ed))
    return cur.fetchone()["routine_id"]


def update_routine(cur, routine_id, name, start_date=None, end_date=None):
    nm = (name or "").strip()
    if not nm:
        raise ValueError("a routine needs a name")
    sd, ed = parse_date(start_date), parse_date(end_date)
    if ed is not None and sd is not None and ed < sd:
        raise ValueError("the end date can't be before the start date")
    cur.execute(
        "SELECT 1 FROM routines WHERE lower(name) = lower(%s) AND routine_id <> %s",
        (nm, routine_id))
    if cur.fetchone():
        raise ValueError(f"another routine is already named {nm!r}")
    cur.execute(
        """UPDATE routines SET name=%s, start_date=%s, end_date=%s
            WHERE routine_id=%s""",
        (nm, sd, ed, routine_id))


def delete_routine(cur, routine_id):
    cur.execute("SELECT 1 FROM workout_logs WHERE routine_id = %s", (routine_id,))
    if cur.fetchone():
        raise ValueError("that routine has workout logs — cannot delete")
    cur.execute("DELETE FROM routines WHERE routine_id = %s", (routine_id,))


def add_exercise_to_routine(cur, routine_id, exercise_id):
    try:
        rid, eid = int(routine_id), int(exercise_id)
    except (TypeError, ValueError):
        raise ValueError("choose a routine and an exercise")
    if get_routine(cur, rid) is None:
        raise ValueError("that routine no longer exists")
    if get_exercise(cur, eid) is None:
        raise ValueError("that exercise is not on the masterlist")
    cur.execute(
        "SELECT 1 FROM routine_exercises WHERE routine_id=%s AND exercise_id=%s",
        (rid, eid))
    if cur.fetchone():
        raise ValueError("that exercise is already in this routine")
    cur.execute(
        """SELECT COALESCE(MAX(sort_order), 0) + 1 AS n
             FROM routine_exercises WHERE routine_id = %s""", (rid,))
    n = cur.fetchone()["n"]
    cur.execute(
        """INSERT INTO routine_exercises (routine_id, exercise_id, sort_order)
           VALUES (%s,%s,%s)""", (rid, eid, n))


def remove_exercise_from_routine(cur, routine_exercise_id):
    cur.execute("DELETE FROM routine_exercises WHERE routine_exercise_id = %s",
                (routine_exercise_id,))


# --------------------------------------------------------------- workout logs
def list_recent_logs(cur, limit=20):
    cur.execute(
        """SELECT w.log_id, w.workout_date, w.patient_id, w.routine_id,
                  p.first_name, p.last_name, r.name AS routine_name,
                  count(e.entry_id) AS entry_count
             FROM workout_logs w
             JOIN patients p ON p.patient_id = w.patient_id
             JOIN routines r ON r.routine_id = w.routine_id
             LEFT JOIN workout_log_entries e ON e.log_id = w.log_id
            GROUP BY w.log_id, p.first_name, p.last_name, r.name
            ORDER BY w.workout_date DESC, w.log_id DESC
            LIMIT %s""", (limit,))
    return cur.fetchall()


def get_workout_log(cur, log_id):
    cur.execute(
        """SELECT w.log_id, w.workout_date, w.patient_id, w.routine_id,
                  p.first_name, p.last_name, r.name AS routine_name
             FROM workout_logs w
             JOIN patients p ON p.patient_id = w.patient_id
             JOIN routines r ON r.routine_id = w.routine_id
            WHERE w.log_id = %s""", (log_id,))
    return cur.fetchone()


def list_log_entries(cur, log_id):
    cur.execute(
        """SELECT e.entry_id, e.exercise_id, x.name AS exercise_name,
                  e.suggested_reps, e.suggested_sets, e.suggested_weight,
                  e.actual_reps, e.actual_sets, e.actual_weight, e.notes, e.sort_order
             FROM workout_log_entries e
             JOIN exercises x ON x.exercise_id = e.exercise_id
            WHERE e.log_id = %s
            ORDER BY e.sort_order, e.entry_id""", (log_id,))
    return cur.fetchall()


def save_workout_log(cur, patient_id, routine_id, workout_date, entries):
    """Create a workout_logs row and its entry rows.
    `entries` is a list of dicts with exercise_id, suggested_*, actual_*, notes."""
    try:
        pid = int(patient_id)
    except (TypeError, ValueError):
        raise ValueError("choose a patient")
    try:
        rid = int(routine_id)
    except (TypeError, ValueError):
        raise ValueError("choose a routine")
    wd = parse_date(workout_date)
    if wd is None:
        raise ValueError("a workout needs a date")
    cur.execute("SELECT 1 FROM patients WHERE patient_id = %s", (pid,))
    if not cur.fetchone():
        raise ValueError("that patient no longer exists")
    if get_routine(cur, rid) is None:
        raise ValueError("that routine no longer exists")
    if not entries:
        raise ValueError("that routine has no exercises to log")
    cur.execute(
        """INSERT INTO workout_logs (patient_id, routine_id, workout_date)
           VALUES (%s,%s,%s) RETURNING log_id""",
        (pid, rid, wd))
    log_id = cur.fetchone()["log_id"]
    for i, ent in enumerate(entries):
        try:
            eid = int(ent["exercise_id"])
        except (TypeError, ValueError, KeyError):
            raise ValueError("each log row needs an exercise")
        cur.execute(
            """INSERT INTO workout_log_entries
                   (log_id, exercise_id, suggested_reps, suggested_sets,
                    suggested_weight, actual_reps, actual_sets, actual_weight,
                    notes, sort_order)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING entry_id""",
            (log_id, eid,
             _n(ent.get("suggested_reps")), _n(ent.get("suggested_sets")),
             _n(ent.get("suggested_weight")),
             _n(ent.get("actual_reps")), _n(ent.get("actual_sets")),
             _n(ent.get("actual_weight")), _n(ent.get("notes")), i))
        entry_id = cur.fetchone()["entry_id"]
        if ent.get("sets"):
            replace_entry_sets(cur, entry_id, ent["sets"])   # also rewrites actual_* summary
    return log_id


def delete_workout_log(cur, log_id):
    cur.execute("DELETE FROM workout_logs WHERE log_id = %s", (log_id,))


# ---------------------------------------------------------------------- sets
def _num(value, what):
    """'100' / '102.5' / 100 -> Decimal-ish float; blank -> None."""
    if value is None or str(value).strip() == "":
        return None
    try:
        return float(str(value).strip().replace(",", ""))
    except ValueError:
        raise ValueError(f"{what} must be a number, not {value!r}")


def _int(value, what):
    if value is None or str(value).strip() == "":
        return None
    try:
        return int(float(str(value).strip()))
    except ValueError:
        raise ValueError(f"{what} must be a whole number, not {value!r}")


def _unit(u):
    u = (u or "lb").strip().lower()
    if u in ("kg", "kgs", "kilo", "kilos", "kilogram", "kilograms"):
        return "kg"
    return "lb"


def fmt_weight(w):
    if w is None:
        return None
    w = float(w)
    return str(int(w)) if w == int(w) else f"{w:g}"


def list_log_sets(cur, log_id):
    """Every set in a session, grouped by the caller: entry_id -> [sets]."""
    cur.execute(
        """SELECT s.set_id, s.entry_id, s.set_no, s.weight, s.weight_unit, s.reps, s.notes
             FROM workout_sets s
             JOIN workout_log_entries e ON e.entry_id = s.entry_id
            WHERE e.log_id = %s
            ORDER BY e.sort_order, e.entry_id, s.set_no""", (log_id,))
    out = {}
    for r in cur.fetchall():
        r["weight"] = float(r["weight"]) if r["weight"] is not None else None
        out.setdefault(r["entry_id"], []).append(r)
    return out


def _refresh_summary(cur, entry_id):
    """Rewrite the entry's legacy actual_* text from its sets."""
    cur.execute("SELECT weight, reps FROM workout_sets WHERE entry_id = %s ORDER BY set_no", (entry_id,))
    rows = cur.fetchall()
    if not rows:
        cur.execute("UPDATE workout_log_entries SET actual_sets = NULL, actual_reps = NULL, "
                    "actual_weight = NULL WHERE entry_id = %s", (entry_id,))
        return
    reps = [str(r["reps"]) if r["reps"] is not None else "-" for r in rows]
    wts = [fmt_weight(r["weight"]) or "-" for r in rows]
    cur.execute(
        """UPDATE workout_log_entries
              SET actual_sets = %s, actual_reps = %s, actual_weight = %s
            WHERE entry_id = %s""",
        (str(len(rows)),
         reps[0] if len(set(reps)) == 1 else ",".join(reps),
         wts[0] if len(set(wts)) == 1 else ",".join(wts),
         entry_id))


def replace_entry_sets(cur, entry_id, sets):
    """Screen save: `sets` = [{weight, reps, unit?, notes?}] in order; blanks skipped."""
    cur.execute("DELETE FROM workout_sets WHERE entry_id = %s", (entry_id,))
    n = 0
    for s in sets:
        w, r = _num(s.get("weight"), "weight"), _int(s.get("reps"), "reps")
        if w is None and r is None:
            continue
        n += 1
        cur.execute(
            """INSERT INTO workout_sets (entry_id, set_no, weight, weight_unit, reps, notes)
               VALUES (%s,%s,%s,%s,%s,%s)""",
            (entry_id, n, w, _unit(s.get("unit")), r, _n(s.get("notes"))))
    _refresh_summary(cur, entry_id)
    return n


def add_set(cur, entry_id, weight, reps, unit="lb", notes=None):
    """Append one set (voice path). Returns the new set row."""
    cur.execute("SELECT coalesce(max(set_no), 0) + 1 AS n FROM workout_sets WHERE entry_id = %s", (entry_id,))
    n = cur.fetchone()["n"]
    cur.execute(
        """INSERT INTO workout_sets (entry_id, set_no, weight, weight_unit, reps, notes)
           VALUES (%s,%s,%s,%s,%s,%s)
           RETURNING set_id, entry_id, set_no, weight, weight_unit, reps""",
        (entry_id, n, _num(weight, "weight"), _unit(unit), _int(reps, "reps"), _n(notes)))
    row = cur.fetchone()
    row["weight"] = float(row["weight"]) if row["weight"] is not None else None
    _refresh_summary(cur, entry_id)
    return row


def delete_last_set(cur, log_id):
    """Remove the most recently added set in a session. Returns it (with the
    exercise name) or None if there was nothing to remove."""
    cur.execute(
        """SELECT s.set_id, s.entry_id, s.set_no, s.weight, s.weight_unit, s.reps, x.name AS exercise_name
             FROM workout_sets s
             JOIN workout_log_entries e ON e.entry_id = s.entry_id
             JOIN exercises x ON x.exercise_id = e.exercise_id
            WHERE e.log_id = %s
            ORDER BY s.created_at DESC, s.set_id DESC
            LIMIT 1""", (log_id,))
    row = cur.fetchone()
    if not row:
        return None
    cur.execute("DELETE FROM workout_sets WHERE set_id = %s", (row["set_id"],))
    _refresh_summary(cur, row["entry_id"])
    row["weight"] = float(row["weight"]) if row["weight"] is not None else None
    return row


# ------------------------------------------------------ sessions built one set at a time
def find_log(cur, patient_id, workout_date):
    """The session for this patient on this date (latest if several), or None."""
    cur.execute(
        """SELECT w.log_id, w.routine_id, r.name AS routine_name, w.workout_date
             FROM workout_logs w JOIN routines r ON r.routine_id = w.routine_id
            WHERE w.patient_id = %s AND w.workout_date = %s
            ORDER BY w.log_id DESC LIMIT 1""", (patient_id, workout_date))
    return cur.fetchone()


def start_log(cur, patient_id, routine_id, workout_date):
    """A session with no entries yet; entries appear as sets are logged."""
    if get_routine(cur, routine_id) is None:
        raise ValueError("that routine no longer exists")
    cur.execute(
        """INSERT INTO workout_logs (patient_id, routine_id, workout_date)
           VALUES (%s,%s,%s) RETURNING log_id""", (patient_id, routine_id, workout_date))
    return cur.fetchone()["log_id"]


def find_or_create_entry(cur, log_id, exercise_id):
    """The entry row for an exercise in a session, created on first use with the
    exercise's suggested values snapshotted."""
    cur.execute("SELECT entry_id FROM workout_log_entries WHERE log_id = %s AND exercise_id = %s "
                "ORDER BY entry_id LIMIT 1", (log_id, exercise_id))
    r = cur.fetchone()
    if r:
        return r["entry_id"]
    x = get_exercise(cur, exercise_id)
    if x is None:
        raise ValueError("that exercise no longer exists")
    cur.execute("SELECT coalesce(max(sort_order), -1) + 1 AS n FROM workout_log_entries WHERE log_id = %s", (log_id,))
    n = cur.fetchone()["n"]
    cur.execute(
        """INSERT INTO workout_log_entries
               (log_id, exercise_id, suggested_reps, suggested_sets, suggested_weight, sort_order)
           VALUES (%s,%s,%s,%s,%s,%s) RETURNING entry_id""",
        (log_id, exercise_id, x["suggested_reps"], x["suggested_sets"], x["suggested_weight"], n))
    return cur.fetchone()["entry_id"]


_SMALL_NUMBERS = {"one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
                  "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10"}


def _spoken(name):
    """lower, trim, 'routine one' -> 'routine 1' (names are often numbered)."""
    q = (name or "").strip().lower()
    return " ".join(_SMALL_NUMBERS.get(w, w) for w in q.split())


def _fuzzy(cur, table, id_col, q, min_sim):
    """pg_trgm best match. Whole-string similarity always; word_similarity (a
    substring match) only for one-word queries, otherwise 'bench press' would
    find 'Incline Press' on the shared word."""
    if not q:
        return None
    if " " in q:
        sim_sql = "similarity(lower(name), %s)"
        params = (q,)
    else:
        sim_sql = "greatest(similarity(lower(name), %s), word_similarity(%s, lower(name)))"
        params = (q, q)
    cur.execute(f"SELECT {id_col}, name, {sim_sql} AS sim FROM {table} ORDER BY sim DESC, name LIMIT 1", params)
    r = cur.fetchone()
    if not r or float(r["sim"]) < min_sim:
        return None
    # Numbered names: "routine 3" must not become "Routine 1" on letters alone.
    qn, rn = re.findall(r"\d+", q), re.findall(r"\d+", r["name"])
    if qn and rn and qn != rn:
        return None
    return r


def fuzzy_exercise(cur, name, min_sim=0.45):
    """Best exercise for a spoken name ('pec deck' finds 'Pec Deck Flyes',
    'rows' finds 'Rows'). None below min_sim -- the caller offers to add it."""
    return _fuzzy(cur, "exercises", "exercise_id", _spoken(name), min_sim)


def fuzzy_routine(cur, name, min_sim=0.35):
    return _fuzzy(cur, "routines", "routine_id", _spoken(name), min_sim)


def log_summary(cur, log_id):
    """[{exercise_name, sets:[{set_no, weight, weight_unit, reps}]}] for speech/screen."""
    entries = list_log_entries(cur, log_id)
    sets = list_log_sets(cur, log_id)
    return [{"exercise_name": e["exercise_name"], "entry_id": e["entry_id"],
             "sets": sets.get(e["entry_id"], [])} for e in entries]


# -------------------------------------------------------------- daily calendar
def list_active_routines(cur, on_date=None):
    """Routines active on on_date (default today) that have at least one exercise.
    Active = (start_date IS NULL or start_date <= on_date) and
             (end_date IS NULL or end_date >= on_date)."""
    on_date = on_date or datetime.date.today()
    cur.execute(
        """SELECT r.routine_id, r.name, r.start_date, r.end_date,
                  count(re.routine_exercise_id) AS exercise_count
             FROM routines r
             JOIN routine_exercises re ON re.routine_id = r.routine_id
            WHERE (r.start_date IS NULL OR r.start_date <= %s)
              AND (r.end_date IS NULL OR r.end_date >= %s)
            GROUP BY r.routine_id
            ORDER BY lower(r.name), r.routine_id""",
        (on_date, on_date))
    return cur.fetchall()


def log_dates_in_range(cur, patient_id, routine_ids, start_date, end_date):
    """Set of (routine_id, workout_date) that already have a log in [start, end]."""
    if not routine_ids or not patient_id:
        return set()
    cur.execute(
        """SELECT routine_id, workout_date FROM workout_logs
            WHERE patient_id = %s
              AND routine_id = ANY(%s)
              AND workout_date BETWEEN %s AND %s""",
        (patient_id, list(routine_ids), start_date, end_date))
    return {(r["routine_id"], r["workout_date"]) for r in cur.fetchall()}


def sync_daily_checks(cur, patient_id, routine_id, checked_dates,
                      window_start, window_end):
    """Align workout_logs with calendar checkmarks for one patient+routine.
    Checked days without a log get a stub session (suggested fields filled from
    the routine; actuals left blank for the Log screen). Unchecked days lose
    every log for that patient/routine/date in the window -- EXCEPT a session
    that has logged sets (2026-11-22, the user: accidents happen). Those stay,
    the day stays checked, and the date is returned so the page can say so.
    Returns the sorted list of dates that were kept."""
    try:
        pid = int(patient_id)
        rid = int(routine_id)
    except (TypeError, ValueError):
        raise ValueError("patient and routine are required")
    routine = get_routine(cur, rid)
    if routine is None:
        raise ValueError(f"routine {rid} not found")
    checked = {parse_date(d) for d in checked_dates}
    checked.discard(None)

    cur.execute(
        """SELECT log_id, workout_date FROM workout_logs
            WHERE patient_id = %s AND routine_id = %s
              AND workout_date BETWEEN %s AND %s""",
        (pid, rid, window_start, window_end))
    # date -> list of log_ids (duplicates possible)
    existing = {}
    for r in cur.fetchall():
        existing.setdefault(r["workout_date"], []).append(r["log_id"])

    exercises = list_routine_exercises(cur, rid)
    kept = set()
    day = window_start
    while day <= window_end:
        start = routine["start_date"]
        end = routine["end_date"]
        if start is not None and day < start:
            day += datetime.timedelta(days=1)
            continue
        if end is not None and day > end:
            day += datetime.timedelta(days=1)
            continue
        want = day in checked
        have = day in existing
        if want and not have:
            if not exercises:
                raise ValueError(
                    f"routine {routine['name']!r} has no exercises to log")
            entries = [{
                "exercise_id": e["exercise_id"],
                "suggested_reps": e["suggested_reps"],
                "suggested_sets": e["suggested_sets"],
                "suggested_weight": e["suggested_weight"],
                "actual_reps": None,
                "actual_sets": None,
                "actual_weight": None,
                "notes": e["notes"],
            } for e in exercises]
            save_workout_log(cur, pid, rid, day, entries)
        elif not want and have:
            for lid in existing[day]:
                if log_has_sets(cur, lid):
                    kept.add(day)                  # sets are removed on the day screen, never by a tick box
                else:
                    delete_workout_log(cur, lid)
        day += datetime.timedelta(days=1)
    return sorted(kept)


def log_has_sets(cur, log_id):
    cur.execute(
        """SELECT 1 FROM workout_sets s JOIN workout_log_entries e ON e.entry_id = s.entry_id
            WHERE e.log_id = %s LIMIT 1""", (log_id,))
    return cur.fetchone() is not None


# ------------------------------------------------------------ day screen (2026-11-22)
# Routine | Exercise | Date | Set | Reps | Weight, one row per set. Same tables as
# the Log screen and Albert's voice logging: a (patient, routine, date) session in
# workout_logs, one workout_log_entries row per exercise, one workout_sets row per
# set (UNIQUE entry_id + set_no, i.e. date + routine + exercise + set).
def day_logs(cur, patient_id, workout_date):
    """Sessions logged for this patient on this date: [{log_id, routine_id, routine_name, set_count}]."""
    cur.execute(
        """SELECT w.log_id, w.routine_id, r.name AS routine_name, count(s.set_id) AS set_count
             FROM workout_logs w
             JOIN routines r ON r.routine_id = w.routine_id
             LEFT JOIN workout_log_entries e ON e.log_id = w.log_id
             LEFT JOIN workout_sets s ON s.entry_id = e.entry_id
            WHERE w.patient_id = %s AND w.workout_date = %s
            GROUP BY w.log_id, r.name
            ORDER BY (count(s.set_id) > 0) DESC, w.log_id DESC""", (patient_id, workout_date))
    return cur.fetchall()


def logged_set_dates(cur, patient_id, start_date, end_date):
    """Dates in [start, end] with at least one set saved for this patient."""
    if not patient_id:
        return set()
    cur.execute(
        """SELECT DISTINCT w.workout_date
             FROM workout_logs w
             JOIN workout_log_entries e ON e.log_id = w.log_id
             JOIN workout_sets s ON s.entry_id = e.entry_id
            WHERE w.patient_id = %s AND w.workout_date BETWEEN %s AND %s""",
        (patient_id, start_date, end_date))
    return {r["workout_date"] for r in cur.fetchall()}


def logged_set_pairs(cur, patient_id, start_date, end_date):
    """{(routine_id, date)} in [start, end] with at least one set saved: the
    calendar shows those days ticked and locked until the sets are removed."""
    if not patient_id:
        return set()
    cur.execute(
        """SELECT DISTINCT w.routine_id, w.workout_date
             FROM workout_logs w
             JOIN workout_log_entries e ON e.log_id = w.log_id
             JOIN workout_sets s ON s.entry_id = e.entry_id
            WHERE w.patient_id = %s AND w.workout_date BETWEEN %s AND %s""",
        (patient_id, start_date, end_date))
    return {(r["routine_id"], r["workout_date"]) for r in cur.fetchall()}


def _day_log_id(cur, patient_id, routine_id, workout_date):
    """The session for (patient, routine, date): the one with sets, else the latest."""
    cur.execute(
        """SELECT w.log_id
             FROM workout_logs w
             LEFT JOIN workout_log_entries e ON e.log_id = w.log_id
             LEFT JOIN workout_sets s ON s.entry_id = e.entry_id
            WHERE w.patient_id = %s AND w.routine_id = %s AND w.workout_date = %s
            GROUP BY w.log_id
            ORDER BY (count(s.set_id) > 0) DESC, w.log_id DESC
            LIMIT 1""", (patient_id, routine_id, workout_date))
    r = cur.fetchone()
    return r["log_id"] if r else None


def day_rows(cur, patient_id, routine_id, workout_date):
    """-> (log_id or None, rows, unit). rows = [{exercise_id, exercise_name,
    sets:[{set_no, reps, weight}]}]: the routine's exercises in order, then any
    other exercise logged in that session. Every exercise has at least one set
    row (set 1, blank) so there is always a line to type into."""
    log_id = _day_log_id(cur, patient_id, routine_id, workout_date)
    rows, by_ex = [], {}
    for x in list_routine_exercises(cur, routine_id):
        if x["exercise_id"] in by_ex:
            continue
        r = {"exercise_id": x["exercise_id"], "exercise_name": x["name"], "sets": []}
        by_ex[x["exercise_id"]] = r
        rows.append(r)
    unit = "lb"
    if log_id:
        sets = list_log_sets(cur, log_id)
        for e in list_log_entries(cur, log_id):
            r = by_ex.get(e["exercise_id"])
            if r is None:
                r = {"exercise_id": e["exercise_id"], "exercise_name": e["exercise_name"], "sets": []}
                by_ex[e["exercise_id"]] = r
                rows.append(r)
            for s in sets.get(e["entry_id"], []):
                r["sets"].append({"set_no": len(r["sets"]) + 1, "reps": s["reps"], "weight": s["weight"]})
                unit = s["weight_unit"] or unit
    for r in rows:
        if not r["sets"]:
            r["sets"].append({"set_no": 1, "reps": None, "weight": None})
    return log_id, rows, unit


def upsert_entry_sets(cur, entry_id, sets, unit="lb"):
    """Write an exercise's sets in order: blank rows dropped, the rest numbered
    1..n and upserted on (entry_id, set_no) -- created_at survives an edit --
    and any higher set numbers removed. Returns n."""
    clean = []
    for s in sets:
        w, r = _num(s.get("weight"), "weight"), _int(s.get("reps"), "reps")
        if w is None and r is None:
            continue
        if (w is not None and w < 0) or (r is not None and r < 0):
            raise ValueError("reps and weight can't be negative")
        clean.append((w, r))
    u = _unit(unit)
    for n, (w, r) in enumerate(clean, start=1):
        cur.execute(
            """INSERT INTO workout_sets (entry_id, set_no, weight, weight_unit, reps)
               VALUES (%s,%s,%s,%s,%s)
               ON CONFLICT (entry_id, set_no) DO UPDATE
                  SET weight = EXCLUDED.weight, weight_unit = EXCLUDED.weight_unit,
                      reps = EXCLUDED.reps, updated_at = now()
                WHERE (workout_sets.weight, workout_sets.weight_unit, workout_sets.reps)
                      IS DISTINCT FROM (EXCLUDED.weight, EXCLUDED.weight_unit, EXCLUDED.reps)""",
            (entry_id, n, w, u, r))
    cur.execute("DELETE FROM workout_sets WHERE entry_id = %s AND set_no > %s", (entry_id, len(clean)))
    _refresh_summary(cur, entry_id)
    return len(clean)


def save_day(cur, patient_id, routine_id, workout_date, rows, unit="lb"):
    """Day screen Save. rows = [{exercise_id, reps, weight}] in screen order
    (an exercise's sets are consecutive). -> (log_id or None, sets saved).
    A session is created only when there is something to save; an exercise
    left blank clears its sets but keeps its entry."""
    try:
        pid, rid = int(patient_id), int(routine_id)
    except (TypeError, ValueError):
        raise ValueError("patient and routine are required")
    wd = parse_date(workout_date)
    if wd is None:
        raise ValueError("a workout needs a date")
    if get_routine(cur, rid) is None:
        raise ValueError("that routine no longer exists")
    order, groups = [], {}
    for row in rows:
        try:
            eid = int(row.get("exercise_id"))
        except (TypeError, ValueError):
            raise ValueError("each row needs an exercise")
        if eid not in groups:
            groups[eid] = []
            order.append(eid)
        groups[eid].append(row)
    # validate everything before writing anything
    filled = {eid: [s for s in groups[eid]
                    if _num(s.get("weight"), "weight") is not None or _int(s.get("reps"), "reps") is not None]
              for eid in order}
    log_id = _day_log_id(cur, pid, rid, wd)
    if log_id is None:
        if not any(filled.values()):
            return None, 0
        log_id = start_log(cur, pid, rid, wd)
    total = 0
    for eid in order:
        cur.execute("SELECT entry_id FROM workout_log_entries WHERE log_id = %s AND exercise_id = %s "
                    "ORDER BY entry_id LIMIT 1", (log_id, eid))
        r = cur.fetchone()
        if r is None and not filled[eid]:
            continue
        entry_id = r["entry_id"] if r else find_or_create_entry(cur, log_id, eid)
        total += upsert_entry_sets(cur, entry_id, groups[eid], unit)
    return log_id, total
