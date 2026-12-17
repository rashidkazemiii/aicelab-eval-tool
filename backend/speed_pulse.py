"""A square wave ("speed pulse") built from each step's nominal speed, drawn
on the chart next to the zero crossings found in the CoF signal.

Every test step has a Drehzahl (rev/min). One revolution is one full stroke
(out and back), so the CoF should change sign every half revolution:

    half_period [s] = 60 / Drehzahl / 2 = 30 / Drehzahl

The pulse flips sign at exactly that spacing. Its phase is not in the step
table (the step clock does not start on a stroke reversal), so within each
step the pulse is anchored on the first zero crossing the evaluation found
there; from that edge on it runs at the nominal frequency, so where its
later edges land relative to the detected crossings shows how far the real
motion drifts from the nominal frequency along the step. Before any
crossings exist the pulse simply starts at the step's Startzeit.

From there it is moved to its best position (see pulse_position.py): how
far is in "best_boxes", and the chart's offset boxes start with these
numbers. They can be changed by hand - that is done in the browser, not
here.

The pulse edges are also the cycle boundaries for "Evaluate with pulse". A
step where no position fits, because the CoF does not go clearly up and
down there, is marked "noisy", and Evaluate with pulse leaves that whole
step out.
"""

import logging

import numpy as np
import pandas as pd

import pulse_position

logger = logging.getLogger(__name__)

# The pulse is drawn at this fraction of the biggest |CoF| on the chart.
PULSE_AMPLITUDE_FRACTION = 0.5
# A step whose pulse would need more edges than this is skipped: it can only
# happen with a mis-read speed or step length, and the points would make the
# chart too big for the page.
PULSE_MAX_EDGES_PER_STEP = 20000


def pulse_is_upside_down(times, values, step_start, step_end, anchor_time, half_period, level_after_anchor):
    """True when the pulse goes against the CoF in this step: mostly up where
    the CoF is low and down where it is high. The whole step is looked at,
    not only its first zero crossing. The crossings saved with a test can't
    tell the direction: they are the edges of the pulse it was evaluated
    with, and nothing in them says whether an edge was rising or falling.

    `times` and `values` are the Zeit and CoF columns as numpy arrays."""
    in_step = (times >= step_start) & (times <= step_end)
    step_values = values[in_step]
    known = np.isfinite(step_values)
    step_values = step_values[known]
    if len(step_values) == 0:
        return False
    step_times = times[in_step][known]
    # How many edges after the anchor each sample is (negative = before it).
    # After an even number the pulse has the anchor's level, after an odd
    # number the opposite one.
    edges_passed = np.floor((step_times - anchor_time) / half_period).astype(int)
    pulse_sign = np.where(edges_passed % 2 == 0, 1, -1)
    if level_after_anchor < 0:
        pulse_sign = -pulse_sign
    # Around the step's own average, so it also works with the Offset off
    centred_values = step_values - step_values.mean()
    return float((pulse_sign * centred_values).sum()) < 0


def middle_saved_edge(edge_times, step_start, step_end, half_period):
    """The time of one saved pulse edge of this step, or None when the step
    was left out of the evaluation. `edge_times` (sorted) are the edges a
    saved test was evaluated with.

    An edge in the middle of the step is taken, not the first one: when the
    step before was moved to the right, its last edge can lie a few ms
    inside this step, and it does not belong to this step's pulse."""
    in_step = edge_times[(edge_times >= step_start) & (edge_times <= step_end)]
    expected = (step_end - step_start) / half_period
    if len(in_step) == 0 or len(in_step) < expected / 2:
        return None
    return float(in_step[len(in_step) // 2])


def step_label(start, end):
    """How a step is named for people, e.g. "102-105 s" (used for the
    steps ignored by hand and the experimental-steps answer)."""
    return f"{round(float(start), 1):g}-{round(float(end), 1):g} s"


def build_speed_pulse(df_display, step_df, minima=None, saved_offsets_ms=None):
    """Build the pulse for every active step that has a speed.

    `df_display` gives the pulse height (scaled to the chart) and the
    direction: the pulse goes the same way as the CoF over the whole step
    (see pulse_is_upside_down).
    `minima` (Find_minima's result, the crossings saved with a test, or None
    before Find zeros) gives the anchor: each step's pulse is placed so one
    edge sits on the first zero crossing in that step. Without crossings the
    step's Startzeit is used.
    `saved_offsets_ms` is only given for a test loaded from the database:
    the pulse offsets it was evaluated with, {step index: ms}. `minima` are
    then the edges of its pulse, already moved by these offsets. The pulse
    is built without them, because the chart's offset boxes show the same
    numbers and move it there again.
    (Shifting the pulse by hand is done in the chart itself, in the browser,
    so it never re-runs anything here.)
    Returns None when there is nothing to build (no steps or no Drehzahl
    column). Otherwise a dict with:
      "x", "y"      - the pulse as a line (None entries break the line
                      between steps so pauses are not joined up),
      "point_step"  - for every x/y point, the 0-based step_df row it
                      belongs to (None on the gap entries) - lets the chart
                      shift one step's pulse without touching the others,
      "steps"       - list of {"index": 0-based step_df row, "speed": U/min,
                      "start": Startzeit [s], "end": Endzeit [s],
                      "noisy": True if the pulse fits nowhere,
                      "label": its name, see step_label} for every
                      step that got a pulse, in order,
      "best_boxes"  - how to move the pulse to its best position, in the
                      form the chart's boxes use: {"offsets_ms": {step
                      index: ms}, "reversed": [step index, ...]}. Empty
                      before Find zeros and for a saved test,
      "edges"       - DataFrame, one row per pulse edge: step (0-based row
                      in step_df), speed, time [s], the level after it, and
                      noisy (the step's flag, repeated on each of its edges).
    """
    if step_df is None:
        return None
    if "Drehzahl" not in step_df.columns:
        return None

    amplitude = float(df_display["CoF"].abs().max()) * PULSE_AMPLITUDE_FRACTION
    if amplitude <= 0:
        amplitude = 1.0

    sample_times = df_display["Zeit"].to_numpy(dtype=float)
    sample_values = df_display["CoF"].to_numpy(dtype=float)

    have_crossings = minima is not None and len(minima) > 0
    if have_crossings:
        crossing_times = np.asarray(minima["Min Zeit"], dtype=float)
        sorted_crossing_times = np.sort(crossing_times)

    pulse_x = []
    pulse_y = []
    point_step = []
    steps = []
    edge_step = []
    edge_speed = []
    edge_time = []
    edge_level = []
    edge_noisy = []
    best_boxes = {"offsets_ms": {}, "reversed": []}

    if have_crossings and saved_offsets_ms is None:
        smoothed_values = pulse_position.smooth_for_position(df_display)

    for step_index in range(len(step_df)):
        row = step_df.iloc[step_index]
        if bool(row["inactive"]):
            continue
        speed = row["Drehzahl"]
        if speed is None or not np.isfinite(speed) or speed <= 0:
            continue
        step_start = float(row["Startzeit [s]"])
        step_end = float(row["Endzeit [s]"])
        half_period = 30.0 / float(speed)

        is_saved_pulse = have_crossings and saved_offsets_ms is not None

        noisy = False
        best_position = None
        if have_crossings and not is_saved_pulse:
            best_position = pulse_position.find_position(
                sample_times, sample_values, smoothed_values, step_start, step_end, half_period,
            )
            noisy = best_position is None

        # Anchor: the first crossing inside this step, or Startzeit when
        # there are no crossings yet.
        anchor_time = step_start
        if is_saved_pulse:
            saved_edge = middle_saved_edge(sorted_crossing_times, step_start, step_end, half_period)
            if saved_edge is not None:
                anchor_time = saved_edge - saved_offsets_ms.get(step_index, 0) / 1000.0
        elif have_crossings:
            in_step = (crossing_times >= step_start) & (crossing_times <= step_end)
            in_step_positions = np.flatnonzero(in_step)
            if len(in_step_positions) > 0:
                anchor_time = crossing_times[in_step_positions[0]]
        # Going upward there, unless that puts the whole step upside down.
        level_after_anchor = amplitude
        if pulse_is_upside_down(sample_times, sample_values, step_start, step_end,
                                anchor_time, half_period, level_after_anchor):
            level_after_anchor = -amplitude

        if best_position is not None:
            offset_ms, turn_around = pulse_position.offset_to_position(
                best_position, anchor_time, level_after_anchor > 0, half_period,
            )
            if offset_ms != 0:
                best_boxes["offsets_ms"][step_index] = offset_ms
            if turn_around:
                best_boxes["reversed"].append(step_index)

        # Edges at anchor + k * half_period for every k that lands inside the
        # step, including k < 0 for the part of the step before the anchor.
        # (tolerance: an edge exactly on the step's start or end must not get
        # lost through rounding when a saved pulse is built again)
        tolerance = 0.0
        if is_saved_pulse:
            tolerance = 1e-6
        first_k = int(np.ceil((step_start - anchor_time) / half_period - tolerance))
        last_k = int(np.floor((step_end - anchor_time) / half_period + tolerance))
        if last_k - first_k + 1 > PULSE_MAX_EDGES_PER_STEP:
            logger.warning(
                "Speed pulse skipped for step %d: %d edges (Drehzahl %s over %.1f s)",
                step_index + 1, last_k - first_k + 1, speed, step_end - step_start,
            )
            continue

        def level_after_edge(k):
            # Even k has the anchor's level, odd k the opposite one.
            if k % 2 == 0:
                return level_after_anchor
            return -level_after_anchor

        # A noisy step's pulse is not drawn (its edges are still listed,
        # marked noisy, so Evaluate with pulse can name the skipped step).
        draw = not noisy

        # Level from Startzeit up to the first edge inside the step.
        current_level = level_after_edge(first_k - 1)
        if draw:
            if len(pulse_x) > 0:
                pulse_x.append(None)
                pulse_y.append(None)
                point_step.append(None)
            pulse_x.append(step_start)
            pulse_y.append(current_level)
            point_step.append(step_index)
        for k in range(first_k, last_k + 1):
            t = anchor_time + k * half_period
            new_level = level_after_edge(k)
            if draw:
                pulse_x.append(t)
                pulse_y.append(current_level)
                point_step.append(step_index)
                pulse_x.append(t)
                pulse_y.append(new_level)
                point_step.append(step_index)
            current_level = new_level
            edge_step.append(step_index)
            edge_speed.append(float(speed))
            edge_time.append(t)
            edge_level.append(new_level)
            edge_noisy.append(noisy)
        if draw:
            pulse_x.append(step_end)
            pulse_y.append(current_level)
            point_step.append(step_index)
        steps.append({
            "index": step_index, "speed": float(speed),
            "start": step_start, "end": step_end, "noisy": noisy,
            "label": step_label(step_start, step_end),
        })

    if len(edge_time) == 0:
        return None

    edges = pd.DataFrame({
        "step": edge_step,
        "speed": edge_speed,
        "time": edge_time,
        "level_after": edge_level,
        "noisy": edge_noisy,
    })
    return {
        "x": pulse_x, "y": pulse_y, "point_step": point_step, "steps": steps, "edges": edges,
        "best_boxes": best_boxes,
    }


def move_edges(edges, boxes):
    """The pulse's `edges` table, moved and turned around as `boxes` says
    ({"offsets_ms": {step index: ms}, "reversed": [step index, ...]}): the
    cycle boundaries for "Evaluate with pulse"."""
    offsets_s = {}
    for step_index in boxes["offsets_ms"]:
        offsets_s[step_index] = boxes["offsets_ms"][step_index] / 1000.0
    moved = shift_edges(edges, offsets_s)
    return reverse_edges(moved, boxes["reversed"])


def shift_edges(edges, offsets_s):
    """Copy of the pulse's `edges` table with every edge of step i moved by
    offsets_s[i] seconds (positive = later). Steps not in the dict are left
    where they are. This is what "Evaluate with pulse" uses, so the offsets
    typed in the chart are applied to the cycle boundaries too."""
    shifted = edges.copy()
    if offsets_s is None:
        return shifted
    times = shifted["time"].to_numpy().copy()
    steps = shifted["step"].to_numpy()
    for i in range(len(times)):
        step_index = int(steps[i])
        if step_index in offsets_s:
            times[i] = times[i] + float(offsets_s[step_index])
    shifted["time"] = times
    return shifted


def reverse_edges(edges, reversed_steps):
    """Copy of the pulse's `edges` table where every edge of the steps in
    `reversed_steps` (a list of 0-based step_df rows) goes the other way: a
    rising edge becomes a falling edge and the other way round. Used when
    the user clicks "Reverse" for a step whose pulse was drawn upside down
    (its first zero crossing was read in the wrong direction)."""
    reversed_edges = edges.copy()
    if reversed_steps is None or len(reversed_steps) == 0:
        return reversed_edges
    levels = reversed_edges["level_after"].to_numpy().copy()
    steps = reversed_edges["step"].to_numpy()
    for i in range(len(levels)):
        if int(steps[i]) in reversed_steps:
            levels[i] = -levels[i]
    reversed_edges["level_after"] = levels
    return reversed_edges
