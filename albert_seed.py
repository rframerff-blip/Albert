#!/usr/bin/env python3
"""albert_seed.py -- the catalogue of collection questions Albert can answer.

    python albert_seed.py            # add what's missing, leave the rest
    python albert_seed.py --list     # show the catalogue and which are present

Why this exists. Albert answers only from validated cache entries and notes.
Questions ABOUT a collection ("what routines do I have", "how many workouts
this month") never got validated because nobody asked them on the Ask screen,
so Albert declined them. Instead of a regex per question (the road to nowhere)
each is one ordinary cache entry: a question, read-only SQL, and a parameter
spec. The embedding search then serves every paraphrase at >= 0.60, and the
parameter filler (ask_headless._fill_params) supplies what the user actually
said -- a period, a routine, an exercise, an analyte, a drug -- and nothing
else.

Rules for a seed:
  - SELECT only; the ask_readonly role enforces it anyway.
  - Alias the ONE output column with the plural noun the sentence needs
    ("count(*) AS workouts", "name AS routines"): the speech renderer says
    "3 routines. Routine 1. Routine 2. ..." / "4 workouts this month."
  - A period is two slots named period_start / period_end (dates, end
    exclusive). No period in the question means all time.
  - Re-running is safe: a seed whose question already exists is skipped.
  - Entries are ordinary cache rows: visible and editable on the Ask screen,
    restamped on schema drift like any other.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

PERIOD = [{"name": "period_start", "type": "date", "meaning": "start of the period the user named (inclusive)"},
          {"name": "period_end", "type": "date", "meaning": "end of the period (exclusive)"}]
ROUTINE = [{"name": "routine_name", "type": "text", "meaning": "workout routine name"}]
EXERCISE = [{"name": "exercise_name", "type": "text", "meaning": "exercise name"}]

SEEDS = [
    # ---- workouts: the collection. A workout counts only if it has saved sets
    # (2026-11-22), the same rule as the calendar's green check.
    ("What routines do I have?",
     "SELECT name AS routines FROM routines ORDER BY lower(name)", [],
     "names of all workout routines"),
    ("What exercises do I have in my exercise list?",
     "SELECT name AS exercises FROM exercises ORDER BY lower(name)", [],
     "names of all exercises on the masterlist"),
    ("What exercises are in routine 1?",
     "SELECT x.name AS exercises FROM routine_exercises re "
     "JOIN exercises x ON x.exercise_id = re.exercise_id "
     "JOIN routines r ON r.routine_id = re.routine_id "
     "WHERE r.name = %s ORDER BY re.sort_order, lower(x.name)", ROUTINE,
     "exercises in one routine, in order (routine name is the parameter)"),
    ("How many workouts did I do this month?",
     "SELECT count(*) AS workouts FROM workout_logs w WHERE w.workout_date >= %s AND w.workout_date < %s "
     "AND EXISTS (SELECT 1 FROM workout_sets_flat f WHERE f.log_id = w.log_id)", PERIOD,
     "number of workouts in a period"),
    ("How many sets did I do this month?",
     "SELECT count(*) AS sets FROM workout_sets_flat WHERE workout_date >= %s AND workout_date < %s", PERIOD,
     "number of sets logged in a period"),
    ("List my workouts this month.",
     "SELECT w.workout_date, r.name AS routine FROM workout_logs w JOIN routines r ON r.routine_id = w.routine_id "
     "WHERE w.workout_date >= %s AND w.workout_date < %s AND EXISTS (SELECT 1 FROM workout_sets_flat f WHERE f.log_id = w.log_id) "
     "ORDER BY w.workout_date DESC", PERIOD,
     "workout dates and routines in a period"),
    ("When was my last workout?",
     "SELECT w.workout_date, r.name AS routine FROM workout_logs w JOIN routines r ON r.routine_id = w.routine_id "
     "WHERE EXISTS (SELECT 1 FROM workout_sets_flat f WHERE f.log_id = w.log_id) ORDER BY w.workout_date DESC LIMIT 1", [],
     "date and routine of the most recent workout"),
    ("When did I last do bench press?",
     "SELECT max(workout_date) AS last_done FROM workout_sets_flat WHERE exercise_name = %s", EXERCISE,
     "most recent date an exercise was logged (exercise name is the parameter)"),
    ("What was my heaviest set for bench press?",
     "SELECT workout_date, weight, weight_unit, reps FROM workout_sets_flat WHERE exercise_name = %s "
     "AND weight IS NOT NULL ORDER BY weight DESC, reps DESC LIMIT 1", EXERCISE,
     "heaviest logged set of an exercise (exercise name is the parameter)"),
    # ---- labs: the collection
    ("How many lab reports do I have?",
     "SELECT count(*) AS lab_reports FROM lab_reports", [],
     "number of lab reports"),
    ("When was my last lab report?",
     "SELECT test_date, facility FROM lab_reports ORDER BY test_date DESC NULLS LAST LIMIT 1", [],
     "date and facility of the most recent lab report"),
    ("Which labs did I have this month?",
     "SELECT test_date, facility, panel_category AS panel FROM lab_reports "
     "WHERE test_date >= %s AND test_date < %s ORDER BY test_date DESC", PERIOD,
     "lab reports in a period"),
    # ---- drugs: the collection (the active list has its own fixed route)
    ("How many drugs are on my masterlist?",
     "SELECT count(*) AS drugs FROM drugs", [],
     "number of drugs catalogued"),
    ("What peptides are on my drug list?",
     "SELECT name AS peptides FROM drugs WHERE classification ILIKE '%peptide%' ORDER BY lower(name)", [],
     "drugs classified as peptides"),
    ("What steroids are on my drug list?",
     # ('%steroid%' would trip the engine's %s placeholder scan: % followed by s.)
     "SELECT name AS steroids FROM drugs WHERE classification ILIKE 'steroid%' ORDER BY lower(name)", [],
     "drugs classified as steroids"),
]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--list", action="store_true", help="show the catalogue and which entries exist")
    a = ap.parse_args()
    from blueprints.ask import AskEngine, AskError
    eng = AskEngine()
    with eng._connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT question FROM cached_queries")
        have = {r["question"].strip().lower() for r in cur.fetchall()}
    added = 0
    for question, sql, spec, summary in SEEDS:
        present = question.strip().lower() in have
        if a.list:
            print(f"  [{'x' if present else ' '}] {question}")
            continue
        if present:
            continue
        # Prove it on the live schema before saving: a seed that does not run
        # is a bug here, not a cache entry.
        try:
            probe = []
            for p in spec:
                probe.append("2000-01-01" if p["type"] == "date" else "x")
            eng.execute_readonly(sql, probe)
        except AskError as e:
            print(f"  SKIP (does not run): {question}\n        {e}")
            continue
        eng.save_entry(question, "sql", summary, "seed", sql_template=sql, param_spec=spec)
        print(f"  added: {question}")
        added += 1
    if not a.list:
        print(f"{added} added, {len(SEEDS) - added} already present.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
