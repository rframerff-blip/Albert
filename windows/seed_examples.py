#!/usr/bin/env python3
"""Seed clearly fictional [Example] records into a brand-new Albert database.

Runs automatically once during fresh Windows installation (after PostgreSQL
schema creation and MiniLM model verification). Safe to re-run:
- If ANY user-data table already contains a row, it exits immediately without
  modifying anything.
- Inserts 2 obviously fictional [Example] records into every user-data area
  plus 2 [Example] playlists (stored as notes titled "Playlist [Example] ...").
- Computes 384-dim MiniLM embeddings for notes, memories, chunks, and lab
  summaries using recall.load_model() when available (unless --no-embed).
"""
import argparse
import hashlib
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import psycopg
from psycopg.rows import dict_row


USER_TABLES = (
    "notes",
    "patients",
    "lab_reports",
    "drugs",
    "exercises",
    "workout_logs",
    "receipts",
    "general_documents",
    "vendors",
    "purchase_orders",
    "portfolio_snapshots",
    "memories",
    "mm.realized_trades",
)


def _vec_literal(vec):
    if vec is None:
        return None
    return "[" + ",".join(f"{float(x):.6f}" for x in vec) + "]"


def _load_embedder(no_embed=False):
    if no_embed:
        return None
    try:
        import recall
        model = recall.load_model()
        def _embed(text):
            return _vec_literal(model.encode([text], normalize_embeddings=True)[0])
        return _embed
    except Exception as exc:  # noqa: BLE001
        print(f"seed_examples: embedding skipped ({exc})", file=sys.stderr)
        return None


def _is_empty_database(cur):
    for table in USER_TABLES:
        cur.execute(f"SELECT 1 FROM {table} LIMIT 1")
        if cur.fetchone() is not None:
            return False, table
    return True, None


def seed(conn, no_embed=False):
    with conn.cursor() as cur:
        empty, non_empty_table = _is_empty_database(cur)
        if not empty:
            return False, f"database already has data in {non_empty_table}; skipped"

        embed = _load_embedder(no_embed=no_embed)
        def emb(text):
            return embed(text) if embed is not None else None

        # 1. Sample patient (used by labs, drugs, workouts)
        cur.execute(
            """INSERT INTO patients (first_name, last_name, birthdate)
               VALUES (%s, %s, %s)
               RETURNING patient_id""",
            ("Sample", "Person", "1980-01-15"),
        )
        patient_id = cur.fetchone()["patient_id"]

        # 2. Notes (2 general notes) + Playlists (2 playlists stored as "Playlist ..." notes)
        notes_data = [
            (
                "[Example] Home Maintenance Checklist",
                "Fictional example note — safe to delete.\n"
                "- Replace HVAC air filter every 90 days\n"
                "- Test smoke detector batteries\n"
                "- Flush water heater once a year",
                "2026-06-15",
                ["House Tasks", "Example Maintenance"],
            ),
            (
                "[Example] Coffee Bean Tasting Notes",
                "Fictional example note — safe to delete.\n"
                "- Sample Roasters Medium Roast: nutty, cocoa finish, 1:16 pour-over\n"
                "- Fictional Valley Light Roast: citrus notes, grind slightly finer",
                None,
                ["Coffee Notes"],
            ),
            (
                "Playlist [Example] Morning Acoustic",
                "# Fictional example playlist — safe to delete.\n"
                "The Sample Trio, Sunrise Porch\n"
                "Fictional Folk Band, River Road\n"
                "Demo Acoustic Duo, Quiet Coffee\n"
                "Example Strings, Golden Hour",
                None,
                ["Morning Acoustic", "Playlist Morning Acoustic"],
            ),
            (
                "Playlist [Example] Focus Instrumentals",
                "# Fictional example playlist — safe to delete.\n"
                "Demo Piano Project, Quiet Rain\n"
                "Example Quartet, Study Hall\n"
                "Sample Lo-Fi Collective, Clear Desk\n"
                "Fictional Strings, Evening Calm",
                None,
                ["Focus Instrumentals", "Playlist Focus Instrumentals"],
            ),
        ]
        for title, body, note_date, aliases in notes_data:
            vec_text = f"{title}\n\n{' '.join(aliases)}\n\n{body}" if aliases else f"{title}\n\n{body}"
            cur.execute(
                """INSERT INTO notes (title, body, note_date, aliases, embedding)
                   VALUES (%s, %s, %s, %s, %s::vector)""",
                (title, body, note_date, aliases, emb(vec_text)),
            )

        # 3. Lab Reports (2 reports with sample results)
        labs_data = [
            (
                "[Example] Sample Medical Clinic",
                "lipid",
                "2026-01-15",
                "2026-01-16",
                "EXAMPLE-LAB-001",
                "Dr. Jordan Sample",
                "[Example] Fictional lipid panel for demonstration only (not real medical data).",
                [
                    ("LDL", "105.0", 105.0, "mg/dL", "<100", "H"),
                    ("HDL", "55.0", 55.0, "mg/dL", ">40", None),
                    ("Total Cholesterol", "178.0", 178.0, "mg/dL", "<200", None),
                ],
            ),
            (
                "[Example] Sample Medical Clinic",
                "chemistry",
                "2026-02-15",
                "2026-02-16",
                "EXAMPLE-LAB-002",
                "Dr. Jordan Sample",
                "[Example] Fictional basic chemistry panel for demonstration only (not real medical data).",
                [
                    ("Fasting Blood Sugar", "90.0", 90.0, "mg/dL", "70-99", None),
                    ("Creatinine", "0.95", 0.95, "mg/dL", "0.7-1.3", None),
                    ("eGFR", "95", 95.0, "mL/min", ">60", None),
                ],
            ),
        ]
        for facility, cat, tdate, rdate, sid, doc, summary, results in labs_data:
            cur.execute(
                """INSERT INTO lab_reports
                   (patient_id, facility, panel_category, test_date, report_date,
                    sample_id, ordering_physician, summary, summary_embedding)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::vector)
                   RETURNING id""",
                (patient_id, facility, cat, tdate, rdate, sid, doc, summary, emb(summary)),
            )
            rep_id = cur.fetchone()["id"]
            for tname, vtxt, vnum, unit, rrange, flag in results:
                cur.execute(
                    """INSERT INTO lab_results
                       (report_id, test_name, value_text, value_num, unit, ref_range, flag)
                       VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                    (rep_id, tname, vtxt, vnum, unit, rrange, flag),
                )

        # 4. Medications / Drug Masterlist, Courses & Drug Calendar Log (2 each)
        drugs_data = [
            (
                "[Example] Vitamin D3",
                "Vitamin/Mineral",
                "Fictional example supplement entry for demonstration only. Safe to delete.",
                "1000 IU daily with food",
                "Example entry — not real medical advice.",
                "2026-01-01",
                "1000 IU daily",
                "2026-03-01",
                "[Example] Taken with breakfast (sample log entry).",
            ),
            (
                "[Example] Daily Multivitamin",
                "Vitamin/Mineral",
                "Fictional example vitamin entry for demonstration only. Safe to delete.",
                "1 tablet daily",
                "Example entry — not real medical advice.",
                "2026-01-01",
                "1 tablet daily",
                "2026-03-02",
                "[Example] Taken in the morning (sample log entry).",
            ),
        ]
        for name, cls, desc, rec, comm, start, dose, log_date, log_note in drugs_data:
            cur.execute(
                """INSERT INTO drugs (name, classification, description, recommended_dosages, comments)
                   VALUES (%s, %s, %s, %s, %s)
                   RETURNING drug_id""",
                (name, cls, desc, rec, comm),
            )
            drug_id = cur.fetchone()["drug_id"]
            cur.execute(
                """INSERT INTO drug_courses (patient_id, drug_id, start_date, dosage, comment, cycle_flag)
                   VALUES (%s, %s, %s, %s, %s, 'C')
                   RETURNING course_id""",
                (patient_id, drug_id, start, dose, "Fictional example course — safe to delete."),
            )
            course_id = cur.fetchone()["course_id"]
            cur.execute(
                """INSERT INTO drug_log (course_id, entry_date, dosage, note)
                   VALUES (%s, %s, %s, %s)""",
                (course_id, log_date, dose, log_note),
            )

        # 5. Workouts (2 exercises, 2 routines, 2 workout logs with entries & sets)
        cur.execute(
            """INSERT INTO exercises (name, suggested_reps, suggested_sets, suggested_weight, notes)
               VALUES (%s, %s, %s, %s, %s) RETURNING exercise_id""",
            ("[Example] Bodyweight Squats", "12", "3", "0", "Fictional example exercise — safe to delete."),
        )
        ex1 = cur.fetchone()["exercise_id"]
        cur.execute(
            """INSERT INTO exercises (name, suggested_reps, suggested_sets, suggested_weight, notes)
               VALUES (%s, %s, %s, %s, %s) RETURNING exercise_id""",
            ("[Example] Dumbbell Rows", "10", "3", "20", "Fictional example exercise — safe to delete."),
        )
        ex2 = cur.fetchone()["exercise_id"]

        cur.execute(
            """INSERT INTO routines (name, start_date) VALUES (%s, %s) RETURNING routine_id""",
            ("[Example] Morning Strength A", "2026-01-01"),
        )
        rt1 = cur.fetchone()["routine_id"]
        cur.execute(
            """INSERT INTO routines (name, start_date) VALUES (%s, %s) RETURNING routine_id""",
            ("[Example] Quick Mobility B", "2026-01-01"),
        )
        rt2 = cur.fetchone()["routine_id"]

        cur.execute("INSERT INTO routine_exercises (routine_id, exercise_id, sort_order) VALUES (%s, %s, 1), (%s, %s, 2), (%s, %s, 1)",
                    (rt1, ex1, rt1, ex2, rt2, ex1))

        for r_id, ex_id, wdate, weight, reps in (
            (rt1, ex1, "2026-02-20", None, 12),
            (rt2, ex2, "2026-02-24", 20.0, 10),
        ):
            cur.execute(
                """INSERT INTO workout_logs (patient_id, routine_id, workout_date)
                   VALUES (%s, %s, %s) RETURNING log_id""",
                (patient_id, r_id, wdate),
            )
            log_id = cur.fetchone()["log_id"]
            cur.execute(
                """INSERT INTO workout_log_entries
                   (log_id, exercise_id, suggested_reps, suggested_sets, suggested_weight,
                    actual_reps, actual_sets, actual_weight, notes, sort_order)
                   VALUES (%s, %s, %s, '3', %s, %s, '3', %s, %s, 1)
                   RETURNING entry_id""",
                (log_id, ex_id, str(reps), str(weight or 0), str(reps),
                 str(weight or 0), "[Example] Sample workout entry — safe to delete."),
            )
            entry_id = cur.fetchone()["entry_id"]
            for set_no in (1, 2, 3):
                cur.execute(
                    """INSERT INTO workout_sets (entry_id, set_no, weight, weight_unit, reps, notes)
                       VALUES (%s, %s, %s, 'lb', %s, %s)""",
                    (entry_id, set_no, weight, reps, "[Example] Sample set"),
                )

        # 6. Receipts (2 fictional receipts)
        receipts_data = [
            ("[Example] Maple Street Grocers", "2026-02-10", 42.50, "USD", "Groceries",
             "[Example] Fictional grocery receipt for demonstration only. Safe to delete."),
            ("[Example] Corner Hardware Supply", "2026-02-18", 19.75, "USD", "Household",
             "[Example] Fictional hardware receipt for demonstration only. Safe to delete."),
        ]
        for merch, tdate, amt, curr, cat, notes in receipts_data:
            cur.execute(
                """INSERT INTO receipts (merchant_name, transaction_date, total_amount, currency, category, notes)
                   VALUES (%s, %s, %s, %s, %s, %s)""",
                (merch, tdate, amt, curr, cat, notes),
            )

        # 7. General Documents (2 fictional documents)
        docs_data = [
            (
                "[Example] Appliance Warranty Summary",
                "HOME",
                "[Example] Fictional warranty summary for a SampleCo Toaster Oven (2-year limited warranty). Safe to delete.",
                "example-appliance-warranty.pdf",
            ),
            (
                "[Example] Vehicle Service Checklist",
                "AUTO",
                "[Example] Fictional maintenance checklist: oil change every 5,000 miles, tire rotation every 7,500 miles. Safe to delete.",
                "example-vehicle-checklist.pdf",
            ),
        ]
        for title, gcode, body, fname in docs_data:
            cur.execute(
                """INSERT INTO general_documents (title, group_code, extracted_text, original_filename)
                   VALUES (%s, %s, %s, %s)""",
                (title, gcode, body, fname),
            )

        # 8. Purchasing (2 vendors, 2 purchase orders, 2 quotes)
        cur.execute("SELECT type_id FROM purchase_type WHERE name = 'Quote request' LIMIT 1")
        row = cur.fetchone()
        ptype_id = row["type_id"] if row else 1

        vendors_orders = [
            (
                "[Example] Northwind Office Supply", "online", "Sampleville",
                "[Example] Copy Paper A4", "500 sheets", "box", "2 boxes", "Under $20",
                18.50, "USD", "box of 500",
            ),
            (
                "[Example] Riverside Paper Co.", "shop", "Sampleville",
                "[Example] Ballpoint Pens (Blue)", "12-pack", "pack", "3 packs", "Under $15",
                12.00, "USD", "pack of 12",
            ),
        ]
        for vname, vtype, city, item, strength, form, qty, budget, price, curr, unit in vendors_orders:
            cur.execute(
                """INSERT INTO vendors (name, vendor_type, source, city, notes)
                   VALUES (%s, %s, 'manual', %s, %s) RETURNING vendor_id""",
                (vname, vtype, city, "[Example] Fictional vendor for demonstration only. Safe to delete."),
            )
            vid = cur.fetchone()["vendor_id"]
            cur.execute(
                """INSERT INTO purchase_orders
                   (order_type_id, item_name, strength_size, form, quantity, budget, status)
                   VALUES (%s, %s, %s, %s, %s, %s, 'saved') RETURNING order_id""",
                (ptype_id, item, strength, form, qty, budget),
            )
            oid = cur.fetchone()["order_id"]
            cur.execute(
                """INSERT INTO purchase_quotes
                   (order_id, vendor_id, status, price, currency, unit, notes)
                   VALUES (%s, %s, 'quoted', %s, %s, %s, %s)""",
                (oid, vid, price, curr, unit, "[Example] Sample quote — safe to delete."),
            )

        # 9. Money / Portfolio (1 snapshot with 2 fictional positions) & 2 fictional realized trades
        cur.execute(
            """INSERT INTO portfolio_snapshots
               (as_of, equity, market_value, cash, day_change, day_change_pct, positions, source)
               VALUES ('2026-02-28T21:00:00+00:00', 2500.00, 2000.00, 500.00, 15.00, 0.60, 2, 'example')
               RETURNING snapshot_id"""
        )
        snap_id = cur.fetchone()["snapshot_id"]
        for sym, name, atype, qty, avg, price, eq, ret, retp, wt in (
            ("EXMP", "[Example] Example Corp", "stock", 10, 100.00, 110.00, 1100.00, 100.00, 10.00, 55.00),
            ("SMPL", "[Example] Sample Index ETF", "etf", 10, 85.00, 90.00, 900.00, 50.00, 5.88, 45.00),
        ):
            cur.execute(
                """INSERT INTO portfolio_positions
                   (snapshot_id, as_of, symbol, name, asset_type, quantity, avg_cost, price,
                    equity, day_change_pct, total_return, total_return_pct, weight_pct)
                   VALUES (%s, '2026-02-28T21:00:00+00:00', %s, %s, %s, %s, %s, %s, %s, 0.50, %s, %s, %s)""",
                (snap_id, sym, name, atype, qty, avg, price, eq, ret, retp, wt),
            )

        for t_at, sym, qty, price, gain in (
            ("2026-02-12T15:00:00+00:00", "EXMP", 5, 108.00, 40.00),
            ("2026-02-20T16:30:00+00:00", "SMPL", 4, 92.00, 28.00),
        ):
            cur.execute(
                """INSERT INTO mm.realized_trades
                   (broker, account_last4, traded_at, symbol, action, quantity, price,
                    realized_gain, order_type, source, cohort)
                   VALUES ('example', '0000', %s, %s, 'sell', %s, %s, %s, 'limit', 'example_seed', 'new')""",
                (t_at, sym, qty, price, gain),
            )

        # 10. Memories / AI Conversations (2 fictional memories + paragraph chunks)
        memories_data = [
            (
                "example",
                "example-conv-001",
                "[Example] Planning a Raised Garden Bed",
                "2026-02-01",
                "What soil mix works well for a small raised vegetable bed?",
                "[Example] A balanced raised-bed mix is roughly one-third compost, one-third coco coir "
                "or peat moss, and one-third coarse perlite or vermiculite for drainage. This is "
                "fictional sample data for testing search and is safe to delete.",
            ),
            (
                "example",
                "example-conv-002",
                "[Example] Sourdough Starter Feeding Ratio",
                "2026-02-05",
                "What is a simple daily feeding ratio for a sourdough starter?",
                "[Example] A common room-temperature maintenance ratio is 1:1:1 by weight — equal parts "
                "starter, unbleached flour, and water — fed once or twice a day. This is fictional "
                "sample data for testing search and is safe to delete.",
            ),
        ]
        for src, cid, title, created, q, a in memories_data:
            md5 = hashlib.md5(a.encode("utf-8")).hexdigest()
            a_emb = emb(f"{title}\n\n{q}\n\n{a}")
            cur.execute(
                """INSERT INTO memories
                   (source, conversation_id, title, created_at, question, answer, answer_md5, answer_embedding)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s::vector)
                   RETURNING id""",
                (src, cid, title, created, q, a, md5, a_emb),
            )
            mem_id = cur.fetchone()["id"]
            cur.execute(
                """INSERT INTO chunks (parent_id, position, chunk_text, chunk_embedding)
                   VALUES (%s, 0, %s, %s::vector)""",
                (mem_id, a, emb(a)),
            )

    conn.commit()
    return True, "seeded example records across all user-data areas"


def main():
    ap = argparse.ArgumentParser(description="Seed fictional [Example] records into an empty Albert DB.")
    ap.add_argument("--no-embed", action="store_true", help="Skip MiniLM embedding computation")
    ap.add_argument("--dbname", default=os.environ.get("PGDATABASE") or os.environ.get("HIPPO_DB") or "albert")
    args = ap.parse_args()

    kw = {"dbname": args.dbname, "row_factory": dict_row}
    for env_key, pg_key in (("PGHOST", "host"), ("PGPORT", "port"), ("PGUSER", "user")):
        val = os.environ.get(env_key)
        if val:
            kw[pg_key] = val

    with psycopg.connect(**kw) as conn:
        did_seed, msg = seed(conn, no_embed=args.no_embed)
    print(f"seed_examples: {msg}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

