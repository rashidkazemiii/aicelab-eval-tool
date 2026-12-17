"""The Compare tab: does the friction change with a property of the sample
(Ra, Rz, ...)? Only tests whose CoF was reviewed with "yes" are used.

How it works:
1. Every test gets one static and one sliding friction: the mean of its
   steps at the chosen velocity and direction. Tests that don't have the
   same steps as most of the others are left out, because their mean would
   not be comparable.
2. Tests are only compared inside the same test series: the same surface
   treatment, the same set normal force and the same year. The same samples
   gave other friction values in another year, so one line through all the
   tests would mislead.
3. The trend is checked in every series and chamber condition on its own,
   with the rank correlation (Spearman) of the sample means: -1 = the
   friction always falls when the property rises, +1 = it always rises,
   0 = no connection.
"""

import pandas as pd

import prediction

# Fewer samples than this say nothing about a trend.
MIN_SAMPLES = 5

# The rank correlation that chance alone reaches in only 5 % of the cases,
# for each number of samples (table for Spearman's test, two-sided).
CLEAR_FROM = {5: 1.000, 6: 0.886, 7: 0.786, 8: 0.738, 9: 0.700, 10: 0.648}

# Repeats (same sample, series and chamber) that differ by more than this
# factor are listed, so the user can look at them.
REPEAT_FACTOR = 2.0

ALL_VELOCITIES = "all"
ALL_CHAMBERS = "all"
BOTH_DIRECTIONS = "both"
GOING_UP = "up"
COMING_DOWN = "down"


def load_reviewed_tests():
    """The tests with "CoF reviewed" = yes (see prediction.load_saved_tests)."""
    return prediction.load_saved_tests(only_reviewed=True)


def parameters_to_compare(tests):
    """The number properties of the samples and their materials that have at
    least 3 different values in `tests`: a list of {"key", "label",
    "n_tests"}."""
    found = []
    for key, name, unit, kind, stored_on, attribute in prediction.FACTORS:
        if kind != "number" or stored_on == "test":
            continue
        different = []
        n_tests = 0
        for test in tests:
            value = test["factors"][key]
            if value is None:
                continue
            n_tests = n_tests + 1
            if value not in different:
                different.append(value)
        if len(different) < 3:
            continue
        label = name
        if unit != "":
            label = f"{name} [{unit}]"
        found.append({"key": key, "label": label, "n_tests": n_tests})
    return found


def tests_with(tests, key):
    """The tests whose sample has the property `key` filled in."""
    found = []
    for test in tests:
        if test["factors"][key] is not None:
            found.append(test)
    return found


def seen_velocities(tests):
    """All velocities of the tests [m/s], sorted."""
    velocities = []
    for test in tests:
        for value in test["points"]["velocity"]:
            velocity = round(float(value), 4)
            if velocity not in velocities:
                velocities.append(velocity)
    velocities.sort()
    return velocities


def chamber_name(test):
    """The test's chamber condition as text."""
    if test["factors"]["chamber_state"] is None:
        return "not known"
    return str(test["factors"]["chamber_state"])


def seen_chambers(tests):
    """All chamber conditions of the tests, sorted."""
    chambers = []
    for test in tests:
        if chamber_name(test) not in chambers:
            chambers.append(chamber_name(test))
    chambers.sort()
    return chambers


def series_name(test):
    """The test series, e.g. "sandblasting, 60 N, 2018"."""
    treatment = test["factors"]["surface_treatment"]
    if treatment is None:
        treatment = "treatment not known"
    force = "force not known"
    if test["normal_force_set"] is not None:
        force = f"{test['normal_force_set']:g} N"
    year = "year not known"
    if test["test_date"]:
        year = str(test["test_date"])[:4]
    return f"{treatment}, {force}, {year}"


def series_to_draw(tests, parameters, most):
    """The names of the test series that have at least one of `parameters`
    filled in, sorted. The charts give each one its colour by this list, so
    it does not depend on what is chosen. At most `most` names: those with
    the most tests."""
    counts = {}
    for test in tests:
        has_one = False
        for parameter in parameters:
            if test["factors"][parameter["key"]] is not None:
                has_one = True
        if has_one:
            name = series_name(test)
            counts[name] = counts.get(name, 0) + 1
    names = sorted(counts)
    while len(names) > most:
        smallest = names[0]
        for name in names:
            if counts[name] < counts[smallest]:
                smallest = name
        names.remove(smallest)
    return names


def _chosen_points(test, velocity, direction):
    """The test's steps at the chosen velocity and direction."""
    points = test["points"]
    if velocity != ALL_VELOCITIES:
        points = points[(points["velocity"] - velocity).abs() < 0.00006]
    if direction == GOING_UP:
        points = points[points["down"] == False]  # noqa: E712 (a table column)
    elif direction == COMING_DOWN:
        points = points[points["down"] == True]  # noqa: E712
    return points


def _step_list(points):
    """Which steps these are, so two tests can be compared: ((velocity,
    down), ...), sorted."""
    steps = []
    for i in range(len(points)):
        steps.append((round(float(points["velocity"].iloc[i]), 4), bool(points["down"].iloc[i])))
    steps.sort()
    return tuple(steps)


def build_table(tests, key, velocity, direction, chamber):
    """One row per test: its property `key` and its friction at the chosen
    velocity, direction and chamber. Returns (table, names of the tests
    left out because they don't have the same steps as most others)."""
    counts = {}
    chosen = []
    for test in tests_with(tests, key):
        if chamber != ALL_CHAMBERS and chamber_name(test) != chamber:
            continue
        points = _chosen_points(test, velocity, direction)
        steps = _step_list(points)
        chosen.append((test, points, steps))
        if len(steps) > 0:
            counts[steps] = counts.get(steps, 0) + 1

    usual_steps = None
    for steps in counts:
        if usual_steps is None or counts[steps] > counts[usual_steps]:
            usual_steps = steps

    rows = []
    left_out = []
    for test, points, steps in chosen:
        if steps != usual_steps or len(steps) == 0:
            left_out.append(test["file_name"])
            continue
        rows.append({
            "file_name": test["file_name"],
            "sample": test["sample"],
            "series": series_name(test),
            "chamber": chamber_name(test),
            "temperature": test["factors"]["temperature"],
            "humidity": test["factors"]["humidity"],
            "x": float(test["factors"][key]),
            "static": float(points["static"].mean()),
            "dynamic": float(points["dynamic"].mean()),
        })
    table = pd.DataFrame(rows, columns=[
        "file_name", "sample", "series", "chamber", "temperature", "humidity",
        "x", "static", "dynamic",
    ])
    return table, left_out


def sample_means(table):
    """One row per series and sample, sorted by the property: the mean
    friction of its tests and how many there are."""
    rows = []
    for (series, sample), part in table.groupby(["series", "sample"]):
        rows.append({
            "series": series, "sample": sample, "x": float(part["x"].iloc[0]),
            "static": float(part["static"].mean()),
            "dynamic": float(part["dynamic"].mean()),
            "n_tests": len(part),
        })
    means = pd.DataFrame(rows, columns=["series", "sample", "x", "static", "dynamic", "n_tests"])
    return means.sort_values(["series", "x", "sample"]).reset_index(drop=True)


def _clear_from(n_samples):
    """The rank correlation from which a trend counts as clear."""
    if n_samples in CLEAR_FROM:
        return CLEAR_FROM[n_samples]
    return 1.96 / (n_samples - 1) ** 0.5


def trend(means, column):
    """The trend of `column` in a sample_means table: {"answer", "r"}. The
    answer is "falls", "rises", "unclear" or "too few samples"."""
    if means["x"].nunique() < MIN_SAMPLES:
        return {"answer": "too few samples", "r": None}
    r = float(means["x"].rank().corr(means[column].rank()))
    if r != r:    # every friction value is the same
        return {"answer": "unclear", "r": None}
    if abs(r) < _clear_from(len(means)) - 0.0005:
        answer = "unclear"
    elif r < 0:
        answer = "falls"
    else:
        answer = "rises"
    return {"answer": answer, "r": r}


def trends(table):
    """The trend in every series and chamber condition: a list of {"series",
    "chamber", "n_tests", "n_samples", "static", "dynamic"}; static and
    dynamic are from trend()."""
    found = []
    for (series, chamber), part in table.groupby(["series", "chamber"]):
        means = sample_means(part)
        found.append({
            "series": series, "chamber": chamber,
            "n_tests": len(part), "n_samples": len(means),
            "static": trend(means, "static"),
            "dynamic": trend(means, "dynamic"),
        })
    return found


def count_answers(found, column):
    """How often each answer was given, e.g. {"falls": 3, "unclear": 4}."""
    counts = {}
    for item in found:
        answer = item[column]["answer"]
        counts[answer] = counts.get(answer, 0) + 1
    return counts


def repeats_that_disagree(table):
    """Tests of the same sample, series and chamber whose friction differs
    by more than REPEAT_FACTOR, the biggest difference first: a list of
    {"series", "chamber", "sample", "column", "low", "low_file", "high",
    "high_file", "factor"}."""
    found = []
    for (series, chamber, sample), part in table.groupby(["series", "chamber", "sample"]):
        if len(part) < 2:
            continue
        for column in ["static", "dynamic"]:
            lowest = part.loc[part[column].idxmin()]
            highest = part.loc[part[column].idxmax()]
            if lowest[column] <= 0:
                continue
            factor = float(highest[column] / lowest[column])
            if factor <= REPEAT_FACTOR:
                continue
            found.append({
                "series": series, "chamber": chamber, "sample": sample, "column": column,
                "low": float(lowest[column]), "low_file": lowest["file_name"],
                "high": float(highest[column]), "high_file": highest["file_name"],
                "factor": factor,
            })
    found.sort(key=_factor_of, reverse=True)
    return found


def _factor_of(item):
    return item["factor"]
