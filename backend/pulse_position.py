"""Finds the best position of the speed pulse in a step, the way it was done
by hand during the review: each edge of the pulse sits just before the jump
of the CoF, where the motion has turned around and the sample breaks away.

The result is the number the chart's "Pulse offset" box shows, so it can be
checked, changed by hand, and is saved with the test.
"""

import numpy as np

from physics.utility_functions import filter_fast, find_first_peak

# The rough position is tried at this many places over one full stroke.
ROUGH_POSITIONS = 80
# Very high spikes are cut to this many times the usual height of the CoF
# while looking for the rough position, so they do not decide it alone.
SPIKE_CUT_FACTOR = 2.0
# How well the pulse has to fit the CoF (1 = they always have the same
# sign, 0 = they have nothing in common). Below this the step is left out:
# there is no clear back and forth to measure, only vibration.
MIN_FIT = 0.6
# The jump starts where the CoF passes this part of the static peak, and the
# edge is put this much before it.
JUMP_START_PART = 0.25
JUMP_MARGIN_S = 0.001
# The part of a stroke whose average is the dynamic CoF here, 0 = its start
# and 1 = its end (the usual Dyn min / Dyn max of 20 % and 80 %).
DYNAMIC_FROM = 0.2
DYNAMIC_TO = 0.8


def _rough_position(times, values, step_start, half_period):
    """The time of a rising pulse edge close to `step_start` for which the
    pulse fits the CoF best, and how well it fits there (see MIN_FIT)."""
    known = np.isfinite(values)
    times = times[known]
    values = values[known]
    if len(values) == 0:
        return step_start, 0.0
    centred = values - np.median(values)
    usual_height = np.median(np.abs(centred))
    limit = SPIKE_CUT_FACTOR * usual_height
    centred = np.clip(centred, -limit, limit)
    centred = centred - centred.mean()
    total = np.abs(centred).sum()
    if total == 0:
        return step_start, 0.0

    best_edge = step_start
    best_fit = -1.0
    for j in range(ROUGH_POSITIONS):
        edge = step_start + j * 2 * half_period / ROUGH_POSITIONS
        strokes_passed = np.floor((times - edge) / half_period).astype(int)
        pulse_sign = np.where(strokes_passed % 2 == 0, 1, -1)
        fit = float((pulse_sign * centred).sum() / total)
        if fit > best_fit:
            best_fit = fit
            best_edge = edge
    return best_edge, best_fit


def find_position(times, values, smoothed, step_start, step_end, half_period):
    """The best position of the pulse in one step: the time of one of its
    rising edges, or None when the CoF has no clear strokes there.

    `times` and `values` are the whole file's Zeit and CoF, `smoothed` the
    CoF with single spikes removed (smooth_for_position)."""
    first = int(np.searchsorted(times, step_start))
    last = int(np.searchsorted(times, step_end, side="right"))
    if last - first < 20:
        return None
    rough_edge, fit = _rough_position(times[first:last], smoothed[first:last], step_start, half_period)
    if fit < MIN_FIT:
        return None

    # In every stroke: when the CoF goes through zero, and when it jumps up
    # to the static peak, both compared with the rough edge of this stroke.
    zero_distances = []
    jump_distances = []
    first_k = int(np.ceil((step_start - rough_edge) / half_period))
    last_k = int(np.floor((step_end - rough_edge) / half_period)) - 1
    for k in range(first_k, last_k + 1):
        edge = rough_edge + k * half_period
        if k % 2 == 0:
            sign = 1
        else:
            sign = -1
        start_i = int(np.searchsorted(times, edge))
        end_i = int(np.searchsorted(times, edge + half_period))
        samples = end_i - start_i
        dyn_start_i = start_i + int(round(DYNAMIC_FROM * samples))
        dyn_end_i = start_i + int(round(DYNAMIC_TO * samples))
        if dyn_end_i <= dyn_start_i:
            continue
        dynamic_level = sign * float(np.mean(values[dyn_start_i:dyn_end_i]))
        if dynamic_level <= 0:
            continue

        # The CoF changes sides: below zero first, then above it.
        from_i = max(start_i - int(round(0.25 * samples)), 0)
        to_i = start_i + int(round(0.3 * samples))
        signal = sign * smoothed[from_i:to_i]
        below = np.flatnonzero(signal < 0)
        if len(below) == 0:
            continue
        above = np.flatnonzero(signal[below[0]:] > 0)
        if len(above) == 0:
            continue
        zero_i = from_i + int(below[0] + above[0])
        zero_distances.append(times[zero_i] - edge)

        peak_i = find_first_peak(
            values, zero_i, zero_i + int(round(DYNAMIC_FROM * samples)), sign,
            zero_i + samples, dynamic_level,
        )
        if peak_i is None:
            continue
        # From the peak back to where the jump starts.
        jump_level = JUMP_START_PART * sign * smoothed[peak_i]
        jump_i = peak_i
        while jump_i > 0 and sign * smoothed[jump_i] >= jump_level:
            jump_i = jump_i - 1
        jump_distances.append(times[jump_i] - edge)

    if len(zero_distances) < 2:
        return None
    # A soft step without clear jumps: the zero crossings are used instead.
    if len(jump_distances) >= len(zero_distances) / 2:
        distance = float(np.median(jump_distances))
    else:
        distance = float(np.median(zero_distances))
    return rough_edge + distance - JUMP_MARGIN_S


def smooth_for_position(df_display):
    """The CoF with single spikes removed (median of 3 samples)."""
    return filter_fast(df_display["CoF"], 3).to_numpy(dtype=float)


def offset_to_position(position, anchor_time, anchor_is_rising, half_period):
    """How far the pulse drawn at `anchor_time` has to be moved to get to
    `position` (a rising edge, from find_position): (whole ms, reversed).
    `reversed` is True when the pulse also has to be turned upside down."""
    distance = position - anchor_time
    strokes = round(distance / half_period)
    offset_ms = int(round((distance - strokes * half_period) * 1000))
    # After an odd number of strokes the rising edge is a falling one.
    position_is_rising = strokes % 2 == 0
    return offset_ms, position_is_rising != anchor_is_rising
