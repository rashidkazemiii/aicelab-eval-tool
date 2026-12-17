import logging
import math
import pandas as pd
import numpy as np

logger = logging.getLogger(__name__)

SRV_TIME_GAP_THRESHOLD = 1.0  # seconds; gap larger than this marks a new test step/pause
ZERO_CROSSING_TIME_GAP_THRESHOLD = 0.002  # seconds; samples farther apart than this aren't treated as a zero crossing
# Safety margin over a step's own expected half-stroke period (60 / Drehzahl / 2)
# before treating a gap between crossings as a pause, for a step slow enough that
# SRV_TIME_GAP_THRESHOLD alone would mistake every real stroke for one.
PAUSE_SAFETY_FACTOR = 1.5
# A gap between two crossings shorter than this fraction of the step's
# expected half-stroke time is noise (a fake extra crossing), not a real
# stroke - that cycle is skipped. Kept a bit below 1.0 because real strokes
# jitter by a few samples around the expected time.
SHORT_CYCLE_FACTOR = 0.8


def expected_half_stroke_time(drehzahl):
    """Time (s) between two zero crossings for a step running at `drehzahl`
    (U/min): one revolution is one full stroke, and there are two crossings
    per stroke, so (60 / Drehzahl) / 2. None if the speed is unknown."""
    if drehzahl is None:
        return None
    if np.isnan(drehzahl):
        return None
    if drehzahl <= 0:
        return None
    return 30.0 / drehzahl


def _vba_round(x):
    """Round half up, matching VBA's WorksheetFunction.Round (Python's round() is banker's rounding)."""
    return math.floor(x + 0.5)


def assign_step_speed(df, step_df):
    """Map each step's Drehzahl (rotational speed, U/min) onto the raw
    samples that fall inside that step's time window. Lets Find_minima/
    Evaluate look up the expected stroke period for whichever step a
    zero-crossing falls in, instead of assuming one speed for the whole
    file. `step_df` must have "Drehzahl" - the caller checks for that.
    """
    df = df.copy()
    df["Drehzahl"] = np.nan
    for _, row in step_df.iterrows():
        mask = (df["Zeit"] >= row["Startzeit [s]"]) & (df["Zeit"] <= row["Endzeit [s]"])
        df.loc[mask, "Drehzahl"] = row["Drehzahl"]
    return df


def offset(df):
    # df is already trimmed to [first step start, last step end] upstream when steps
    # exist, so a single global mean over the received range covers both cases.
    has_stroke = "stroke" in df.columns
    df["CoF"] = (df["CoF"] - df["CoF"].mean()).round(15)
    if has_stroke:
        df["stroke"] = (df["stroke"] - df["stroke"].mean()).round(15)
    return df


def filter_fast(series, n):
    """Centered rolling median over `n` samples (pandas C implementation).
    At the two ends of the series the window simply has fewer samples."""
    return series.rolling(window=n, center=True, min_periods=1).median()


def filter(df, window):
    # df is already trimmed to [first step start, last step end] upstream when steps
    # exist, so filtering the whole received range covers both cases.
    has_stroke = "stroke" in df.columns
    df["CoF"] = filter_fast(df["CoF"], window).round(15).values
    if has_stroke:
        df["stroke"] = filter_fast(df["stroke"], window).round(15).values
    return df


def trim(df, trim_start, trim_end):
    return df[(df["Zeit"] <= trim_end) & (df["Zeit"] >= trim_start)]


def Find_minima(df, column):
    """Find zero crossings of `column` over `df["Zeit"]`.

    Walks consecutive samples and records every sign change (negative-to-positive
    or positive-to-negative) that occurs within ZERO_CROSSING_TIME_GAP_THRESHOLD
    seconds of each other, then linearly interpolates the crossing time between
    each pair. Returns a DataFrame with the raw pre/post-crossing samples
    ("-Min"/"+Min" columns) and the interpolated crossing ("Min") columns.
    """
    negativeTime = []
    negativeArray = []
    positiveTime = []
    positiveArray = []

    # Vectorized over consecutive-sample pairs (was a df.iterrows() loop over
    # every single row - fine for a few thousand rows, but a real friction
    # trace can have hundreds of thousands, where the per-row Python overhead
    # of iterrows() made Evaluate take long enough to feel like the app had
    # frozen). Only the pairs that are actually a zero crossing still need a
    # plain Python loop below (there are far fewer of those than rows).
    values = df[column].to_numpy()
    times = df["Zeit"].to_numpy()
    if len(values) >= 2:
        prevValue = values[:-1]
        currentValue = values[1:]
        prevTime = times[:-1]
        currentTime = times[1:]
        within_gap = (currentTime - prevTime) < ZERO_CROSSING_TIME_GAP_THRESHOLD
        went_negative_to_positive = (prevValue < 0) & (currentValue >= 0)
        went_positive_to_negative = (prevValue >= 0) & (currentValue < 0)
        crossing_idx = np.nonzero(
            within_gap & (went_negative_to_positive | went_positive_to_negative)
        )[0]

        for idx in crossing_idx:
            pv, pt = prevValue[idx], prevTime[idx]
            cv, ct = currentValue[idx], currentTime[idx]
            if pv < 0:
                negativeArray.append(pv)
                negativeTime.append(pt)
            else:
                positiveArray.append(pv)
                positiveTime.append(pt)
            if cv < 0:
                negativeArray.append(cv)
                negativeTime.append(ct)
            else:
                positiveArray.append(cv)
                positiveTime.append(ct)
    if len(negativeTime) > len(positiveTime):
        negativeTime.pop()
        negativeArray.pop()
    elif len(negativeTime) < len(positiveTime):
        positiveTime.pop()
        positiveArray.pop()

    # j = crossing index: one per detected zero-crossing (0, 1, 2, ...).
    theoreticalTime = []
    for j in range(len(negativeTime)):
        theoreticalTime.append(
            (positiveTime[j] * negativeArray[j] - negativeTime[j] * positiveArray[j])
            / (negativeArray[j] - positiveArray[j])
        )

    # check if filtering is necessary

    # pauseTime = pauseTime

    # A gap shorter than the expected half-stroke time (from the step's
    # Drehzahl) means a fake crossing caused by noise. Evaluate skips those
    # cycles; here we only count them and warn once.
    timetocheck = negativeTime
    if len(timetocheck) < 2:
        logger.warning("No time spans found in zero-crossing detection — check data continuity")
    has_speed = "Drehzahl" in df.columns
    if has_speed:
        speed_by_time = dict(zip(times, df["Drehzahl"].to_numpy()))
    too_short_count = 0
    for j in range(len(timetocheck) - 1):
        timeSpan = timetocheck[j + 1] - timetocheck[j]
        if not has_speed:
            continue
        half_stroke = expected_half_stroke_time(speed_by_time.get(timetocheck[j]))
        if half_stroke is None:
            continue
        if timeSpan < SHORT_CYCLE_FACTOR * half_stroke:
            too_short_count = too_short_count + 1
    if too_short_count > 0:
        logger.warning(
            "Noisy data detected: %d crossing gap(s) shorter than the stroke time. "
            "These cycles are skipped; apply a filter to keep them.",
            too_short_count,
        )

    res = pd.DataFrame(
        {
            "-Min Zeit": negativeTime,
            "-Min " + column: negativeArray,
            "+Min Zeit": positiveTime,
            "+Min " + column: positiveArray,
            "Min Zeit": theoreticalTime,
            "Min " + column: [0] * len(positiveArray),
        }
    )
    return res


# --- first-peak static CoF (used by "Evaluate with pulse") -----------------
# Light smoothing used only to locate the peak (the value is read from raw).
# 3 samples: enough to ignore a single-sample spike, small enough not to
# flatten a real breakaway peak, which at high speed is only a few samples
# wide.
FIRST_PEAK_SMOOTH_SAMPLES = 3
# After locating the peak on the smoothed signal, the exact raw maximum is
# taken within this many samples of it.
FIRST_PEAK_REFINE_SAMPLES = 3
# The search starts this many samples before the crossing, as a safety margin.
FIRST_PEAK_START_MARGIN_SAMPLES = 2

# --- which peak is the static one ("peak_after_jump") ----------------------
# When the motion turns around, the CoF first stays near zero for a moment
# (the play of the machine) and then jumps up. Small bumps on that plateau
# are not the static friction; the first peak after the jump is. These
# numbers were set with about 70 tests reviewed by hand (December 2026):
# 99.4 % of their cycles get the same static CoF as chosen by hand.
#
# The number of this rule. It is saved with every evaluation, so
# evaluate_all_again.py knows which tests were evaluated with an older one.
# Add 1 when the rule is changed. (1 = each stroke on its own, 2 = all
# strokes of a step use the same peak, 3 = the first cycle of every step is
# left out.)
STATIC_PEAK_RULE = 3
# The first cycle of a step starts with the reversal where the speed
# changes: the machine is still on its way from the old speed to the new
# one. Its static peak is at an unusual place about 3 times as often as in
# the other cycles (16 % of the steps against 6 %, all saved tests,
# December 2026), so "peak_after_jump" leaves it out. False = keep it.
LEAVE_OUT_FIRST_CYCLE_OF_STEP = True
# A peak lower than this part of the cycle's dynamic CoF is on the plateau.
STATIC_PEAK_MIN_PART = 0.15
# So is a peak after which the CoF still jumps to more than this many times
# its height, within this part of the stroke. (The plateau is not always
# close to zero: the Offset can move it up or down.)
STATIC_PEAK_JUMP_FACTOR = 2.0
STATIC_PEAK_JUMP_PART = 0.05
# The search starts this part of the stroke before the pulse edge, for a
# stroke that jumps a little earlier than the others of its step.
STATIC_PEAK_EARLY_PART = 0.02
# All strokes of a step in the same direction look alike, so they should all
# get the same peak (see use_usual_peak). Two peaks count as the same one
# when they are this close together, counted from their pulse edges. (The
# CoF vibrates after the jump, with a peak about every 6 ms.)
SAME_PEAK_S = 0.0025
# With fewer strokes than this there is no "usual" peak.
USUAL_PEAK_MIN_STROKES = 4


def find_first_peak(Stroke, start_i, dyn_start_i, sign, end_i=None, dynamic_level=None):
    """Index of the FIRST peak of sign * Stroke after a zero crossing.

    All indices are 0-based positions in `Stroke`. `start_i` is the zero
    crossing that starts the cycle, `dyn_start_i` is where the dynamic
    plateau begins (the search stops there), and `sign` is +1 when this
    half-cycle is positive and -1 when it is negative.

    Walking forward on a lightly smoothed copy, the peak is simply the first
    positive sample after which the signal turns down (not lower than the
    sample before it, higher than the one after it). Nothing else - no
    minimum width or height - so it is the first breakaway bump, however
    small, and not a later, bigger one.

    With `end_i` (the end of the cycle) and `dynamic_level` (its dynamic
    CoF, without sign) the bumps on the plateau before the jump are passed
    over, so it is the first peak after the jump (see STATIC_PEAK_MIN_PART).

    Returns the raw index of the peak, or None when the signal never turns
    down before the dynamic plateau.
    """
    n = len(Stroke)
    skip_plateau = end_i is not None and dynamic_level is not None
    margin = FIRST_PEAK_START_MARGIN_SAMPLES
    look_ahead = 0
    if skip_plateau:
        stroke_samples = end_i - start_i
        margin = max(margin, int(round(STATIC_PEAK_EARLY_PART * stroke_samples)))
        look_ahead = max(3, int(round(STATIC_PEAK_JUMP_PART * stroke_samples)))
    lo = start_i - margin
    if lo < 0:
        lo = 0
    hi = dyn_start_i
    if hi > n:
        hi = n
    if hi - lo < FIRST_PEAK_SMOOTH_SAMPLES:
        return None

    region = np.asarray(Stroke[lo:hi], dtype=float) * sign
    # A little more than the region is smoothed (look_ahead), to see what
    # comes after a peak close to its end.
    smoothed = (
        pd.Series(np.asarray(Stroke[lo : hi + look_ahead], dtype=float) * sign)
        .rolling(window=FIRST_PEAK_SMOOTH_SAMPLES, center=True, min_periods=1)
        .median()
        .to_numpy()
    )

    # The median can give a peak a flat top of equal values; ">=" on the
    # left and ">" on the right lands on the last sample of such a top.
    candidate = -1
    for m in range(1, len(region) - 1):
        if smoothed[m] <= 0:
            continue
        if smoothed[m] >= smoothed[m - 1] and smoothed[m] > smoothed[m + 1]:
            if skip_plateau:
                if smoothed[m] < STATIC_PEAK_MIN_PART * dynamic_level:
                    continue
                highest_after = smoothed[m + 1 : m + 1 + look_ahead].max()
                if highest_after > STATIC_PEAK_JUMP_FACTOR * smoothed[m]:
                    continue
            candidate = m
            break

    if candidate < 0:
        return None

    # Read the exact peak from the raw values around the smoothed location.
    r_lo = candidate - FIRST_PEAK_REFINE_SAMPLES
    r_hi = candidate + FIRST_PEAK_REFINE_SAMPLES
    if r_lo < 0:
        r_lo = 0
    if r_hi > len(region) - 1:
        r_hi = len(region) - 1
    best_m = r_lo
    best_v = region[r_lo]
    for m in range(r_lo + 1, r_hi + 1):
        if region[m] > best_v:
            best_v = region[m]
            best_m = m
    return lo + best_m


def usual_peak_delays(delays):
    """How long after its pulse edge each stroke of a step should have its
    static peak, when all strokes use the peak most of them have. `delays`
    are the delays [s] of the peaks found so far, one per stroke, in order.
    None when there is no peak that at least half of the strokes have.

    The delay can become slowly longer or shorter along a step, because the
    real speed is not exactly the nominal one. So the usual delays are a
    straight line over the strokes: of all lines through two strokes, the
    one that fits the most strokes (and of equally good ones, the one with
    the earliest peaks)."""
    count = len(delays)
    if count < USUAL_PEAK_MIN_STROKES:
        return None
    numbers = np.arange(count)
    delays = np.asarray(delays, dtype=float)
    best_line = None
    best_fitting = 0
    for i in range(count):
        for j in range(i + 1, count):
            slope = (delays[j] - delays[i]) / (j - i)
            line = delays[i] + slope * (numbers - i)
            fitting = int((np.abs(delays - line) <= SAME_PEAK_S).sum())
            is_better = fitting > best_fitting
            if fitting == best_fitting and line.mean() < best_line.mean():
                is_better = True
            if is_better:
                best_line = line
                best_fitting = fitting
            if best_fitting == count:
                return best_line
    if best_fitting < count / 2:
        return None
    return best_line


def peak_near(Stroke, from_i, to_i, sign, wanted_i, max_distance):
    """Index of the peak of sign * Stroke closest to `wanted_i`, looked for
    between from_i and to_i and at most `max_distance` samples away. None
    when there is none."""
    if from_i < 0:
        from_i = 0
    region = np.asarray(Stroke[from_i:to_i], dtype=float) * sign
    if len(region) < FIRST_PEAK_SMOOTH_SAMPLES:
        return None
    smoothed = filter_fast(pd.Series(region), FIRST_PEAK_SMOOTH_SAMPLES).to_numpy()
    nearest = None
    for m in range(1, len(smoothed) - 1):
        if smoothed[m] <= 0:
            continue
        if smoothed[m] >= smoothed[m - 1] and smoothed[m] > smoothed[m + 1]:
            distance = abs(from_i + m - wanted_i)
            if distance > max_distance:
                continue
            if nearest is None or distance < abs(from_i + nearest - wanted_i):
                nearest = m
    if nearest is None:
        return None
    # The exact peak, from the raw values around it (as in find_first_peak).
    first = max(nearest - FIRST_PEAK_REFINE_SAMPLES, 0)
    last = min(nearest + FIRST_PEAK_REFINE_SAMPLES, len(region) - 1)
    return from_i + first + int(np.argmax(region[first : last + 1]))


def use_usual_peak(Time, Stroke, strokes):
    """Give all strokes of a step in the same direction the same static peak.

    Which peak find_first_peak takes can depend on very little: a first
    peak of 13 % of the dynamic CoF is passed over, one of 18 % is taken.
    So a stroke whose peak comes clearly earlier or later than in most other
    strokes of its step gets the peak at the usual place instead, if it has
    one there.

    `strokes` is a list of {"step": number of the step, "sign": +1 or -1,
    "edge_i", "end_i", "dyn_start_i", "peak_i": 0-based positions in Time
    and Stroke}, in order of time. "peak_i" is changed in place."""
    groups = {}
    for stroke in strokes:
        key = (stroke["step"], stroke["sign"])
        if key not in groups:
            groups[key] = []
        groups[key].append(stroke)

    for group in groups.values():
        delays = []
        for stroke in group:
            delays.append(Time[stroke["peak_i"]] - Time[stroke["edge_i"]])
        usual = usual_peak_delays(delays)
        if usual is None:
            continue
        for k in range(len(group)):
            stroke = group[k]
            if abs(delays[k] - usual[k]) <= SAME_PEAK_S:
                continue
            sample_time = Time[stroke["edge_i"] + 1] - Time[stroke["edge_i"]]
            wanted_i = stroke["edge_i"] + usual[k] / sample_time
            max_distance = SAME_PEAK_S / sample_time
            early_i = stroke["edge_i"] - int(round(
                STATIC_PEAK_EARLY_PART * (stroke["end_i"] - stroke["edge_i"])
            ))
            peak_i = peak_near(
                Stroke, early_i, stroke["dyn_start_i"], stroke["sign"], wanted_i, max_distance,
            )
            if peak_i is not None:
                stroke["peak_i"] = peak_i


def Evaluate(
    df, minima, column, static_cof_range, beginning_dynamic_range, ending_dynamic_range,
    static_mode="fixed_window",
):
    """Compute per-cycle static/dynamic CoF statistics between zero crossings.

    For each pair of consecutive negative-going zero crossings in `minima`
    (one full stroke cycle), finds the static CoF and the dynamic CoF (the
    mean of `column` over the [beginning_dynamic_range%,
    ending_dynamic_range%] window of the cycle).

    static_mode decides how the static CoF is found:
      "fixed_window" - the peak/trough of `column` within the first
                       `static_cof_range`% of the cycle (the original rule);
      "peak_after_jump" - the first peak after the CoF has jumped up,
                       searched up to the start of the dynamic window
                       (find_first_peak, which passes over the small bumps
                       before the jump); a cycle with no such peak gets the
                       biggest value before the dynamic window. Then all
                       strokes of a step in one direction get the same peak
                       (use_usual_peak). The first cycle of every step is
                       left out (LEAVE_OUT_FIRST_CYCLE_OF_STEP);
      "first_peak"   - the first peak after the zero crossing, however
                       small. Used until December 2026; only still needed
                       to find the pulse offsets of tests saved then
                       (pipeline.find_pulse_boxes). Cycles with no such
                       peak fall back to the fixed window.

    Cycles whose start index equals its rounded end index, or that fail for
    any other reason, are skipped (logged as a warning, not raised) — this
    mirrors the reference VBA tool's behavior of silently disregarding
    single-sample or otherwise degenerate cycles.
    """
    a = 0.01 * static_cof_range
    b = 0.01 * beginning_dynamic_range
    c = 0.01 * ending_dynamic_range

    Time = df["Zeit"].tolist()
    Stroke = df[column].tolist()
    Speed = df["Drehzahl"].tolist() if "Drehzahl" in df.columns else None
    negMinTime = minima["-Min Zeit"].tolist()
    # Optional: which way each crossing goes (+1 = the CoF goes positive after
    # it, -1 = negative). Present when the crossings are the speed pulse's
    # edges ("Evaluate with pulse"); then the peak is looked for on that
    # side, instead of reading the sign off the signal itself.
    if "direction" in minima.columns:
        crossingDirection = minima["direction"].tolist()
    else:
        crossingDirection = None

    def cycle_sign(crossing_j, endIndex):
        """+1 / -1 for the cycle that starts at crossing crossing_j: the
        crossing's own direction when known, else the sign of the raw CoF at
        the end of the static window. 0 when that value is exactly zero."""
        if crossingDirection is not None:
            if crossingDirection[crossing_j] >= 0:
                return 1
            return -1
        if Stroke[endIndex - 1] > 0:
            return 1
        if Stroke[endIndex - 1] < 0:
            return -1
        return 0

    startIndex = []
    maxStrokeIndex = []
    maxStroke = []
    maxStrokeTime = []
    startdynamicIndex = []
    enddynamicIndex = []
    startdynamicTime = []
    enddynamicTime = []
    startdynamicCoF = []
    enddynamicCoF = []

    dynamicCoFTime = []
    dynamicCoF = []
    dynamicCoFSD = []
    dynamicCoFn = []
    dynamicCoFsigma = []
    dynamicCoFvariance = []

    # j = crossing index: startIndex[j] is crossing j's row number in the raw table.
    for j in range(len(negMinTime)):
        startIndex.append(Time.index(negMinTime[j]) + 1)

    # "peak_after_jump" only: what use_usual_peak needs about each cycle, and
    # in "cycle" its position in maxStroke.
    strokes = []

    def replace_with_peak(prevIndex, nextIndex, sign):
        """In the two peak modes, swap the static value just appended (found
        with the fixed window) for the peak after the crossing, if there is
        one. prevIndex/nextIndex are 1-based rows like startIndex;
        find_first_peak wants 0-based ones, hence the -1s. `sign` is the
        cycle's +1 / -1 from cycle_sign()."""
        if static_mode != "first_peak" and static_mode != "peak_after_jump":
            return
        dynStart = prevIndex + _vba_round(b * (nextIndex - prevIndex))
        if static_mode == "first_peak":
            peak_i = find_first_peak(Stroke, prevIndex - 1, dynStart - 1, sign)
        else:
            dynEnd = prevIndex + _vba_round(c * (nextIndex - prevIndex))
            dynamic_level = abs(float(np.mean(Stroke[dynStart - 1 : dynEnd])))
            peak_i = find_first_peak(
                Stroke, prevIndex - 1, dynStart - 1, sign, nextIndex - 1, dynamic_level,
            )
            if peak_i is None and dynStart > prevIndex:
                before_dynamic = np.asarray(Stroke[prevIndex - 1 : dynStart - 1], dtype=float) * sign
                peak_i = prevIndex - 1 + int(np.argmax(before_dynamic))
            if peak_i is not None:
                strokes.append({
                    "cycle": len(maxStroke) - 1, "step": step_number, "sign": sign,
                    "edge_i": prevIndex - 1, "end_i": nextIndex - 1,
                    "dyn_start_i": dynStart - 1, "peak_i": peak_i,
                })
        if peak_i is not None:
            maxStroke[-1] = Stroke[peak_i]
            maxStrokeTime[-1] = Time[peak_i]

    # k = cycle index: cycle k is the stroke between crossing k-1 and crossing k -
    # it reuses j's own numbering rather than counting separately.
    # step_number counts the steps: it goes up when the speed changes.
    skipped_short_cycles = 0
    skipped_first_cycles = 0
    step_number = 0
    for k in range(1, len(negMinTime)):
        is_first_of_step = k == 1
        if Speed is not None and k > 1:
            if Speed[startIndex[k - 1] - 1] != Speed[startIndex[k - 2] - 1]:
                step_number = step_number + 1
                is_first_of_step = True
        if is_first_of_step and static_mode == "peak_after_jump" and LEAVE_OUT_FIRST_CYCLE_OF_STEP:
            # starts where the speed changes - disregard this cycle
            skipped_first_cycles = skipped_first_cycles + 1
            continue
        gap = negMinTime[k] - negMinTime[k - 1]
        gap_threshold = SRV_TIME_GAP_THRESHOLD
        half_period = None
        if Speed is not None:
            half_period = expected_half_stroke_time(Speed[startIndex[k - 1] - 1])
            if half_period is not None:
                gap_threshold = max(SRV_TIME_GAP_THRESHOLD, PAUSE_SAFETY_FACTOR * half_period)
        if gap > gap_threshold:
            # gap spans a pause between test steps — disregard this cycle
            continue
        if half_period is not None and gap < SHORT_CYCLE_FACTOR * half_period:
            # shorter than one stroke: a fake crossing from noise — disregard this cycle
            skipped_short_cycles = skipped_short_cycles + 1
            continue
        try:
            endIndex = startIndex[k - 1] + _vba_round(
                a * (startIndex[k] - startIndex[k - 1])
            )
            if startIndex[k - 1] == endIndex:
                raise Exception(
                    f"The starting and ending index are the same : {endIndex}. Check that {startIndex[k]} and {startIndex[k - 1]} are not too close. This happend for time = {Time[startIndex[k - 1]]}"
                )
            # Windows are shifted by -3/-2: the VBA macro builds these ranges via
            # Range("AD"&pos&":AD"&pos), i.e. it uses the array position as a literal
            # sheet row number. Since the sheet's data starts at row 3 (rows 1-2 are
            # headers), that address is 2 rows earlier than the position it's meant
            # to reference. Replicated here for parity with the VBA tool.
            movingTimeRange = Time[startIndex[k - 1] - 3 : endIndex - 2]
            movingRange = Stroke[startIndex[k - 1] - 3 : endIndex - 2]
            sign = cycle_sign(k - 1, endIndex)
            if sign > 0:
                maxStroke.append(max(movingRange))
                # Find the position of the biggest value in movingRange. If
                # more than one sample ties for biggest, keep the first one
                # (same rule Python's own max() uses).
                index = 0
                biggest_value = movingRange[0]
                for m in range(1, len(movingRange)):
                    if movingRange[m] > biggest_value:
                        biggest_value = movingRange[m]
                        index = m
            elif sign < 0:
                maxStroke.append(min(movingRange))
                # Same idea, but looking for the smallest value instead.
                index = 0
                smallest_value = movingRange[0]
                for m in range(1, len(movingRange)):
                    if movingRange[m] < smallest_value:
                        smallest_value = movingRange[m]
                        index = m
            else:
                continue
            maxStrokeTime.append(movingTimeRange[index])
            replace_with_peak(startIndex[k - 1], startIndex[k], sign)
            startdynamicIndex.append(
                startIndex[k - 1] + _vba_round(b * (startIndex[k] - startIndex[k - 1]))
            )
            enddynamicIndex.append(
                startIndex[k - 1] + _vba_round(c * (startIndex[k] - startIndex[k - 1]))
            )
            startdynamicTime.append(Time[startdynamicIndex[-1] - 1])
            enddynamicTime.append(Time[enddynamicIndex[-1] - 1])
            startdynamicCoF.append(Stroke[startdynamicIndex[-1] - 1])
            enddynamicCoF.append(Stroke[enddynamicIndex[-1] - 1])

            movingdynamicRange = Stroke[startdynamicIndex[-1] - 3 : enddynamicIndex[-1] - 2]
            dynamicCoFTime.append((startdynamicTime[-1] + enddynamicTime[-1]) / 2)
            dynamicCoF.append(sum(movingdynamicRange) / len(movingdynamicRange))
            dynamicCoFSD.append(np.std(movingdynamicRange, ddof=1))
            dynamicCoFn.append(len((movingdynamicRange)))
            dynamicCoFsigma.append(abs(dynamicCoF[-1]) * dynamicCoFn[-1])
            dynamicCoFvariance.append(
                dynamicCoFSD[-1] ** 2 * (dynamicCoFn[-1] - 1)
                + dynamicCoFsigma[-1] ** 2 / dynamicCoFn[-1]
            )
        except Exception as e:
            logger.warning("Skipping cycle %d: %s", k, e)
            continue

    if skipped_short_cycles > 0:
        logger.warning(
            "Skipped %d cycle(s) shorter than the stroke time (noise).",
            skipped_short_cycles,
        )
    if skipped_first_cycles > 0:
        logger.info("Left out the first cycle of %d step(s).", skipped_first_cycles)

    # The recording almost always stops mid-stroke, so the last detected
    # crossing has no following crossing to pair with - the loop above can
    # only evaluate a cycle once it has both endpoints, so that trailing
    # stroke (and whatever step it falls in, if it has no other complete
    # strokes) would otherwise be silently dropped. Close it against the
    # last recorded sample instead, using the same math as one loop
    # iteration above but with the end of the data standing in for the
    # missing closing crossing.
    if len(negMinTime) >= 1:
        try:
            prevIndex = startIndex[-1]
            nextIndex = len(Time)
            endIndex = prevIndex + _vba_round(a * (nextIndex - prevIndex))
            if prevIndex == endIndex:
                raise Exception(
                    f"The starting and ending index are the same : {endIndex}."
                )
            movingTimeRange = Time[prevIndex - 3 : endIndex - 2]
            movingRange = Stroke[prevIndex - 3 : endIndex - 2]
            sign = cycle_sign(len(negMinTime) - 1, endIndex)
            if sign > 0:
                maxStroke.append(max(movingRange))
                index = 0
                biggest_value = movingRange[0]
                for m in range(1, len(movingRange)):
                    if movingRange[m] > biggest_value:
                        biggest_value = movingRange[m]
                        index = m
            elif sign < 0:
                maxStroke.append(min(movingRange))
                index = 0
                smallest_value = movingRange[0]
                for m in range(1, len(movingRange)):
                    if movingRange[m] < smallest_value:
                        smallest_value = movingRange[m]
                        index = m
            else:
                raise Exception("Endpoint value is exactly zero.")
            maxStrokeTime.append(movingTimeRange[index])
            replace_with_peak(prevIndex, nextIndex, sign)
            startdynamicIndex.append(prevIndex + _vba_round(b * (nextIndex - prevIndex)))
            enddynamicIndex.append(prevIndex + _vba_round(c * (nextIndex - prevIndex)))
            startdynamicTime.append(Time[startdynamicIndex[-1] - 1])
            enddynamicTime.append(Time[enddynamicIndex[-1] - 1])
            startdynamicCoF.append(Stroke[startdynamicIndex[-1] - 1])
            enddynamicCoF.append(Stroke[enddynamicIndex[-1] - 1])

            movingdynamicRange = Stroke[startdynamicIndex[-1] - 3 : enddynamicIndex[-1] - 2]
            dynamicCoFTime.append((startdynamicTime[-1] + enddynamicTime[-1]) / 2)
            dynamicCoF.append(sum(movingdynamicRange) / len(movingdynamicRange))
            dynamicCoFSD.append(np.std(movingdynamicRange, ddof=1))
            dynamicCoFn.append(len((movingdynamicRange)))
            dynamicCoFsigma.append(abs(dynamicCoF[-1]) * dynamicCoFn[-1])
            dynamicCoFvariance.append(
                dynamicCoFSD[-1] ** 2 * (dynamicCoFn[-1] - 1)
                + dynamicCoFsigma[-1] ** 2 / dynamicCoFn[-1]
            )
        except Exception as e:
            logger.warning("Skipping trailing stroke: %s", e)

    if len(strokes) > 0:
        use_usual_peak(Time, Stroke, strokes)
        for stroke in strokes:
            maxStroke[stroke["cycle"]] = Stroke[stroke["peak_i"]]
            maxStrokeTime[stroke["cycle"]] = Time[stroke["peak_i"]]

    if column == "CoF":
        res_df = pd.DataFrame(
            data={
                "startdynamicTime": startdynamicTime,
                "startdynamicCoF": startdynamicCoF,
                "enddynamicTime": enddynamicTime,
                "enddynamicCoF": enddynamicCoF,
                "dynamicCoFTime": dynamicCoFTime,
                "dynamicCoF": dynamicCoF,
                "dynamicCoFSD": dynamicCoFSD,
                "dynamicCoFn": dynamicCoFn,
                "dynamicCoFsigma": dynamicCoFsigma,
                "dynamicCoFvariance": dynamicCoFvariance,
                "staticCoF": maxStroke,
                "staticCoFTime": maxStrokeTime,
            }
        )
    elif column == "stroke":
        res_df = pd.DataFrame(
            data={"maxstroke": maxStroke, "maxstrokeTime": maxStrokeTime}
        )
    else:
        raise Exception(column + " not implemented")

    return res_df

