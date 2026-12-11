"""Evaluate the saved tests again with the automatic pulse position and the
newest rule for the static peak (the first peak after the CoF jumps up, the
same one in all strokes of a step).

Start it in the Eval_Tool folder:

    python evaluate_all_again.py

It works on every test that nobody has answered "CoF reviewed" for and that
was evaluated with an older rule. Reviewed tests, and tests whose pulse was
moved by hand, stay exactly as they are. Only the results are replaced: the
signal, the information typed in and the test's number stay.

First a copy of the database is made in the backend folder. The app may stay
open. If the script is stopped, start it again: it goes on with the tests
that are left.

What changed is written to evaluate_all_again_result_rule_2.csv (the number
of the rule; opens in Excel).
"""

import csv
import datetime
import logging
import os
import shutil
import sqlite3
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed

PROJECT_FOLDER = os.path.dirname(os.path.abspath(__file__))
BACKEND_FOLDER = os.path.join(PROJECT_FOLDER, "backend")
sys.path.insert(0, BACKEND_FOLDER)

import batch
import database
from physics.utility_functions import STATIC_PEAK_RULE

RESULT_FILE = os.path.join(PROJECT_FOLDER, f"evaluate_all_again_result_rule_{STATIC_PEAK_RULE}.csv")
RESULT_COLUMNS = [
    "File", "Status", "Cycles before", "Cycles now",
    "Static CoF before", "Static CoF now", "Dynamic CoF before", "Dynamic CoF now",
    "Steps left out", "Pulse offsets [ms]", "Reversed steps",
]
# How many tests are calculated at the same time.
WORKERS = 4


def make_backup():
    """Copy the database next to itself, once per day. Safe while the app is
    running. Returns the name of the copy."""
    source = os.path.join(BACKEND_FOLDER, "tribology.db")
    today = datetime.date.today().isoformat()
    target = os.path.join(BACKEND_FOLDER, f"tribology_before_rule_{STATIC_PEAK_RULE}_{today}.db")
    if os.path.exists(target):
        return target
    free_bytes = shutil.disk_usage(BACKEND_FOLDER).free
    if free_bytes < 2 * os.path.getsize(source):
        raise Exception("Not enough free space on the disk for a copy of the database.")
    # Written under another name first, so a copy that was stopped halfway
    # is never taken for a complete one.
    unfinished = target + ".unfinished"
    if os.path.exists(unfinished):
        os.remove(unfinished)
    source_db = sqlite3.connect(source)
    target_db = sqlite3.connect(unfinished)
    source_db.backup(target_db)
    target_db.close()
    source_db.close()
    os.rename(unfinished, target)
    return target


def average_cof(cycles, name):
    """The average size (without plus/minus) of one column of the cycles."""
    if len(cycles) == 0:
        return None
    return round(float(cycles[name].abs().mean()), 5)


def evaluate_one(test_id):
    """Calculate one test again (in a process of its own, nothing is saved)."""
    logging.disable(logging.WARNING)
    return batch.evaluate_saved_test(test_id)


def result_row(test, status, old_cycles, result):
    """One line of the result file."""
    row = {"File": test["file_name"], "Status": status}
    if result is None:
        return row
    cof_eval = result["cof_eval"]
    new_cycles = cof_eval["cof_res"]
    row["Cycles before"] = len(old_cycles)
    row["Cycles now"] = len(new_cycles)
    row["Static CoF before"] = average_cof(old_cycles, "static_cof")
    row["Static CoF now"] = average_cof(new_cycles, "staticCoF")
    row["Dynamic CoF before"] = average_cof(old_cycles, "dynamic_cof")
    row["Dynamic CoF now"] = average_cof(new_cycles, "dynamicCoF")
    row["Steps left out"] = batch.skipped_step_names(result)
    # One number per step, in the order of the chart's boxes
    boxes = cof_eval["pulse_boxes"]
    offsets = []
    reversed_names = []
    for step_index in range(len(result["step_df"])):
        offsets.append(str(boxes["offsets_ms"].get(step_index, 0)))
        if step_index in boxes["reversed"]:
            reversed_names.append(str(step_index + 1))
    row["Pulse offsets [ms]"] = " / ".join(offsets)
    row["Reversed steps"] = ", ".join(reversed_names)
    return row


def read_old_cycles(test_id):
    """The static and dynamic CoF of the saved cycles, before replacing them."""
    import pandas as pd
    return pd.read_sql_query(
        "SELECT static_cof, dynamic_cof FROM per_cycle WHERE test_id = " + str(int(test_id)),
        database.engine,
    )


def main():
    database.create_tables()    # adds missing columns to an older database
    tests = database.tests_to_evaluate_again()
    print(f"{len(tests)} tests to evaluate again.")
    if len(tests) == 0:
        return
    print("Making a copy of the database ...")
    print("Copy:", make_backup())

    new_file = not os.path.exists(RESULT_FILE)
    changed = 0
    left_alone = 0
    errors = 0
    with open(RESULT_FILE, "a", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=RESULT_COLUMNS, delimiter=";")
        if new_file:
            writer.writeheader()
        with ProcessPoolExecutor(max_workers=WORKERS) as workers:
            jobs = {}
            for test in tests:
                jobs[workers.submit(evaluate_one, test["id"])] = test
            done = 0
            for job in as_completed(jobs):
                test = jobs.pop(job)
                done = done + 1
                try:
                    result = job.result()
                    old_cycles = read_old_cycles(test["id"])
                    saved = database.replace_evaluation(
                        test["id"], result["cof_eval"], result["stats_result"], result["plus_minus_result"],
                    )
                    if saved:
                        status = "Evaluated again"
                        changed = changed + 1
                    else:
                        status = "Left alone: reviewed, pulse moved by hand, or open right now"
                        left_alone = left_alone + 1
                        result = None
                    writer.writerow(result_row(test, status, old_cycles, result))
                except Exception as error:
                    errors = errors + 1
                    writer.writerow(result_row(test, f"Error: {error}", None, None))
                    print(f"  {test['file_name']}: error: {error}")
                file.flush()
                if done % 10 == 0 or done == len(tests):
                    print(f"{done} of {len(tests)} done", flush=True)
    print(f"Evaluated again: {changed}. Left alone: {left_alone}. Errors: {errors}.")
    print("What changed:", RESULT_FILE)


if __name__ == "__main__":
    main()
