"""Batch evaluation: run many uploaded .txt files through the same steps
a user would click through on the Analysis tab, and save each result.

For one file the steps are:
  read (Raw Data settings) -> CoF -> Offset ON -> Filter -> Find zeros
  -> speed pulse, moved to its best position -> Evaluate with pulse
  -> statistics -> Save.

The settings (Raw Data rows/columns, Filter pts, Static %, Dyn min/max %)
are taken once, when the batch is started, and used for every file.

The files are uploaded through the browser (not read from a folder on
disk), so this works the same when the app runs as a server and the files
are on the user's own computer.
"""

import contextlib
import io

import data_loader
import database
import pipeline
import speed_pulse


def make_plan(uploaded_files, raw_params, filter_params, eval_params):
    """Everything a batch run needs, captured at the moment Run is clicked:
    the uploaded .txt files (name -> file contents), which of them are
    already saved in the database (by file name), and the settings to use.

    `uploaded_files` is the upload widget's .value - a list of uploads,
    each with a .name and its .contents (bytes)."""
    contents = {}
    for upload in uploaded_files:
        if upload.name.lower().endswith(".txt"):
            contents[upload.name] = upload.contents
    files = sorted(contents.keys())
    existing = []
    for name in files:
        if database.find_existing_test(name) is not None:
            existing.append(name)
    return {
        "files": files,
        "contents": contents,
        "existing": existing,
        "raw_params": raw_params,
        "filter_params": filter_params,
        "eval_params": eval_params,
    }


def evaluate_file(raw_text, raw_params, filter_params, eval_params, ignored_steps=None,
                  uncertain_steps=None):
    """Run one file (its text) through the whole pipeline. Returns a dict
    with the pieces database.save_full_evaluation needs. Raises on any
    error. With raw_params["automatic"], the rows and columns are read from
    the file itself (data_loader.detect_raw_data_settings), so files with
    different layouts can be run together. The steps in `ignored_steps`
    (ignored by hand, names like "60-80 s") are left out of the results;
    the steps in `uncertain_steps` get the note "Experimentally uncertain"."""
    if raw_params.get("automatic"):
        detected, problems = data_loader.detect_raw_data_settings(raw_text)
        if len(problems) > 0:
            raise Exception("Automatic could not read this file: " + "; ".join(problems))
        detected["nlc"] = raw_params["nlc"]
        raw_params = detected

    # parse_main_and_step_data prints the step lines it reads - useful for
    # one file, just noise for a whole folder.
    with contextlib.redirect_stdout(io.StringIO()):
        df_raw, step_df = data_loader.parse_main_and_step_data(raw_text, raw_params)
    if step_df is None or "Drehzahl" not in step_df.columns:
        raise Exception("no step data with Drehzahl - Evaluate with pulse needs it")

    df_display = pipeline.compute_display_df(df_raw, step_df, raw_params, True)
    df_proc = pipeline.compute_filtered_df(df_display, filter_params)
    zero_crossings = pipeline.compute_zero_crossings(df_proc)

    pulse = speed_pulse.build_speed_pulse(df_display, step_df, zero_crossings)
    if pulse is None:
        raise Exception("could not build the speed pulse")

    cof_eval = evaluate_best_position(df_display, pulse, eval_params)
    stats_result = pipeline.compute_stats(cof_eval, df_display, step_df, ignored_steps, uncertain_steps)
    plus_minus_result = pipeline.compute_plus_minus_stats(
        cof_eval, df_display, step_df, stats_result, ignored_steps,
    )

    return {
        "df_display": df_display,
        "df_proc": df_proc,
        "filter_active": pipeline.is_filter_active(filter_params, df_proc),
        "cof_eval": cof_eval,
        "stats_result": stats_result,
        "plus_minus_result": plus_minus_result,
        "step_df": step_df,
        "stroke_mm": data_loader.read_stroke_mm(raw_text),
    }


def evaluate_best_position(df_display, pulse, eval_params):
    """Evaluate with pulse, with the pulse at the best position the app
    found for it. Raises when there are no cycles."""
    boxes = pulse["best_boxes"]
    edges = speed_pulse.move_edges(pulse["edges"], boxes)
    cof_eval = pipeline.compute_pulse_evaluation(df_display, edges, eval_params, boxes)
    if cof_eval is None:
        raise Exception("Evaluate with pulse found no cycles")
    return cof_eval


def evaluate_saved_test(test_id):
    """Evaluate a test from the database again, from its saved signal and
    with its own settings: the pulse at its best position and the static CoF
    as the first peak after the jump. Nothing is saved here. Returns
    {"cof_eval", "stats_result", "plus_minus_result", "step_df"}, what
    database.replace_evaluation needs. Raises on any error."""
    saved = database.load_test_for_analysis(test_id, with_pulse_boxes=False)
    df_display = saved["df_display"]
    step_df = saved["step_df"]
    pulse = speed_pulse.build_speed_pulse(
        df_display, step_df, pipeline.compute_zero_crossings(saved["df_proc"]),
    )
    if pulse is None:
        raise Exception("no steps with Drehzahl, so there is no speed pulse")
    cof_eval = evaluate_best_position(df_display, pulse, saved["eval_params"])
    # Steps ignored by hand stay ignored
    ignored_steps = saved["ignored_steps"]
    stats_result = pipeline.compute_stats(
        cof_eval, df_display, step_df, ignored_steps, saved["uncertain_steps"],
    )
    return {
        "cof_eval": cof_eval,
        "stats_result": stats_result,
        "plus_minus_result": pipeline.compute_plus_minus_stats(
            cof_eval, df_display, step_df, stats_result, ignored_steps,
        ),
        "step_df": step_df,
    }


def skipped_step_names(result):
    """'102-105 s, 105-108 s' for the steps Evaluate with pulse left out."""
    names = []
    step_df = result["step_df"]
    for step_index in result["cof_eval"]["skipped_steps"]:
        row = step_df.iloc[step_index]
        names.append(f"{round(row['Startzeit [s]'])}-{round(row['Endzeit [s]'])} s")
    return ", ".join(names)


def run_one(plan, name, overwrite):
    """Evaluate and save one file of the plan. Returns one row for the
    batch log: file, status, cycles, skipped steps, test id."""
    row = {"File": name, "Status": "", "Cycles": None, "Skipped steps": "", "Test id": None}

    existing = database.find_existing_test(name)
    if existing is not None and not overwrite:
        row["Status"] = "Skipped: already saved"
        return row

    try:
        raw_text = plan["contents"][name].decode("latin-1")
        # Every test has its own load correction. A test saved before keeps
        # the one it was saved with; a new file gets the Load correction box.
        raw_params = dict(plan["raw_params"])
        if existing is not None and existing.load_correction is not None:
            raw_params["nlc"] = database.load_correction_to_text(existing.load_correction)
        # So do the steps ignored by hand or marked uncertain.
        ignored_steps = []
        uncertain_steps = []
        if existing is not None:
            ignored_steps = database.get_ignored_steps(existing.id)
            uncertain_steps = database.get_uncertain_steps(existing.id)
        result = evaluate_file(
            raw_text,
            raw_params, plan["filter_params"], plan["eval_params"],
            ignored_steps, uncertain_steps,
        )
        # The information typed in for the old copy moves to the new one,
        # with its id and who reviewed it. save_full_evaluation replaces the
        # old copy in one go: if saving fails, the old test is still there.
        old_info = None
        old_id = None
        old_marks = {}
        if existing is not None:
            old_id = existing.id
            old_info = database.get_info_values(old_id)
            old_marks = database.get_review_marks(old_id)
        test_id = database.save_full_evaluation(
            name, plan["filter_params"], plan["eval_params"],
            result["df_display"], result["df_proc"], result["filter_active"],
            result["cof_eval"], result["stats_result"],
            step_df=result["step_df"],
            plus_minus_result=result["plus_minus_result"],
            test_id=old_id,
            load_correction=database.load_correction_from_text(raw_params.get("nlc")),
            ignored_steps=ignored_steps,
        )
        if old_info is not None:
            database.save_info_values(test_id, old_info)
            database.set_review_marks(test_id, old_marks)
        details = database.get_test_details(test_id)
        # The stroke comes from the file, so the file's value wins.
        if result["stroke_mm"] is not None:
            details["stroke_mm"] = result["stroke_mm"]
        database.save_test_details(test_id, details)
        if existing is not None:
            row["Status"] = "Overwritten"
        else:
            row["Status"] = "Saved"
        row["Cycles"] = len(result["cof_eval"]["cof_res"])
        row["Skipped steps"] = skipped_step_names(result)
        row["Test id"] = test_id
    except Exception as e:
        row["Status"] = f"Error: {e}"
    return row
