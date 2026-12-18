"""Builds the Plotly figures for the Analysis and Database tabs' charts.

Kept separate from app.py so the figure-building and the iframe/JS glue that
gives the CoF chart persistent x-zoom can be read and edited without wading
through marimo cell mechanics.
"""

import io
import json
import re

import numpy as np
import plotly.graph_objects as go

# Shared marker styling for the 5 evaluation-marker traces that both the
# Database tab chart and the CoF Analysis chart draw identically.
COF_MARKER_STYLES = {
    "zero_crossing": dict(symbol="line-ns", size=10, color="#888",
                           line=dict(color="#888", width=1.5)),
    "static":        dict(symbol="circle", size=7, color="#e74c3c",
                           line=dict(color="#c0392b", width=1)),
    "dynamic":       dict(symbol="diamond", size=7, color="#2ecc71",
                           line=dict(color="#27ae60", width=1)),
    "dynamic_start": dict(symbol="triangle-right", size=8, color="#9b59b6",
                           line=dict(color="#8e44ad", width=1)),
    "dynamic_end":   dict(symbol="triangle-left", size=8, color="#1abc9c",
                           line=dict(color="#16a085", width=1)),
}


def add_cof_marker_trace(fig, x, y, kind, name):
    # Scattergl (WebGL), not Scatter (SVG): with a long test file Evaluate
    # can find hundreds of cycles, meaning hundreds of marker points per
    # trace across 5 traces. SVG markers need every point's screen
    # position rewritten as real DOM attributes on each redraw; WebGL
    # markers are a GPU buffer update instead, which is what makes the
    # chart still feel responsive after zooming into a busy evaluation.
    fig.add_trace(go.Scattergl(
        x=x, y=y, mode="markers", name=name,
        marker=dict(COF_MARKER_STYLES[kind]),  # copy so Plotly never mutates the shared dict
    ))


def build_saved_test_figure(raw_df, eval_df):
    """Build the go.Figure for a saved test's Database-tab chart, or None if
    `raw_df` has no raw signal saved. `raw_df`/`eval_df` are the same two
    tables the Database tab's results tables show - kept
    separate for the same reason as the live CoF Analysis chart: raw_df has
    one row per raw sample, eval_df one row per cycle/step/zero-crossing.
    """
    if raw_df.empty or "Time [s]" not in raw_df.columns:
        return None

    fig = go.Figure()
    # Every measured sample is drawn (see signal_for_chart), so a saved test
    # can be checked stroke by stroke by zooming in.
    cof_x, cof_y = signal_for_chart(raw_df["Time [s]"], raw_df["CoF"])
    fig.add_trace(go.Scattergl(
        x=cof_x, y=cof_y,
        mode="lines", name="CoF",
        line=dict(color="#2980b9", width=2),
    ))
    if "Filtered CoF" in raw_df.columns:
        filtered_x, filtered_y = signal_for_chart(raw_df["Time [s]"], raw_df["Filtered CoF"])
        fig.add_trace(go.Scattergl(
            x=filtered_x, y=filtered_y,
            mode="lines", name="Filtered CoF",
            line=dict(color="#e67e22", width=1.5),
        ))
    # A y=0 reference line, so it is visible where the curve sits relative
    # to zero (with Offset on, the curve is centred on it).
    fig.add_hline(y=0, line=dict(color="#999", width=1))
    zc = eval_df["Min time [s]"].dropna()
    add_cof_marker_trace(fig, zc, [0] * len(zc), "zero_crossing", "Zero crossings")
    s = eval_df[["Static CoF time [s]", "Static CoF"]].dropna()
    add_cof_marker_trace(fig, s["Static CoF time [s]"], s["Static CoF"], "static", "Static CoF")
    d = eval_df[["Dynamic CoF time [s]", "Dynamic CoF"]].dropna()
    add_cof_marker_trace(fig, d["Dynamic CoF time [s]"], d["Dynamic CoF"], "dynamic", "Dynamic CoF")
    ds = eval_df[["Dynamic start time [s]", "Dynamic start CoF"]].dropna()
    add_cof_marker_trace(fig, ds["Dynamic start time [s]"], ds["Dynamic start CoF"], "dynamic_start", "Dynamic start")
    de = eval_df[["Dynamic end time [s]", "Dynamic end CoF"]].dropna()
    add_cof_marker_trace(fig, de["Dynamic end time [s]"], de["Dynamic end CoF"], "dynamic_end", "Dynamic end")
    fig.update_layout(
        height=420,
        xaxis_title="Time [s]", yaxis_title=COF_AXIS_TITLE,
        margin=dict(l=60, r=20, t=20, b=50),
        plot_bgcolor="#fff", paper_bgcolor="#fff",
        font=dict(color="#1f2a40", size=12),
        dragmode="pan",
        legend=dict(orientation="h", yanchor="bottom", y=1.01, xanchor="left", x=0),
        xaxis=dict(gridcolor="#efefef", linecolor="#ddd"),
        yaxis=dict(autorange=True, fixedrange=True, gridcolor="#efefef", linecolor="#ddd"),
    )
    return fig


# The y-axis title of the charts with the mean static and sliding friction.
COF_AXIS_TITLE = "Coefficient of friction"
# The colour of a step marked experimentally uncertain (as its button in
# the pulse strip).
UNCERTAIN_COLOR = "#e67e22"


def _nice_tick_step(largest):
    """A round tick spacing (0.05, 0.1, 0.2, 0.5, 1, 2, 5, ...) that gives
    about 2-5 ticks from 0 up to `largest`."""
    for step in [0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50, 100, 200, 500]:
        if largest / step <= 5:
            return step
    return 1000


def build_friction_velocity_figures(step_results, stroke_mm, title, all_steps=None):
    """The two per-step plots shown at the bottom of a saved test in
    the Database tab: static friction and sliding (dynamic) friction against the
    mean sliding velocity, one point per evaluated step, with +/- one
    standard deviation as error bars.

    Mean sliding velocity of the eccentric: one revolution moves the sample
    out and back, i.e. 2 x stroke, so
        v [m/s] = 2 * stroke [m] * Drehzahl [U/min] / 60.
    Without a stroke the x axis falls back to the speed in U/min.

    The x axis is "mirrored", like the lab's report charts: the steps up to
    the fastest one are drawn left to right at their velocity; the steps
    after it continue to the right, back down to 0. So the left half is the
    speed going up and the right half the speed coming back down.

    `step_results` is database.get_step_results(test_id). `all_steps` is the
    test's full step table (database.get_step_df), skipped steps included:
    it decides where the fastest step is, so the axis turns at the test's
    real top speed even when that step was skipped as noisy (it then just
    has no point). Without it, the fastest evaluated step is used.
    Steps marked experimentally uncertain (column "uncertain", if there is
    one) are drawn in orange.
    Returns (static figure, sliding figure), or None when no step has a
    speed.
    """
    rows = step_results[step_results["speed"].notna()].reset_index(drop=True)
    if len(rows) == 0:
        return None

    x_values = []
    for i in range(len(rows)):
        speed = float(rows.loc[i, "speed"])
        if stroke_mm is not None:
            x_values.append(2 * (stroke_mm / 1000.0) * speed / 60.0)
        else:
            x_values.append(speed)
    if stroke_mm is not None:
        x_title = "Mean velocity (m/s)"
    else:
        x_title = "Speed (U/min) - type in the stroke to get m/s"

    # The fastest step of the test, and when it starts.
    fastest_speed = None
    fastest_start = None
    if all_steps is not None and "Drehzahl" in all_steps.columns:
        for k in range(len(all_steps)):
            speed = all_steps["Drehzahl"].iloc[k]
            if speed is None or speed != speed:
                continue
            if fastest_speed is None or float(speed) > fastest_speed:
                fastest_speed = float(speed)
                fastest_start = float(all_steps["Startzeit [s]"].iloc[k])
    if fastest_speed is None:
        biggest = 0
        for i in range(len(rows)):
            if float(rows.loc[i, "speed"]) > float(rows.loc[biggest, "speed"]):
                biggest = i
        fastest_speed = float(rows.loc[biggest, "speed"])
        fastest_start = float(rows.loc[biggest, "start"])
    if stroke_mm is not None:
        fastest = 2 * (stroke_mm / 1000.0) * fastest_speed / 60.0
    else:
        fastest = fastest_speed

    # Steps starting up to the fastest one = going up; later steps =
    # coming down, drawn at (2 * fastest - value).
    positions = []
    for i in range(len(x_values)):
        if float(rows.loc[i, "start"]) <= fastest_start + 1e-6:
            positions.append(x_values[i])
        else:
            positions.append(2 * fastest - x_values[i])

    # Draw the points in position order, so the line goes left to right.
    order = sorted(range(len(positions)), key=positions.__getitem__)

    # Tick marks: 0, step, 2*step, ... up to the fastest velocity on the way
    # up, and the same values again on the way down.
    tick_step = _nice_tick_step(fastest)
    tick_positions = []
    tick_labels = []
    value = 0.0
    while value <= fastest + 1e-9:
        tick_positions.append(value)
        tick_labels.append(f"{value:g}")
        value = round(value + tick_step, 6)
    for k in range(len(tick_positions) - 1, -1, -1):
        mirrored = 2 * fastest - tick_positions[k]
        if mirrored > fastest + 1e-9:
            tick_positions.append(mirrored)
            tick_labels.append(tick_labels[k])

    figures = []
    for mean_column, sd_column, y_title, color in [
        ("static_mean", "static_sd", "Static friction", "#0b5d8c"),
        ("dynamic_mean", "dynamic_sd", "Sliding friction", "#c2185b"),
    ]:
        x = []
        y = []
        error = []
        for i in order:
            x.append(positions[i])
            y.append(float(rows.loc[i, mean_column]))
            sd = rows.loc[i, sd_column]
            if sd is None or sd != sd:
                error.append(0.0)
            else:
                error.append(float(sd))
        # No error bars at all when there is no spread (e.g. a prediction).
        has_spread = False
        for e in error:
            if e > 0:
                has_spread = True
        fig = go.Figure()
        fig.add_trace(go.Scatter(
            x=x, y=y, mode="lines+markers", name=y_title,
            line=dict(color=color, width=2),
            marker=dict(color=color, size=8),
            error_y=dict(type="data", array=error, visible=has_spread, thickness=1, width=4),
            hovertemplate="%{y:.4f} &plusmn; %{error_y.array:.4f}<extra></extra>",
        ))
        # The experimentally uncertain steps again on top, in orange.
        uncertain_x = []
        uncertain_y = []
        uncertain_error = []
        if "uncertain" in rows.columns:
            for k in range(len(order)):
                if bool(rows.loc[order[k], "uncertain"]):
                    uncertain_x.append(x[k])
                    uncertain_y.append(y[k])
                    uncertain_error.append(error[k])
        if len(uncertain_x) > 0:
            fig.add_trace(go.Scatter(
                x=uncertain_x, y=uncertain_y, mode="markers", name="Experimentally uncertain",
                marker=dict(color=UNCERTAIN_COLOR, size=11, symbol="diamond"),
                error_y=dict(type="data", array=uncertain_error, visible=has_spread,
                             thickness=1.5, width=4, color=UNCERTAIN_COLOR),
                hovertemplate="%{y:.4f} &plusmn; %{error_y.array:.4f} (experimentally uncertain)<extra></extra>",
            ))
            fig.add_annotation(
                text="\u25c6 experimentally uncertain", xref="paper", yref="paper", x=0.5, y=1.02,
                xanchor="center", yanchor="bottom", showarrow=False,
                font=dict(size=12, color=UNCERTAIN_COLOR),
            )
        # Same fixed 0 - 0.35 range as the report charts, so tests can be
        # compared by eye; taller only when a point needs it.
        top = 0.35
        for k in range(len(y)):
            if y[k] + error[k] > top:
                top = y[k] + error[k]
        fig.update_layout(
            height=340,
            margin=dict(l=60, r=20, t=40, b=50),
            title=dict(text=y_title, x=0, xref="paper", font=dict(size=14)),
            plot_bgcolor="#fff", paper_bgcolor="#fff",
            font=dict(color="#1f2a40", size=12),
            showlegend=False,
            xaxis=dict(
                title=x_title, tickmode="array",
                tickvals=tick_positions, ticktext=tick_labels,
                range=[0, 2 * fastest], gridcolor="#e3e6ea", linecolor="#999", zeroline=False,
            ),
            yaxis=dict(
                title=COF_AXIS_TITLE, range=[0, top * 1.05], tickformat=".2f",
                gridcolor="#e3e6ea", linecolor="#999", zeroline=False,
            ),
        )
        # The file name, top right
        if title:
            fig.add_annotation(
                text=title, xref="paper", yref="paper", x=1, y=1.02, xanchor="right",
                yanchor="bottom", showarrow=False, font=dict(size=13, color="#1f2a40"),
            )
        # A dotted line where the speed turns from going up to coming down.
        fig.add_vline(x=fastest, line=dict(color="#bbb", width=1, dash="dot"))
        figures.append(fig)
    return figures[0], figures[1]


def build_prediction_figures(curve, neighbours):
    """The AI tab's two charts: the predicted static and sliding friction
    against velocity, going up (solid) and coming down (dashed). The shaded
    band runs from the lowest to the highest value of the similar tests;
    their own measured curves are drawn thin and grey behind it.

    `curve` and `neighbours` come from prediction.predict."""
    figures = []
    for column, y_title, color, band_color in [
        ("static", "Static friction", "#0b5d8c", "rgba(11,93,140,0.15)"),
        ("dynamic", "Sliding friction", "#c2185b", "rgba(194,24,91,0.15)"),
    ]:
        fig = go.Figure()
        top = 0.35
        for neighbour in neighbours:
            points = neighbour["test"]["points"]
            for down in [False, True]:
                part = points[points["down"] == down].sort_values("velocity")
                fig.add_trace(go.Scatter(
                    x=list(part["velocity"]), y=list(part[column]), mode="lines",
                    line=dict(color="#c8ccd3", width=1), hoverinfo="skip", showlegend=False,
                ))
        for down, dash, name in [(False, "solid", "going up"), (True, "dash", "coming down")]:
            part = curve[(curve["down"] == down) & curve[column].notna()].sort_values("velocity")
            if len(part) == 0:
                continue
            x = list(part["velocity"])
            low = list(part[column + "_low"])
            high = list(part[column + "_high"])
            band_x = x + x[::-1]
            band_y = high + low[::-1]
            fig.add_trace(go.Scatter(
                x=band_x, y=band_y, mode="lines", fill="toself", fillcolor=band_color,
                line=dict(width=0), hoverinfo="skip", showlegend=False,
            ))
            fig.add_trace(go.Scatter(
                x=x, y=list(part[column]), mode="lines+markers", name=name,
                line=dict(color=color, width=2, dash=dash), marker=dict(color=color, size=7),
                hovertemplate="%{x:.3f} m/s: %{y:.4f}<extra>" + name + "</extra>",
            ))
            for value in high:
                if value > top:
                    top = value
        fig.update_layout(
            height=370,
            margin=dict(l=60, r=20, t=70, b=50),
            title=dict(text=y_title, x=0, xref="paper", y=0.97, font=dict(size=14)),
            plot_bgcolor="#fff", paper_bgcolor="#fff",
            font=dict(color="#1f2a40", size=12),
            legend=dict(orientation="h", yanchor="bottom", y=1.01, xanchor="left", x=0),
            xaxis=dict(title="Mean velocity (m/s)", rangemode="tozero",
                       gridcolor="#e3e6ea", linecolor="#999", zeroline=False),
            yaxis=dict(title=COF_AXIS_TITLE, range=[0, top * 1.05], tickformat=".2f",
                       gridcolor="#e3e6ea", linecolor="#999", zeroline=False),
        )
        figures.append(fig)
    return figures[0], figures[1]


# One colour and one marker shape per test series of the Compare tab, in
# this fixed order. The first three colours can also be told apart by
# colour-blind people; from the fourth on the shape has to help.
SERIES_COLORS = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
SERIES_SYMBOLS = ["circle", "square", "diamond", "triangle-up", "triangle-down", "pentagon", "star", "hexagon"]

# The x-axis is logarithmic when the largest value is at least this many
# times the smallest one; otherwise the small values would all sit at 0.
LOG_AXIS_FROM = 20


def _log_ticks(smallest, largest):
    """The round numbers (1, 2, 5, 10, 20...) between two values."""
    ticks = []
    for power in range(-6, 7):
        for first_digit in [1, 2, 5]:
            tick = round(first_digit * 10.0 ** power, 8)
            if smallest * 0.7 <= tick <= largest * 1.4:
                ticks.append(tick)
    return ticks


def build_comparison_figures(table, means, all_series, x_label):
    """The Compare tab's two charts: static and sliding friction against a
    property of the sample. Small pale markers are the single tests, large
    ones the mean of each sample, joined by one line per test series.

    `table` and `means` come from comparison.build_table and sample_means.
    `all_series` is the fixed list of series names the colours follow, so a
    series keeps its colour whatever is chosen."""
    smallest = float(table["x"].min())
    largest = float(table["x"].max())
    use_log = smallest > 0 and largest / smallest >= LOG_AXIS_FROM

    figures = []
    for column, y_title in [("static", "Static friction"), ("dynamic", "Sliding friction")]:
        fig = go.Figure()
        for number in range(len(all_series)):
            series = all_series[number]
            color = SERIES_COLORS[number]
            symbol = SERIES_SYMBOLS[number]
            tests = table[table["series"] == series]
            if len(tests) == 0:
                continue
            hover_texts = []
            for i in range(len(tests)):
                row = tests.iloc[i]
                text = f"{row['file_name']}<br>Sample {row['sample']}<br>Chamber: {row['chamber']}"
                if row["temperature"] is not None and row["temperature"] == row["temperature"]:
                    text = text + f"<br>{row['temperature']:g} \u00b0C"
                if row["humidity"] is not None and row["humidity"] == row["humidity"]:
                    text = text + f"<br>{row['humidity']:g} % humidity"
                hover_texts.append(text)
            fig.add_trace(go.Scatter(
                x=list(tests["x"]), y=list(tests[column]), mode="markers",
                legendgroup=series, showlegend=False, text=hover_texts,
                marker=dict(color=color, symbol=symbol, size=8, opacity=0.35),
                hovertemplate="%{text}<br>" + y_title + ": %{y:.4f}<extra></extra>",
            ))
        # The means come after all the single tests, so they lie on top
        for number in range(len(all_series)):
            series = all_series[number]
            part = means[means["series"] == series]
            if len(part) == 0:
                continue
            hover_texts = []
            for i in range(len(part)):
                hover_texts.append(
                    f"<b>Sample {part['sample'].iloc[i]}</b>, mean of {part['n_tests'].iloc[i]} test(s)"
                )
            fig.add_trace(go.Scatter(
                x=list(part["x"]), y=list(part[column]), mode="lines+markers", name=series,
                legendgroup=series, text=hover_texts,
                line=dict(color=SERIES_COLORS[number], width=2),
                marker=dict(color=SERIES_COLORS[number], symbol=SERIES_SYMBOLS[number], size=12,
                            line=dict(color="#fff", width=2)),
                hovertemplate="%{text}<br>" + x_label + ": %{x:g}<br>" + y_title
                              + ": %{y:.4f}<extra></extra>",
            ))
        x_axis = dict(title=x_label, gridcolor="#e3e6ea", linecolor="#999", zeroline=False)
        if use_log:
            ticks = _log_ticks(smallest, largest)
            tick_texts = []
            for tick in ticks:
                tick_texts.append(f"{tick:g}")
            x_axis["type"] = "log"
            x_axis["tickvals"] = ticks
            x_axis["ticktext"] = tick_texts
        fig.update_layout(
            height=420,
            margin=dict(l=60, r=20, t=90, b=50),
            title=dict(text=y_title, x=0, xref="paper", y=0.97, font=dict(size=14)),
            plot_bgcolor="#fff", paper_bgcolor="#fff",
            font=dict(color="#1f2a40", size=12),
            legend=dict(orientation="h", yanchor="bottom", y=1.01, xanchor="left", x=0),
            xaxis=x_axis,
            yaxis=dict(title=COF_AXIS_TITLE, range=[0, float(table[column].max()) * 1.08], tickformat=".2f",
                       gridcolor="#e3e6ea", linecolor="#999", zeroline=False),
        )
        figures.append(fig)
    return figures[0], figures[1]


# Placeholder text of the hidden marimo text field the chart's "Evaluate
# with pulse" button writes into (JSON: the per-step offsets in ms plus a
# click nonce). The iframe's JS finds the field by this placeholder, so
# app.py must create the field with exactly this text.
PULSE_EVAL_PLACEHOLDER = "__pulse_eval_request__"
# The same for the steps marked by hand in the pulse strip (JSON: {"key":
# ignore_key, "ignored": ["60-80 s", ...], "uncertain": [...]}).
STEP_MARKS_PLACEHOLDER = "__step_marks__"

def signal_for_chart(times, values):
    """One measured signal for a line trace of the chart: every sample, none
    left out, so the curve is exact at every zoom level.

    The numbers are given to Plotly as 4-byte numbers (float32), which it
    packs tightly into the page: a test with 93,000 samples takes about
    0.5 MB per column. That is exact to about 0.00001 s, far finer than the
    0.001 s between two samples. Display only - the evaluation never sees
    these numbers. A value that is not a number (e.g. after a division by
    zero) becomes a gap in the line."""
    x = np.array(times, dtype=float)
    y = np.array(values, dtype=float)
    y[~np.isfinite(y)] = np.nan
    return x.astype(np.float32), y.astype(np.float32)


def build_cof_figure(df_display, df_proc, cof_eval, step_df, filter_active, speed_pulse=None,
                     zero_crossings=None):
    """Build the go.Figure for the CoF Analysis tab's chart. `df_display`
    must not be None - the caller shows its own placeholder for that case.
    `speed_pulse` is speed_pulse.build_speed_pulse's result (or None): the
    nominal-speed square wave drawn on top of the CoF for comparison.
    `zero_crossings` is the "Find zeros" result (Find_minima's table) or
    None; drawn as the zero-crossing markers.
    """
    fig = go.Figure()

    if filter_active:
        cof_line_color = "rgba(41,128,185,0.35)"
    else:
        cof_line_color = "#2980b9"

    # hoverinfo="skip" on the line traces: with 50,000+ curve points the
    # curve would otherwise always be the closest thing to the mouse, and
    # the markers' hover boxes would hardly ever show. Only the marker
    # traces react to the mouse.
    cof_x, cof_y = signal_for_chart(df_display["Zeit"], df_display["CoF"])
    fig.add_trace(go.Scattergl(
        x=cof_x, y=cof_y,
        mode="lines", name="CoF",
        line=dict(color=cof_line_color, width=2),
        hoverinfo="skip",
    ))
    if filter_active:
        filtered_x, filtered_y = signal_for_chart(df_proc["Zeit"], df_proc["CoF"])
        fig.add_trace(go.Scattergl(
            x=filtered_x, y=filtered_y,
            mode="lines", name="Filtered CoF",
            line=dict(color="#e67e22", width=1.5),
            hoverinfo="skip",
        ))

    # Evaluation markers: one point per detected cycle.
    if zero_crossings is not None:
        zc = zero_crossings["Min Zeit"]
        add_cof_marker_trace(fig, zc, [0] * len(zc), "zero_crossing", "Zero crossings")
    if cof_eval is not None:
        cr = cof_eval["cof_res"]
        add_cof_marker_trace(fig, cr["staticCoFTime"], cr["staticCoF"], "static", "Static CoF")
        add_cof_marker_trace(fig, cr["dynamicCoFTime"], cr["dynamicCoF"], "dynamic", "Dynamic CoF")
        add_cof_marker_trace(fig, cr["startdynamicTime"], cr["startdynamicCoF"], "dynamic_start", "Dynamic start")
        add_cof_marker_trace(fig, cr["enddynamicTime"], cr["enddynamicCoF"], "dynamic_end", "Dynamic end")

    # Nominal-speed square wave: flips sign every 30/Drehzahl seconds, so
    # each vertical edge is where a zero crossing *should* be according to
    # the step table. Plain Scatter (SVG), not Scattergl: it has only a few
    # points per cycle, and the None gaps between steps need SVG's
    # connectgaps=False handling to render as breaks.
    # customdata / meta carry which step each point belongs to and the step
    # list, so the per-step offset boxes in the iframe can shift one step's
    # pulse on its own.
    if speed_pulse is not None:
        fig.add_trace(go.Scatter(
            x=speed_pulse["x"], y=speed_pulse["y"],
            customdata=speed_pulse["point_step"],
            meta=speed_pulse["steps"],
            mode="lines", name="Speed pulse",
            line=dict(color="#7f8c8d", width=1, dash="dot"),
            connectgaps=False,
            hoverinfo="skip",
        ))

    # A y=0 reference line, so it is visible where the curve sits relative
    # to zero (with Offset on, the curve is centred on it).
    fig.add_hline(y=0, line=dict(color="#999", width=1))

    # Step boundary vertical lines
    if step_df is not None:
        for _, r in step_df.iterrows():
            if not r["inactive"]:
                for t in [r["Startzeit [s]"], r["Endzeit [s]"]]:
                    fig.add_vline(x=t, line=dict(color="#ccc", dash="dot", width=1))

    fig.update_layout(
        height=420,
        xaxis_title="Time [s]", yaxis_title=COF_AXIS_TITLE,
        margin=dict(l=60, r=20, t=20, b=50),
        plot_bgcolor="#fff", paper_bgcolor="#fff",
        font=dict(color="#1f2a40", size=12),
        dragmode="pan",
        legend=dict(orientation="h", yanchor="bottom", y=1.01, xanchor="left", x=0),
        xaxis=dict(gridcolor="#efefef", linecolor="#ddd"),
        # autorange=True: always fits all data; fixedrange=True: user cannot zoom y-axis
        yaxis=dict(autorange=True, fixedrange=True, gridcolor="#efefef", linecolor="#ddd"),
    )
    return fig


def figure_to_zoom_iframe_html(fig, zoom_key="default", pulse_key=None, pulse_boxes=None,
                               ignore_key=None, ignored_steps=None, uncertain_steps=None):
    """Wrap `fig` in a self-contained <iframe> tag with persistent x-zoom.

    The Y-axis is fixedrange (locked against manual drag/scroll) but is NOT
    left on plain autorange, because autorange fits the whole file at once -
    zooming into a narrow time window then leaves the curve looking flat,
    squashed against a Y-scale sized for the entire dataset. The embedded
    fitYRange() JS recomputes a Y range from just the points inside the
    currently-visible X window (skipping inf/-inf/NaN, since a single
    divide-by-near-zero sample elsewhere in the file would otherwise blow out
    the scale) every time the X range changes, so the curve always fills the
    visible plot area.

    srcdoc iframe: scripts execute, same origin as parent so window.parent is
    accessible. window.parent.__cofXR stores each chart's x-axis zoom range
    across cell re-renders (marimo rebuilds this whole figure/iframe on every
    reactive update, so the zoom range has to live outside of it to survive),
    keyed by `zoom_key` since window.parent is shared by every iframe on the
    page - without a distinct key per chart, switching to a different test in
    the Database tab (or between it and the live Analysis chart) would apply
    whatever x-range was last zoomed to on an unrelated, differently-scaled
    dataset, leaving the new chart looking blank until Autoscale was clicked.
    Callers must pass a key that changes whenever the underlying dataset does
    (e.g. the test id), so a genuinely different chart starts back at
    autorange instead of inheriting a stale window.

    `pulse_boxes` is what the pulse boxes show at first: {"offsets_ms":
    {step index: ms}, "reversed": [step index, ...]}, the numbers saved with
    a loaded test, or the best position the app found (speed_pulse.py's
    "best_boxes"). None = all 0 and nothing reversed. From then on the
    browser keeps what is typed, under `pulse_key` (None = the same as
    zoom_key); a new key fills the boxes from `pulse_boxes` again.

    `ignore_key` (None = off): every step's box in the pulse strip gets an
    Ignore button (the step is left out of the results) and an Uncertain
    button (the step is marked experimentally uncertain); a second click
    undoes it. The browser keeps both lists under this key and sends them
    to the hidden field STEP_MARKS_PLACEHOLDER. `ignored_steps` and
    `uncertain_steps` are the lists it starts with (the ones saved with a
    loaded test), names like "60-80 s".
    """
    # CDN URL is pinned to the installed plotly version (avoids version mismatch).
    buf = io.StringIO()
    fig.write_html(buf, include_plotlyjs="cdn", full_html=False)
    m = re.search(r'src="(https://cdn\.plot\.ly/plotly[^"]+\.min\.js)"', buf.getvalue())
    if m:
        cdn = m.group(1)
    else:
        cdn = "https://cdn.plot.ly/plotly-latest.min.js"

    fig_dict = json.loads(fig.to_json())
    data_json = json.dumps(fig_dict["data"])
    layout_json = json.dumps(fig_dict["layout"])
    zoom_key_json = json.dumps(str(zoom_key))
    if pulse_key is None:
        pulse_key = zoom_key
    pulse_key_json = json.dumps(str(pulse_key))
    start_offsets = {}
    start_reversed = {}
    if pulse_boxes is not None:
        for step_index in pulse_boxes["offsets_ms"]:
            start_offsets[str(step_index)] = pulse_boxes["offsets_ms"][step_index]
        for step_index in pulse_boxes["reversed"]:
            start_reversed[str(step_index)] = True
    start_offsets_json = json.dumps(start_offsets)
    start_reversed_json = json.dumps(start_reversed)
    pulse_eval_placeholder_json = json.dumps(PULSE_EVAL_PLACEHOLDER)
    ignore_placeholder_json = json.dumps(STEP_MARKS_PLACEHOLDER)
    if ignore_key is None:
        ignore_key_json = "null"
    else:
        ignore_key_json = json.dumps(str(ignore_key))
    start_ignored = []
    if ignored_steps is not None:
        for name in ignored_steps:
            start_ignored.append(str(name))
    start_ignored_json = json.dumps(start_ignored)
    start_uncertain = []
    if uncertain_steps is not None:
        for name in uncertain_steps:
            start_uncertain.append(str(name))
    start_uncertain_json = json.dumps(start_uncertain)

    iframe_html = f"""<!DOCTYPE html>
<html><head>
<meta charset="utf-8">
<style>
body{{margin:0;overflow:hidden;font-family:system-ui,sans-serif;background:transparent}}
/* Two separate cards in the iframe - the pulse-offset strip and the plot -
   styled like the page's other cards, with a gap between them. They have
   to share one iframe (typing in a box restyles the plot directly), but
   they should not look like one thing. The pulse card is only shown when
   there is a pulse. Every step gets an identical pill: fixed-width label,
   fixed-width right-aligned number box, so the boxes line up in a row and
   wrap cleanly when there are many steps. */
.card{{background:#fff;border-radius:8px;box-shadow:0 1px 4px rgba(0,0,0,.08)}}
#pulse-card{{display:none;padding:10px 16px 12px 16px;margin-bottom:16px}}
#plot-card{{padding:8px 8px 4px 0}}
#pulse-title{{font-weight:700;font-size:10.5px;letter-spacing:.8px;
  text-transform:uppercase;color:#7a8390;white-space:nowrap;margin-bottom:6px}}
#pulse-row{{display:flex;align-items:center;flex-wrap:wrap;gap:6px 8px;font-size:11.5px;color:#555}}
#pulse-row label{{display:grid;grid-template-columns:132px 62px 26px auto auto;align-items:center;gap:6px;
  padding:2px 6px 2px 8px;background:#fff;border:1px solid #dfe3e8;border-radius:5px;white-space:nowrap}}
#pulse-row label span{{color:#444;overflow:hidden;text-overflow:ellipsis}}
#pulse-row label b{{font-weight:600;color:#1f2a40;margin-right:4px}}
#pulse-row input{{width:62px;box-sizing:border-box;font-size:11.5px;text-align:right;font-variant-numeric:tabular-nums;
  padding:2px 5px;border:1px solid #cfd5dc;border-radius:3px;color:#1f2a40;background:#fff}}
#pulse-row input:focus{{outline:none;border-color:#2980b9;box-shadow:0 0 0 2px rgba(41,128,185,.15)}}
#pulse-row button{{height:26px;padding:0 12px;font-size:11.5px;font-weight:600;color:#fff;background:#1f2a40;
  border:1px solid #1f2a40;border-radius:5px;cursor:pointer;white-space:nowrap}}
#pulse-row button:hover{{background:#16202f}}
/* The small "Reverse" button in each step's box: grey when off, blue when
   the step's pulse is reversed. */
#pulse-row button.rev{{width:26px;height:22px;padding:0;font-size:14px;font-weight:400;
  color:#7a8390;background:#fff;border:1px solid #cfd5dc;border-radius:3px}}
#pulse-row button.rev:hover{{background:#eef1f4}}
#pulse-row button.rev.on{{color:#fff;background:#2980b9;border-color:#2980b9}}
#pulse-row button.rev:disabled{{opacity:.4;cursor:default}}
/* "Ignore": leaves the step out of the results. Red when on. */
#pulse-row button.ign{{height:22px;padding:0 6px;font-size:11px;font-weight:600;
  color:#7a8390;background:#fff;border:1px solid #cfd5dc;border-radius:3px}}
#pulse-row button.ign:hover{{background:#eef1f4}}
#pulse-row button.ign.on{{color:#fff;background:#c0392b;border-color:#c0392b}}
#pulse-row label.ignored span{{text-decoration:line-through;color:#c0392b}}
/* "Uncertain": the step is marked experimentally uncertain. Orange when on. */
#pulse-row button.ign.unc.on{{background:#e67e22;border-color:#e67e22}}
#pulse-row label.uncertain{{background:#fdf2e6;border-color:#f0c08a}}
/* "Reverse all": the same look as the small buttons, with a text. */
#pulse-row button#pulse-reverse-all{{color:#1f2a40;background:#fff;border-color:#cfd5dc}}
#pulse-row button#pulse-reverse-all:hover{{background:#eef1f4}}
</style>
<script src="{cdn}"></script>
</head><body>
<div id="pulse-card" class="card">
  <div id="pulse-title">Pulse offset [ms]</div>
  <div id="pulse-row"></div>
</div>
<div id="plot-card" class="card">
  <div id="c" style="width:100%;height:420px"></div>
</div>
<script>
var d={data_json}, l={layout_json};

// Plotly.py packs large numeric arrays into a compact typed-array form -
// {{"dtype": "f8", "bdata": "<base64>"}} - instead of a plain JS array, to
// keep the page small. A plain array (small traces) is returned unchanged;
// a packed one is base64-decoded into the matching typed array so normal
// indexing (arr[i], arr.length) works either way.
function decodeTypedArray(spec) {{
  if (Array.isArray(spec)) return spec;
  if (!spec || typeof spec !== "object" || !spec.bdata) return [];
  var binaryString = atob(spec.bdata);
  var bytes = new Uint8Array(binaryString.length);
  for (var i = 0; i < binaryString.length; i++) {{
    bytes[i] = binaryString.charCodeAt(i);
  }}
  var arrayConstructors = {{
    i1: Int8Array, u1: Uint8Array, i2: Int16Array, u2: Uint16Array,
    i4: Int32Array, u4: Uint32Array, f4: Float32Array, f8: Float64Array,
  }};
  var ArrayConstructor = arrayConstructors[spec.dtype];
  if (!ArrayConstructor) return [];
  return new ArrayConstructor(bytes.buffer);
}}

// Decode every trace's x/y ONCE here, up front - not inside fitYRange. A real
// file can be 100,000+ samples, and re-running the base64 decode above on
// every single zoom/pan step (fitYRange used to do exactly that) is what
// caused the chart to lag once there was real data to scroll through.
// Decoding once at load means fitYRange only ever touches plain numbers.
d.forEach(function(trace) {{
  if (trace.x) trace.x = decodeTypedArray(trace.x);
  if (trace.y) trace.y = decodeTypedArray(trace.y);
}});

function fitYRange(xMin, xMax) {{
  var lo = Infinity, hi = -Infinity;
  d.forEach(function(trace) {{
    if (!trace.x || !trace.y) return;
    for (var i = 0; i < trace.y.length; i++) {{
      var x = trace.x[i], y = trace.y[i];
      if (!isFinite(y)) continue;
      if (xMin != null && x < xMin) continue;
      if (xMax != null && x > xMax) continue;
      if (y < lo) lo = y;
      if (y > hi) hi = y;
    }}
  }});
  if (!isFinite(lo) || !isFinite(hi)) return null;
  var pad = (hi - lo) * 0.05 || 0.01;
  return [lo - pad, hi + pad];
}}

// A zoom/pan drag fires many relayout events in a row as the mouse moves.
// Recomputing and re-rendering on every single one of those (the old
// behavior) doubles the redraw work throughout the whole gesture. Waiting
// for a short pause after the last event means the extra redraw happens
// once, right after the user settles on a range, instead of continuously.
var yRefitTimer = null;
var storeY = {{}};
var YKEY = null;
function scheduleYRefit(xMin, xMax) {{
  if (yRefitTimer) clearTimeout(yRefitTimer);
  yRefitTimer = setTimeout(function() {{
    var newYRange = fitYRange(xMin, xMax);
    if (newYRange) {{
      Plotly.relayout("c", {{"yaxis.range": newYRange}});
      try {{ storeY[YKEY] = newYRange; }} catch(ex) {{}}
    }}
  }}, 100);
}}

// The speed-pulse offsets are handled entirely here in the browser: one
// box per step, and typing in a box only restyles the "Speed pulse" trace's
// x values for that step's points (found through customdata), so nothing
// on the marimo page re-runs. The values are parked on window.parent (like
// the zoom range) so they survive the chart being rebuilt, e.g. after
// Evaluate.
function setupPulseOffset() {{
  var pulseIndex = -1;
  for (var i = 0; i < d.length; i++) {{
    if (d[i].name === "Speed pulse") {{ pulseIndex = i; }}
  }}
  var row = document.getElementById("pulse-row");
  var card = document.getElementById("pulse-card");
  if (pulseIndex < 0) {{ card.style.display = "none"; return; }}
  var trace = d[pulseIndex];
  var steps = trace.meta || [];
  var pointStep = decodeTypedArray(trace.customdata || []);
  if (steps.length === 0) {{ card.style.display = "none"; return; }}
  card.style.display = "block";

  var originalX = Array.prototype.slice.call(trace.x);
  var originalY = Array.prototype.slice.call(trace.y);
  // Kept per file (PULSE_KEY), so the offsets typed for one file are not
  // used for the next one (e.g. when reviewing test after test). They
  // start with START_OFFSETS: the best position the app found, or for a
  // test loaded from the database (a new key at every load) the numbers
  // saved with it.
  var offsets; try {{
    window.parent.__cofPulseOffsetsMs = window.parent.__cofPulseOffsetsMs || {{}};
    window.parent.__cofPulseOffsetsMs[PULSE_KEY] = window.parent.__cofPulseOffsetsMs[PULSE_KEY] || START_OFFSETS;
    offsets = window.parent.__cofPulseOffsetsMs[PULSE_KEY];
  }} catch(e) {{ offsets = START_OFFSETS; }}
  // The steps whose pulse is reversed (step index -> true), kept and
  // started the same way.
  var reversed; try {{
    window.parent.__cofPulseReversed = window.parent.__cofPulseReversed || {{}};
    window.parent.__cofPulseReversed[PULSE_KEY] = window.parent.__cofPulseReversed[PULSE_KEY] || START_REVERSED;
    reversed = window.parent.__cofPulseReversed[PULSE_KEY];
  }} catch(e) {{ reversed = START_REVERSED; }}

  function shownY() {{
    var out = new Array(originalY.length);
    for (var i = 0; i < originalY.length; i++) {{
      if (originalY[i] === null || originalY[i] === undefined) {{ out[i] = null; }}
      else if (reversed[pointStep[i]]) {{ out[i] = -originalY[i]; }}
      else {{ out[i] = originalY[i]; }}
    }}
    return out;
  }}
  function reversedList() {{
    var list = [];
    for (var key in reversed) {{
      if (reversed[key]) {{ list.push(Number(key)); }}
    }}
    return list;
  }}

  function offsetFor(stepIndex) {{
    var ms = Number(offsets[stepIndex]);
    if (!isFinite(ms)) return 0;
    return ms;
  }}
  function shiftedX() {{
    var out = new Array(originalX.length);
    for (var i = 0; i < originalX.length; i++) {{
      if (originalX[i] === null || originalX[i] === undefined) {{ out[i] = null; }}
      else {{ out[i] = originalX[i] + offsetFor(pointStep[i]) / 1000; }}
    }}
    return out;
  }}

  // Turns one step's pulse upside down, or back again. Only the button and
  // the saved state change here - the caller redraws the pulse.
  function toggleReversed(button) {{
    var stepIndex = button.dataset.stepIndex;
    if (reversed[stepIndex]) {{
      delete reversed[stepIndex];
      button.classList.remove("on");
    }} else {{
      reversed[stepIndex] = true;
      button.classList.add("on");
    }}
  }}
  function redrawPulse() {{
    Plotly.restyle("c", {{ y: [shownY()] }}, [pulseIndex]);
  }}
  // Every step's Reverse button, for "Reverse all"
  var revButtons = [];

  // The steps marked by hand (names like "60-80 s"): marks.ignored (left
  // out of the results) and marks.uncertain (experimentally uncertain).
  // Kept per test (IGNORE_KEY) like the offsets, started from the saved
  // lists. Sent to Python 1 s after the last click: the page (and this
  // chart) is drawn again when the results change, so quick clicks cause
  // that only once.
  var marks = null, marksTimer = null;
  if (IGNORE_KEY !== null) {{
    try {{
      window.parent.__cofStepMarks = window.parent.__cofStepMarks || {{}};
      if (!(IGNORE_KEY in window.parent.__cofStepMarks)) {{
        window.parent.__cofStepMarks[IGNORE_KEY] = {{
          ignored: START_IGNORED.slice(), uncertain: START_UNCERTAIN.slice()
        }};
      }}
      marks = window.parent.__cofStepMarks[IGNORE_KEY];
    }} catch(e) {{
      marks = {{ ignored: START_IGNORED.slice(), uncertain: START_UNCERTAIN.slice() }};
    }}
  }}
  // kind: "ignored" or "uncertain" - the list, and the class the step's
  // box gets while it is marked.
  function toggleMark(button, kind) {{
    var list = marks[kind];
    var name = button.dataset.stepName;
    var at = list.indexOf(name);
    if (at >= 0) {{
      list.splice(at, 1);
      button.classList.remove("on");
      button.parentNode.classList.remove(kind);
    }} else {{
      list.push(name);
      button.classList.add("on");
      button.parentNode.classList.add(kind);
    }}
    if (marksTimer !== null) clearTimeout(marksTimer);
    marksTimer = setTimeout(function() {{
      marksTimer = null;
      pushToMarimo(IGNORE_PLACEHOLDER, {{ key: IGNORE_KEY, ignored: marks.ignored, uncertain: marks.uncertain }});
    }}, 1000);
  }}
  function addMarkButton(label, kind, text, title, stepName) {{
    var button = document.createElement("button");
    button.type = "button";
    button.className = "ign";
    if (kind === "uncertain") {{ button.className = "ign unc"; }}
    button.textContent = text;
    button.title = title;
    button.dataset.stepName = stepName;
    if (marks[kind].indexOf(stepName) >= 0) {{
      button.classList.add("on");
      label.classList.add(kind);
    }}
    button.addEventListener("click", function(ev) {{
      ev.preventDefault();
      toggleMark(ev.currentTarget, kind);
    }});
    label.appendChild(button);
  }}

  for (var s = 0; s < steps.length; s++) {{
    var label = document.createElement("label");
    var text = document.createElement("span");
    // Label each box with the step's time range instead of its number
    // (plain hyphen: the page string has to stay Latin-1, see ANALYSIS_TAB
    // in app.py).
    var stepName = document.createElement("b");
    stepName.textContent = Math.round(steps[s].start) + "-" + Math.round(steps[s].end) + " s";
    text.appendChild(stepName);
    text.appendChild(document.createTextNode(steps[s].speed + " U/min"));
    var box = document.createElement("input");
    box.type = "number"; box.step = "1";
    box.value = offsetFor(steps[s].index);
    box.dataset.stepIndex = steps[s].index;
    box.addEventListener("input", function(ev) {{
      var ms = Number(ev.target.value);
      if (!isFinite(ms)) return;
      try {{ offsets[ev.target.dataset.stepIndex] = ms; }} catch(e) {{}}
      Plotly.restyle("c", {{ x: [shiftedX()] }}, [pulseIndex]);
    }});
    // "Reverse": turns this step's pulse upside down (rising edges become
    // falling edges), for when it was drawn the wrong way round.
    // \\u21c5 is the up-and-down arrow.
    var revButton = document.createElement("button");
    revButton.type = "button";
    revButton.className = "rev";
    revButton.textContent = "\\u21c5";
    revButton.title = "Reverse the pulse in this step (rising <-> falling edge)";
    revButton.dataset.stepIndex = steps[s].index;
    if (reversed[steps[s].index]) {{ revButton.classList.add("on"); }}
    revButton.addEventListener("click", function(ev) {{
      toggleReversed(ev.currentTarget);
      redrawPulse();
    }});
    revButtons.push(revButton);
    // A noisy step (the pulse fits nowhere) is crossed out:
    // its pulse is not drawn and Evaluate with pulse leaves it out.
    if (steps[s].noisy) {{
      text.style.textDecoration = "line-through";
      text.style.color = "#c0392b";
      box.disabled = true;
      revButton.disabled = true;
      label.title = "No clear up and down of the CoF in this step - left out by Evaluate with pulse";
    }}
    label.appendChild(text); label.appendChild(box); label.appendChild(revButton);
    // "Ignore": leaves this step out of the results (and the saved ones).
    // "Uncertain": keeps it, marked as experimentally uncertain.
    if (marks !== null && !steps[s].noisy) {{
      addMarkButton(label, "ignored", "Ignore",
        "Leave this step out of the results (click again to count it)", steps[s].label);
      addMarkButton(label, "uncertain", "Uncertain",
        "Mark this step experimentally uncertain: its data stay in the database and are counted, "
        + "but are marked (e.g. deformed ice, extra noise). Click again to unmark it.", steps[s].label);
    }}
    row.appendChild(label);
  }}
  // "Reverse all": one click on every step's Reverse button (not the
  // crossed-out steps, which have no pulse). A second click undoes it.
  var reverseAllButton = document.createElement("button");
  reverseAllButton.type = "button";
  reverseAllButton.id = "pulse-reverse-all";
  reverseAllButton.textContent = "\\u21c5 Reverse all";
  reverseAllButton.title = "Reverse the pulse in every step (click again to undo)";
  reverseAllButton.addEventListener("click", function() {{
    for (var b = 0; b < revButtons.length; b++) {{
      if (!revButtons[b].disabled) {{ toggleReversed(revButtons[b]); }}
    }}
    redrawPulse();
  }});
  row.appendChild(reverseAllButton);
  // "Evaluate with pulse": hands the current offsets to Python by writing
  // them into a hidden marimo text field, using marimo's own
  // "marimo-value-input" event (the same one its widgets use). Python
  // then evaluates with the pulse edges as the zero crossings. The nonce
  // makes every click a new value, so clicking twice with the same
  // offsets still re-evaluates.
  var pulseButton = document.createElement("button");
  pulseButton.type = "button";
  pulseButton.id = "pulse-eval";
  pulseButton.textContent = "Evaluate with pulse";
  pulseButton.addEventListener("click", function() {{
    pushToMarimo(PULSE_EVAL_PLACEHOLDER, {{
      offsets_ms: offsets, reversed: reversedList(), pulse_key: PULSE_KEY, nonce: Date.now()
    }});
  }});
  row.appendChild(pulseButton);
  // Apply the saved offsets and reversed steps to the initial data before
  // the first draw.
  trace.x = shiftedX();
  trace.y = shownY();
}}

var PULSE_EVAL_PLACEHOLDER = {pulse_eval_placeholder_json};
var IGNORE_PLACEHOLDER = {ignore_placeholder_json};
var IGNORE_KEY = {ignore_key_json};
var START_IGNORED = {start_ignored_json};
var START_UNCERTAIN = {start_uncertain_json};

var PULSE_KEY = {pulse_key_json};
var START_OFFSETS = {start_offsets_json};
var START_REVERSED = {start_reversed_json};

// Hands a JSON value to Python through a hidden marimo text field (found by
// its placeholder) using marimo's own "marimo-value-input" event - the same
// one its widgets use. Attribute values are JSON-encoded by marimo, so the
// placeholder is compared in JSON form; a plain loop avoids CSS-selector
// quoting. Only the cells that read that field re-run.
function pushToMarimo(placeholder, value) {{
  try {{
    var doc = window.parent.document;
    var wanted = JSON.stringify(placeholder);
    var field = null;
    var candidates = doc.querySelectorAll("marimo-text");
    for (var i = 0; i < candidates.length; i++) {{
      if (candidates[i].getAttribute("data-placeholder") === wanted) {{ field = candidates[i]; }}
    }}
    if (!field) return;
    var ev = new window.parent.CustomEvent("marimo-value-input", {{
      bubbles: true, composed: true,
      detail: {{ value: JSON.stringify(value), element: field }},
    }});
    doc.dispatchEvent(ev);
  }} catch(e) {{}}
}}

window.onload = function() {{
  var ZOOM_KEY = {zoom_key_json};
  var store; try {{ window.parent.__cofXR = window.parent.__cofXR || {{}}; store = window.parent.__cofXR; }} catch(e) {{ store = {{}}; }}
  // The y-range is remembered the same way (window.parent.__cofYR). On a
  // rebuild of the same chart it is reused instead of being fitted again,
  // so a change that moves the whole curve - the Offset toggle - is seen as
  // the curve moving, not as the axis numbers quietly changing under a
  // curve that stays put. Zooming/panning still refits y (and updates the
  // stored range); Autoscale refits to the whole file.
  try {{ window.parent.__cofYR = window.parent.__cofYR || {{}}; storeY = window.parent.__cofYR; }} catch(e) {{ storeY = {{}}; }}
  YKEY = ZOOM_KEY;
  setupPulseOffset();

  var xr = store[ZOOM_KEY];
  if (xr) {{ l.xaxis = l.xaxis || {{}}; l.xaxis.range = xr; l.xaxis.autorange = false; }}

  var initialXMin = xr ? xr[0] : null, initialXMax = xr ? xr[1] : null;
  var initialYRange = storeY[ZOOM_KEY];
  if (!initialYRange) {{
    initialYRange = fitYRange(initialXMin, initialXMax);
    try {{ storeY[ZOOM_KEY] = initialYRange; }} catch(e) {{}}
  }}
  if (initialYRange) {{ l.yaxis = l.yaxis || {{}}; l.yaxis.range = initialYRange; l.yaxis.autorange = false; }}

  // The strip's height depends on how many steps the file has, so the
  // iframe is sized from the inside once everything is laid out (same
  // origin, so window.frameElement is reachable).
  function fitIframeHeight() {{
    try {{
      var h = document.body.scrollHeight;
      if (window.frameElement && h > 0) {{ window.frameElement.style.height = (h + 4) + "px"; }}
    }} catch(e) {{}}
  }}
  fitIframeHeight();

  Plotly.react("c", d, l, {{ scrollZoom: true, displayModeBar: true, responsive: true }})
    .then(function() {{
      fitIframeHeight();
      document.getElementById("c").on("plotly_relayout", function(e) {{
        var newXMin = null, newXMax = null;
        if ("xaxis.range[0]" in e) {{
          newXMin = e["xaxis.range[0]"]; newXMax = e["xaxis.range[1]"];
          try {{ store[ZOOM_KEY] = [newXMin, newXMax]; }} catch(ex) {{}}
        }} else if (e["xaxis.autorange"]) {{
          try {{ store[ZOOM_KEY] = null; }} catch(ex) {{}}
        }} else {{
          return;  // relayout event unrelated to the x-axis range (e.g. legend click)
        }}
        scheduleYRefit(newXMin, newXMax);
      }});
    }});
}};
</script>
</body></html>"""

    srcdoc = iframe_html.replace("&", "&amp;").replace("<", "&lt;").replace("'", "&#39;")
    # The height is a starting value only; the iframe resizes itself to its
    # content once loaded (fitIframeHeight above).
    return f"<iframe srcdoc='{srcdoc}' style='width:100%;height:440px;border:none;display:block'></iframe>"
