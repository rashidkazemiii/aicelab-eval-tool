"""
Persistent storage for evaluated friction tests.

One SQLite file (tribology.db, next to this module) holds:

  tests        — one row per saved test (identity + the params it was evaluated with)
  results      — one row per row of CoF_Stat's output (one step, or one synthetic
                 whole-file "step" when the test has no real step data)
  plus_minus_results — the same per-step statistics split into CoF+ / CoF-
                 (positive / negative strokes), plus CoF AVG (the two added
                 back together)
  per_cycle    — one row per friction cycle (for future ML / AI training)
  minima       — one row per detected zero-crossing pair
  raw_samples  — one row per raw data sample (the full-resolution signal)
  info_columns — the information columns shown on the Database tab: the
                 built-in ones (stored on tests) and the ones added by hand
  info_values  — one row per filled-in value of an added column
  materials    — one row per material (Materials tab): its name and properties
  samples      — one row per sample (Samples tab): its material, surface
                 treatment and roughness
"""

from __future__ import annotations

import json
import math
import os
from datetime import datetime
from typing import Optional

import pandas as pd
from sqlalchemy import (
    Column, DateTime, Float, ForeignKey, Integer, String, Text,
    create_engine, func, inspect, text,
)
from sqlalchemy.orm import DeclarativeBase, relationship, sessionmaker

from physics.utility_functions import STATIC_PEAK_RULE
from speed_pulse import step_label as pulse_step_label
from pipeline import NOTE_UNCERTAIN

_DB_PATH = os.path.join(os.path.dirname(__file__), "tribology.db")
DATABASE_URL = f"sqlite:///{_DB_PATH}"

# timeout: when somebody else is writing at the same moment (several people
# reviewing), wait up to 60 s for them instead of failing after SQLite's
# usual 5 s with "database is locked". Saving a test can take longer than 5 s.
engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False, "timeout": 60})
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


class Base(DeclarativeBase):
    pass


class Test(Base):
    """One row per saved test."""
    __tablename__ = "tests"

    id            = Column(Integer, primary_key=True, index=True)
    file_name     = Column(Text,    nullable=False)
    data_type     = Column(String,  nullable=False)          # OFT / SRV / SRV_FSA
    uploaded_at   = Column(DateTime, default=datetime.utcnow)

    filter_window = Column(Integer)
    static_range  = Column(Float)
    dynamic_min   = Column(Float)
    dynamic_max   = Column(Float)
    # How the static CoF was found: "fixed_window" (Evaluate - biggest value
    # in the first static_range % of the cycle) or "pulse" (Evaluate with
    # pulse - first peak after the CoF jumps up). NULL on tests saved
    # before this column existed = fixed_window.
    static_method = Column(String)
    # What the chart's pulse boxes showed when the test was evaluated, as
    # JSON: {"offsets_ms": {"0": 7.0}, "reversed": [3]} (step numbers count
    # from 0). The app fills the boxes with the best position it finds; they
    # can be changed by hand. "peak_rule" in it is the number of the rule the
    # static peak was found with (utility_functions.STATIC_PEAK_RULE).
    # NULL on tests saved before this column existed; their numbers
    # are calculated back when they are loaded (pipeline.find_pulse_boxes).
    pulse_boxes   = Column(Text)

    # Test conditions, typed in by hand on the Database tab. Kept with
    # the test so a model can later learn how they affect the CoF.
    # NULL = not filled in yet.
    temperature   = Column(Float)    # [deg C], of the air in the cooling chamber
    humidity      = Column(Float)    # [%]
    # Copied from the test's sample, so a test can be read on its own. Kept
    # right by _set_test_sample, update_sample and update_material.
    material      = Column(String)
    sample        = Column(String)   # a Sample's name
    normal_force  = Column(Float)    # [N]
    ice_state     = Column(String)   # see COLUMN_CHOICES
    chamber_state = Column(String)   # see COLUMN_CHOICES
    cooling_place = Column(String)   # see COLUMN_CHOICES
    cooling_wait  = Column(Float)    # [min] between cooling the sample and the test
    ice_order     = Column(String)   # number of the test on this ice: 1A, 1B, 2A...
    ice_surface_temp = Column(Float) # [deg C]
    ice_bulk_temp    = Column(Float) # [deg C]
    ice_unevenness   = Column(Float) # [um]
    note          = Column(Text)
    # Whether someone has checked this test by hand: "yes" or "no"
    # (NULL = not answered yet). cof_reviewed: the CoF chart and evaluation
    # (pulse direction, offsets, cycles). params_reviewed: the test's
    # information (sample, force, temperatures, ...).
    cof_reviewed    = Column(String)
    params_reviewed = Column(String)
    # Answered in the CoF review: "all correct", or "uncertain: " and the
    # steps that went wrong in the experiment (see experimental_steps_text).
    experimental_steps = Column(String)
    # The steps left out of the results by hand (the Ignore button in the
    # chart's pulse strip): JSON list of step names, e.g. ["60-80 s"]. Their
    # cycles stay saved, they are only not counted.
    ignored_steps = Column(Text)
    # From the lab's test matrix (Versuchsmatrix), see BUILTIN_INFO_COLUMNS.
    test_date        = Column(String)  # "YYYY-MM-DD"
    operator         = Column(String)
    counter_body     = Column(String)  # see COLUMN_CHOICES: what the sample slid on
    programme        = Column(String)  # the test programme (velocity steps, running-in, ...)
    normal_force_set = Column(Float)   # [N] set on the tribometer; normal_force is the real one
    water            = Column(String)  # the water the ice was made of
    water_volume     = Column(Float)   # [ml]
    running_in       = Column(String)  # running-in phase before the test, as written in the matrix
    ambient_temperature = Column(Float)  # [deg C] of the room
    ambient_humidity    = Column(Float)  # [%] of the room
    air_pressure     = Column(Float)   # [bar] of the cooled airflow
    matrix_evaluation = Column(String) # "Data evaluated (YES/NO)" + comment from the matrix
    # [N] The load correction the CoF was calculated with:
    # CoF = friction / (Belastung - load_correction). 0 = no correction.
    # Set when the evaluation is saved; it is an evaluation setting like
    # filter_window, so it has no box in the forms.
    load_correction  = Column(Float)
    # Who answered it and when (text "YYYY-MM-DD HH:MM:SS"), set by the
    # Review tab.
    cof_reviewed_by    = Column(String)
    cof_reviewed_at    = Column(String)
    params_reviewed_by = Column(String)
    params_reviewed_at = Column(String)
    # Who is reviewing it right now and since when, so two people reviewing
    # at the same time never get the same test (see claim_next_for_review).
    cof_claim_by    = Column(String)
    cof_claim_at    = Column(String)
    params_claim_by = Column(String)
    params_claim_at = Column(String)
    # When it was last skipped on the Review tab (text "YYYY-MM-DD
    # HH:MM:SS"). Skipped tests wait at the end of the review queue, for
    # everyone, so they come only after all the others.
    cof_skipped_at    = Column(String)
    params_skipped_at = Column(String)
    # Stroke of the eccentric ("Hub Exzenter" in the file header), read from
    # the file when the test is saved; can also be typed in on the Database tab. Needed
    # to turn a step's speed (U/min) into a sliding velocity (m/s).
    stroke_mm     = Column(Float)

    results     = relationship("Result",     back_populates="test",
                                cascade="all, delete-orphan")
    per_cycle   = relationship("PerCycle",   back_populates="test",
                                cascade="all, delete-orphan")
    raw_samples = relationship("RawSample",  back_populates="test",
                                cascade="all, delete-orphan")
    minima      = relationship("Minima",     back_populates="test",
                                cascade="all, delete-orphan")
    steps       = relationship("Step",       back_populates="test",
                                cascade="all, delete-orphan")
    plus_minus_results = relationship("PlusMinusResult", back_populates="test",
                                      cascade="all, delete-orphan")
    info_values = relationship("InfoValue", back_populates="test",
                               cascade="all, delete-orphan")


class Result(Base):
    """One row per row of CoF_Stat's output (one per active step)."""
    __tablename__ = "results"

    id               = Column(Integer, primary_key=True)
    test_id          = Column(Integer, ForeignKey("tests.id"), nullable=False)
    time_range       = Column(String)
    static_mean_cof  = Column(Float)
    static_sd        = Column(Float)
    static_n         = Column(Integer)
    static_sum       = Column(Float)
    static_variance  = Column(Float)
    dynamic_mean_cof = Column(Float)
    dynamic_sd       = Column(Float)
    dynamic_n        = Column(Integer)
    dynamic_sum      = Column(Float)
    dynamic_variance = Column(Float)
    # Why a step has no numbers (e.g. skipped as too noisy); empty when it
    # was evaluated normally.
    note             = Column(String)

    test = relationship("Test", back_populates="results")


class PlusMinusResult(Base):
    """One row per step and group of pipeline.compute_plus_minus_stats:
    group "CoF+" (positive strokes only), "CoF-" (negative strokes only,
    stored as positive numbers) or "CoF AVG" (the two added back together).
    Same columns as Result. Tests saved before this table existed have no
    rows here; get_plus_minus_df calculates them from the saved cycles."""
    __tablename__ = "plus_minus_results"

    id               = Column(Integer, primary_key=True)
    test_id          = Column(Integer, ForeignKey("tests.id"), nullable=False, index=True)
    row_index        = Column(Integer)
    group_name       = Column(String)
    time_range       = Column(String)
    static_mean_cof  = Column(Float)
    static_sd        = Column(Float)
    static_n         = Column(Integer)
    static_sum       = Column(Float)
    static_variance  = Column(Float)
    dynamic_mean_cof = Column(Float)
    dynamic_sd       = Column(Float)
    dynamic_n        = Column(Integer)
    dynamic_sum      = Column(Float)
    dynamic_variance = Column(Float)

    test = relationship("Test", back_populates="plus_minus_results")


class PerCycle(Base):
    """One row per friction cycle. Training data for future ML / AI models."""
    __tablename__ = "per_cycle"

    id               = Column(Integer, primary_key=True)
    test_id          = Column(Integer, ForeignKey("tests.id"), nullable=False)
    cycle_index      = Column(Integer)
    static_cof_time  = Column(Float)
    static_cof       = Column(Float)
    dynamic_cof_time = Column(Float)
    dynamic_cof      = Column(Float)
    dynamic_sd       = Column(Float)
    dynamic_n        = Column(Integer)
    dynamic_sigma    = Column(Float)
    dynamic_variance = Column(Float)
    start_dynamic_time = Column(Float)
    start_dynamic_cof  = Column(Float)
    end_dynamic_time   = Column(Float)
    end_dynamic_cof    = Column(Float)

    test = relationship("Test", back_populates="per_cycle")


class Step(Base):
    """One row per test step (the file's step table: time window and speed).
    Needed to bring a saved test back into the Analysis tab - the speed
    pulse and the per-step statistics both need the step windows, and the
    pulse needs the speed. Tests saved before this table existed have no
    rows here; get_step_df falls back to the Result rows' time ranges."""
    __tablename__ = "steps"

    id          = Column(Integer, primary_key=True)
    test_id     = Column(Integer, ForeignKey("tests.id"), nullable=False, index=True)
    step_index  = Column(Integer)
    start_time  = Column(Float)
    end_time    = Column(Float)
    speed       = Column(Float)      # Drehzahl [U/min], NULL if the file had none
    inactive    = Column(Integer)    # 0 / 1

    test = relationship("Test", back_populates="steps")


class Minima(Base):
    """One row per detected zero-crossing pair (cof_eval['minima'] in app.py)."""
    __tablename__ = "minima"

    id              = Column(Integer, primary_key=True)
    test_id         = Column(Integer, ForeignKey("tests.id"), nullable=False, index=True)
    crossing_index  = Column(Integer)
    minus_min_time  = Column(Float)
    minus_min_cof   = Column(Float)
    plus_min_time   = Column(Float)
    plus_min_cof    = Column(Float)
    min_time        = Column(Float)
    min_cof         = Column(Float)

    test = relationship("Test", back_populates="minima")


class InfoColumn(Base):
    """One column of information about a test (Database tab, save form).

    A built-in column keeps its values on the tests table: `field` names
    the Test attribute. A column added by hand has field = NULL and keeps
    its values in info_values. Deleting a built-in column clears its values
    and sets `deleted`, because the Test attribute itself must stay: Export
    summary reads it. A deleted one can be added again.

    The unit is kept apart from the name, so a form can show it next to the
    box. unit = NULL means the row was saved before this field existed;
    create_tables moves such a row's "[unit]" out of its name once."""
    __tablename__ = "info_columns"

    id        = Column(Integer, primary_key=True)
    name      = Column(String, nullable=False)
    unit      = Column(String)                   # "" = no unit
    kind      = Column(String, nullable=False)   # "number" or "text"
    field     = Column(String)
    protected = Column(Integer, default=0)       # 1 = can't be deleted
    deleted   = Column(Integer, default=0)


class InfoValue(Base):
    """One filled-in value of a column added by hand, stored as text."""
    __tablename__ = "info_values"

    id        = Column(Integer, primary_key=True)
    test_id   = Column(Integer, ForeignKey("tests.id"), nullable=False, index=True)
    column_id = Column(Integer, ForeignKey("info_columns.id"), nullable=False, index=True)
    value     = Column(Text)

    test = relationship("Test", back_populates="info_values")


class Material(Base):
    """One material and its own properties (Materials tab). Samples and
    tests keep the material's name, so changing the name here also changes
    it there (see update_material). Temperature and humidity are not here:
    they belong to the test's environment. Roughness is not here either: it
    differs per sample of the same material."""
    __tablename__ = "materials"

    id                   = Column(Integer, primary_key=True)
    name                 = Column(String, nullable=False)
    density              = Column(Float)
    hardness             = Column(Float)
    hardness_scale       = Column(String)
    elastic_modulus      = Column(Float)
    poisson_ratio        = Column(Float)
    thermal_conductivity = Column(Float)
    specific_heat        = Column(Float)
    contact_angle        = Column(Float)
    note                 = Column(Text)


class Sample(Base):
    """One sample (Samples tab): a piece of a material with its own surface.
    A test chooses a sample, and gets its material from it. Tests keep the
    sample's name, so changing the name here also changes it there (see
    update_sample)."""
    __tablename__ = "samples"

    id                = Column(Integer, primary_key=True)
    name              = Column(String, nullable=False)
    material          = Column(String)   # a Material's name
    surface_treatment = Column(String)
    chamfer           = Column(String)   # see SAMPLE_CHOICES
    ra                = Column(Float)    # [um]
    rz                = Column(Float)    # [um]
    rq                = Column(Float)    # [um]
    rsk               = Column(Float)
    rku               = Column(Float)
    note              = Column(Text)


class RawSample(Base):
    """One row per raw data sample (the full-resolution signal shown in the
    CoF Analysis results table: Time / CoF / Filtered CoF)."""
    __tablename__ = "raw_samples"

    id           = Column(Integer, primary_key=True)
    test_id      = Column(Integer, ForeignKey("tests.id"), nullable=False, index=True)
    row_index    = Column(Integer)
    time         = Column(Float)
    cof          = Column(Float)
    filtered_cof = Column(Float)

    test = relationship("Test", back_populates="raw_samples")


def create_tables() -> None:
    """Create all tables if they do not exist yet, and add any columns that
    are new to the models but missing from an already-created table. This app
    has a single local SQLite file with no other consumers, so a plain
    ALTER TABLE ADD COLUMN is sufficient — no migration tool needed."""
    Base.metadata.create_all(bind=engine)

    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if table.name not in existing_tables:
                continue  # just created above, already has every column
            existing_cols = set()
            for c in inspector.get_columns(table.name):
                existing_cols.add(c["name"])
            for column in table.columns:
                if column.name not in existing_cols:
                    col_type = column.type.compile(dialect=engine.dialect)
                    conn.execute(text(
                        f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {col_type}'
                    ))
    _add_builtin_info_columns()
    _move_units_out_of_names()
    _add_materials_from_tests()


# (name, unit, kind, Test attribute, protected), in the order they are shown.
# Stroke is protected because the velocity charts and Export summary need it,
# in mm. Sample is, because it is chosen from the Samples tab's list.
BUILTIN_INFO_COLUMNS = [
    ("CoF reviewed", "", "text", "cof_reviewed", 0),
    ("Parameters reviewed", "", "text", "params_reviewed", 0),
    ("Experimental steps", "", "text", "experimental_steps", 0),
    ("Test date", "", "text", "test_date", 0),
    ("Operator", "", "text", "operator", 0),
    ("Sample", "", "text", "sample", 1),
    ("Counter body", "", "text", "counter_body", 0),
    ("Programme", "", "text", "programme", 0),
    ("Normal force set", "N", "number", "normal_force_set", 0),
    ("Normal force", "N", "number", "normal_force", 0),
    ("Ice", "", "text", "ice_state", 0),
    ("Water", "", "text", "water", 0),
    ("Water volume", "ml", "number", "water_volume", 0),
    ("Running-in", "", "text", "running_in", 0),
    ("Chamber temperature", "°C", "number", "temperature", 0),
    ("Humidity", "%", "number", "humidity", 0),
    ("Ambient temperature", "°C", "number", "ambient_temperature", 0),
    ("Ambient humidity", "%", "number", "ambient_humidity", 0),
    ("Air pressure", "bar", "number", "air_pressure", 0),
    ("Chamber", "", "text", "chamber_state", 0),
    ("Sample cooled in", "", "text", "cooling_place", 0),
    ("Time after cooling", "min", "number", "cooling_wait", 0),
    ("Test order on ice", "", "text", "ice_order", 0),
    ("Ice surface temperature", "°C", "number", "ice_surface_temp", 0),
    ("Ice bulk temperature", "°C", "number", "ice_bulk_temp", 0),
    ("Ice unevenness", "µm", "number", "ice_unevenness", 0),
    ("Stroke", "mm", "number", "stroke_mm", 1),
    ("Matrix evaluation", "", "text", "matrix_evaluation", 0),
    ("Note", "", "text", "note", 0),
]

# The columns chosen from a fixed list: {Test attribute: choices}.
COLUMN_CHOICES = {
    "cof_reviewed": ["yes", "no"],
    "params_reviewed": ["yes", "no"],
    "counter_body": ["ice", "POM (dry contact)"],
    "ice_state": ["dry", "wet"],
    "chamber_state": ["open", "closed", "closed (plexiglass)", "covered with plastic foil"],
    "cooling_place": ["freezer", "cooling chamber"],
}

# Names the Database tab's two tables already use, so no added column can
# have them. Compared in lower case.
RESERVED_COLUMN_NAMES = [
    "id", "file name", "saved", "evaluation", "filter pts", "static %",
    "dyn min %", "dyn max %", "steps", "empty fields", "material",
    "step", "start", "end", "drehzahl", "velocity", "direction",
    "static cof", "static sd", "dynamic cof", "dynamic sd", "step note",
    "cof reviewed by", "parameters reviewed by", "load correction",
]


def _add_builtin_info_columns() -> None:
    """Put each built-in column into info_columns once."""
    db = SessionLocal()
    try:
        # A test's material comes from its sample now, so it is no box any
        # more. The name of this column is the one from before ice
        # temperatures were stored too.
        db.query(InfoColumn).filter(InfoColumn.field == "material").delete()
        (db.query(InfoColumn)
         .filter(InfoColumn.field == "temperature", InfoColumn.name == "Temperature")
         .update({InfoColumn.name: "Chamber temperature"}))
        for name, unit, kind, field, protected in BUILTIN_INFO_COLUMNS:
            found = db.query(InfoColumn).filter(InfoColumn.field == field).first()
            if found is None:
                db.add(InfoColumn(name=name, unit=unit, kind=kind, field=field,
                                  protected=protected, deleted=0))
            elif protected:
                # Saved before this column was protected.
                found.protected = 1
                found.deleted = 0
        db.commit()
    finally:
        db.close()


def _add_materials_from_tests() -> None:
    """A material typed in by hand on a test, from before there was a list
    to choose from, joins the list once, so the test can still show it."""
    db = SessionLocal()
    try:
        known = []
        for r in db.query(Material).all():
            known.append(r.name)
        for row in db.query(Test.material).distinct().all():
            name = row[0]
            if name is None or name.strip() == "" or name.strip().lower() == "nan":
                continue
            if name not in known:
                known.append(name)
                db.add(Material(name=name))
        db.commit()
    finally:
        db.close()


def split_name_and_unit(text_value: str):
    """"Ice thickness [mm]" gives ("Ice thickness", "mm"). A text without a
    "[unit]" at its end comes back whole, with the unit ""."""
    text_value = text_value.strip()
    if text_value.endswith("]") and "[" in text_value:
        position = text_value.rindex("[")
        name = text_value[:position].strip()
        unit = text_value[position + 1:-1].strip()
        if name != "":
            return name, unit
    return text_value, ""


def _move_units_out_of_names() -> None:
    """Rows saved when the unit was still part of the name."""
    db = SessionLocal()
    try:
        for r in db.query(InfoColumn).filter(InfoColumn.unit.is_(None)).all():
            r.name, r.unit = split_name_and_unit(r.name)
        db.commit()
    finally:
        db.close()


def column_label(name: str, unit: str) -> str:
    """How a column is headed in a table: "Temperature [°C]"."""
    if unit:
        return f"{name} [{unit}]"
    return name


def _clean(v) -> Optional[float]:
    """Convert NaN / inf to None so SQLite accepts it."""
    try:
        if v is None:
            return None
        v_as_float = float(v)
        if math.isnan(v_as_float) or math.isinf(v_as_float):
            return None
        return v_as_float
    except (TypeError, ValueError):
        return None


def _add_evaluation_rows(db, test, stats_df, plus_minus_df, per_cycle_df, minima_df):
    """Add the rows of one evaluation (per step, plus/minus, per cycle and
    zero crossings) to `test`. The caller commits."""
    for _, row in stats_df.iterrows():
        db.add(Result(
            test_id=test.id,
            time_range=row.get("Time Range"),
            static_mean_cof=_clean(row.get("Static Avg")),
            static_sd=_clean(row.get("Static Std Dev")),
            static_n=_clean(row.get("Static N")),
            static_sum=_clean(row.get("Static Avg x N")),
            static_variance=_clean(row.get("Static Var")),
            dynamic_mean_cof=_clean(row.get("Dynamic Avg")),
            dynamic_sd=_clean(row.get("Dynamic Std Dev")),
            dynamic_n=_clean(row.get("Dynamic N")),
            dynamic_sum=_clean(row.get("Dynamic Avg x N")),
            dynamic_variance=_clean(row.get("Dynamic Var")),
            note=row.get("Note"),
        ))

    if plus_minus_df is not None:
        row_index = 0
        for _, row in plus_minus_df.iterrows():
            db.add(PlusMinusResult(
                test_id=test.id,
                row_index=row_index,
                group_name=row.get("Group"),
                time_range=row.get("Time Range"),
                static_mean_cof=_clean(row.get("Static Avg")),
                static_sd=_clean(row.get("Static Std Dev")),
                static_n=_clean(row.get("Static N")),
                static_sum=_clean(row.get("Static Avg x N")),
                static_variance=_clean(row.get("Static Var")),
                dynamic_mean_cof=_clean(row.get("Dynamic Avg")),
                dynamic_sd=_clean(row.get("Dynamic Std Dev")),
                dynamic_n=_clean(row.get("Dynamic N")),
                dynamic_sum=_clean(row.get("Dynamic Avg x N")),
                dynamic_variance=_clean(row.get("Dynamic Var")),
            ))
            row_index = row_index + 1

    for idx, row in per_cycle_df.iterrows():
        db.add(PerCycle(
            test_id=test.id, cycle_index=int(idx),
            static_cof_time=_clean(row.get("staticCoFTime")),
            static_cof=_clean(row.get("staticCoF")),
            dynamic_cof_time=_clean(row.get("dynamicCoFTime")),
            dynamic_cof=_clean(row.get("dynamicCoF")),
            dynamic_sd=_clean(row.get("dynamicCoFSD")),
            dynamic_n=_clean(row.get("dynamicCoFn")),
            dynamic_sigma=_clean(row.get("dynamicCoFsigma")),
            dynamic_variance=_clean(row.get("dynamicCoFvariance")),
            start_dynamic_time=_clean(row.get("startdynamicTime")),
            start_dynamic_cof=_clean(row.get("startdynamicCoF")),
            end_dynamic_time=_clean(row.get("enddynamicTime")),
            end_dynamic_cof=_clean(row.get("enddynamicCoF")),
        ))

    if minima_df is not None and not minima_df.empty:
        _records = []
        for idx, row in minima_df.iterrows():
            _records.append({
                "test_id": test.id, "crossing_index": int(idx),
                "minus_min_time": _clean(row.get("-Min Zeit")),
                "minus_min_cof": _clean(row.get("-Min CoF")),
                "plus_min_time": _clean(row.get("+Min Zeit")),
                "plus_min_cof": _clean(row.get("+Min CoF")),
                "min_time": _clean(row.get("Min Zeit")),
                "min_cof": _clean(row.get("Min CoF")),
            })
        db.bulk_insert_mappings(Minima, _records)


def save_evaluation(
    file_name: str,
    data_type: str,
    filter_window,
    static_range: float,
    dynamic_min: float,
    dynamic_max: float,
    stats_df: pd.DataFrame,       # from stat_funcs.CoF_Stat — one row per active step
    per_cycle_df: pd.DataFrame,   # from cof_eval["cof_res"] — one row per cycle
    raw_df: Optional[pd.DataFrame] = None,    # "Zeit", "CoF", optionally "Filtered CoF" — one row per raw sample
    minima_df: Optional[pd.DataFrame] = None, # from cof_eval["minima"] — one row per zero-crossing pair
    static_method: str = "fixed_window",      # see Test.static_method
    step_df: Optional[pd.DataFrame] = None,   # the file's step table — see Step
    plus_minus_df: Optional[pd.DataFrame] = None,  # from pipeline.compute_plus_minus_stats
    test_id: Optional[int] = None,  # keep this id (a test saved again); None = the next free id
    load_correction: Optional[float] = None,  # [N] see Test.load_correction
    pulse_boxes: Optional[dict] = None,  # see Test.pulse_boxes
    ignored_steps: Optional[list] = None,  # see Test.ignored_steps
) -> int:
    """Persist one complete evaluation to the database. Returns the new test.id.

    A test saved again: pass its id as `test_id`. The old copy is deleted
    in the same go as the new one is saved, so if anything fails (e.g. the
    database is busy), both are undone and the old test is still there."""
    db = SessionLocal()
    try:
        if test_id is not None:
            old_test = db.query(Test).filter(Test.id == test_id).first()
            if old_test is not None:
                db.delete(old_test)
                db.flush()
        if filter_window is None:
            _filter_window_value = None
        else:
            _filter_window_value = int(filter_window)
        if pulse_boxes is None:
            _pulse_boxes_text = None
        else:
            _pulse_boxes_text = _write_pulse_boxes(pulse_boxes)
        test = Test(
            id=test_id,
            file_name=file_name, data_type=data_type,
            filter_window=_filter_window_value,
            static_range=static_range, dynamic_min=dynamic_min, dynamic_max=dynamic_max,
            static_method=static_method,
            load_correction=load_correction,
            pulse_boxes=_pulse_boxes_text,
            ignored_steps=write_ignored_steps(ignored_steps),
        )
        db.add(test)
        db.flush()  # populate test.id before adding children

        _add_evaluation_rows(db, test, stats_df, plus_minus_df, per_cycle_df, minima_df)

        if step_df is not None and not step_df.empty:
            for idx, row in step_df.iterrows():
                if "Drehzahl" in step_df.columns:
                    _speed = _clean(row.get("Drehzahl"))
                else:
                    _speed = None
                if "inactive" in step_df.columns and bool(row.get("inactive")):
                    _inactive = 1
                else:
                    _inactive = 0
                db.add(Step(
                    test_id=test.id, step_index=int(idx),
                    start_time=_clean(row.get("Startzeit [s]")),
                    end_time=_clean(row.get("Endzeit [s]")),
                    speed=_speed, inactive=_inactive,
                ))

        if raw_df is not None and not raw_df.empty:
            _times = raw_df["Zeit"].tolist()
            _cofs = raw_df["CoF"].tolist()
            _has_filtered = "Filtered CoF" in raw_df.columns
            if _has_filtered:
                _filtered = raw_df["Filtered CoF"].tolist()
            else:
                _filtered = [None] * len(raw_df)

            _records = []
            for i in range(len(_times)):
                if _has_filtered:
                    _filtered_cof_value = _clean(_filtered[i])
                else:
                    _filtered_cof_value = None
                _records.append({
                    "test_id": test.id, "row_index": i,
                    "time": _clean(_times[i]), "cof": _clean(_cofs[i]),
                    "filtered_cof": _filtered_cof_value,
                })
            db.bulk_insert_mappings(RawSample, _records)

        db.commit()
        return test.id
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def find_existing_test(file_name: str):
    """Return the existing Test row with this exact file name, or None."""
    db = SessionLocal()
    try:
        return db.query(Test).filter(Test.file_name == file_name).first()
    finally:
        db.close()


def list_tests() -> list[dict]:
    """All saved tests, newest first, with their Result rows flattened in."""
    db = SessionLocal()
    try:
        tests = db.query(Test).order_by(Test.id.desc()).all()
        out = []
        for t in tests:
            # For a test evaluated with the speed pulse the Static % window
            # was not what found the static CoF, so the column says so
            # instead of showing a number that was not used.
            if t.static_method == "pulse":
                static_range_shown = "pulse"
            else:
                static_range_shown = t.static_range
            row = {
                "id": t.id,
                "file_name": t.file_name,
                "data_type": t.data_type,
                "uploaded_at": t.uploaded_at,
                "filter_window": t.filter_window,
                "static_range": static_range_shown,
                "dynamic_min": t.dynamic_min,
                "dynamic_max": t.dynamic_max,
                "steps": len(t.results),
                "temperature": t.temperature,
                "humidity": t.humidity,
                "material": t.material,
                "note": t.note,
                "stroke_mm": t.stroke_mm,
                "load_correction": t.load_correction,
                "cof_reviewed_by": t.cof_reviewed_by,
                "params_reviewed_by": t.params_reviewed_by,
            }
            out.append(row)
        return out
    finally:
        db.close()


def list_tests_df() -> pd.DataFrame:
    """list_tests(), as a DataFrame with the right columns present even when
    there are no saved tests yet - so the tests table doesn't render with a
    blank schema.
    """
    tests = list_tests()
    if tests:
        return pd.DataFrame(tests)
    return pd.DataFrame(columns=[
        "id", "file_name", "data_type", "uploaded_at", "filter_window",
        "static_range", "dynamic_min", "dynamic_max", "steps",
        "temperature", "humidity", "material", "note", "stroke_mm",
    ])


DETAIL_FIELDS = ["temperature", "humidity", "material", "note", "stroke_mm"]


def _range_numbers(text_range):
    """(start, end) from a results time range like "60.0-80.0", or None."""
    if not text_range:
        return None
    # older rows used an en dash as the separator
    parts = str(text_range).replace("\u2013", "-").split("-")
    if len(parts) != 2:
        return None
    try:
        return float(parts[0]), float(parts[1])
    except ValueError:
        return None


def get_step_results(test_id: int) -> pd.DataFrame:
    """One row per evaluated step of a saved test, in time order: start and
    end time [s], speed [U/min] (None when unknown), and the step's static
    and dynamic mean CoF with their standard deviations, and "uncertain"
    (True when the step is marked experimentally uncertain). Steps without
    numbers (skipped as noisy, or no cycles) are left out.

    A result row only knows its time range as text ("60.0-80.0"), so it is
    matched to its step by start and end time."""
    db = SessionLocal()
    try:
        steps = (
            db.query(Step).filter(Step.test_id == test_id)
            .order_by(Step.step_index).all()
        )
        results = db.query(Result).filter(Result.test_id == test_id).all()
        test = db.query(Test).filter(Test.id == test_id).first()
    finally:
        db.close()
    # Uncertain steps: the note of the result, or (for tests answered before
    # the note was saved) the test's "Experimental steps" answer.
    uncertain_names = []
    if test is not None:
        _answer, uncertain_names = read_experimental_steps(test.experimental_steps)

    rows = []
    for r in results:
        if r.static_mean_cof is None or r.dynamic_mean_cof is None:
            continue
        time_range = _range_numbers(r.time_range)
        if time_range is None:
            continue
        start = time_range[0]
        end = time_range[1]
        speed = None
        for s in steps:
            if abs(s.start_time - start) <= 0.05 and abs(s.end_time - end) <= 0.05:
                speed = s.speed
                break
        rows.append({
            "start": start,
            "end": end,
            "speed": speed,
            "static_mean": r.static_mean_cof,
            "static_sd": r.static_sd,
            "dynamic_mean": r.dynamic_mean_cof,
            "dynamic_sd": r.dynamic_sd,
            "uncertain": r.note == NOTE_UNCERTAIN or step_label(start, end) in uncertain_names,
        })
    table = pd.DataFrame(rows, columns=[
        "start", "end", "speed", "static_mean", "static_sd", "dynamic_mean", "dynamic_sd", "uncertain",
    ])
    return table.sort_values("start").reset_index(drop=True)


def get_test_details(test_id: int) -> dict:
    """The hand-typed conditions of one saved test: {"temperature",
    "humidity", "material", "note"}, each None when not filled in.
    Returns None if the test does not exist."""
    db = SessionLocal()
    try:
        test = db.query(Test).filter(Test.id == test_id).first()
        if test is None:
            return None
        details = {}
        for name in DETAIL_FIELDS:
            details[name] = getattr(test, name)
        return details
    finally:
        db.close()


def save_test_details(test_id: int, details: dict) -> bool:
    """Store the hand-typed conditions on a saved test. `details` has the
    same keys as get_test_details; temperature and humidity must already be
    numbers (or None). Returns whether the test was found."""
    db = SessionLocal()
    try:
        test = db.query(Test).filter(Test.id == test_id).first()
        if test is None:
            return False
        for name in DETAIL_FIELDS:
            setattr(test, name, details.get(name))
        db.commit()
        return True
    finally:
        db.close()


def save_full_evaluation(
    file_name: str,
    filter_params,
    eval_params,
    df_display: pd.DataFrame,
    df_proc: pd.DataFrame,
    filter_active: bool,
    cof_eval: dict,
    stats_result: pd.DataFrame,
    step_df: Optional[pd.DataFrame] = None,
    plus_minus_result: Optional[pd.DataFrame] = None,
    test_id: Optional[int] = None,
    load_correction: Optional[float] = None,
    ignored_steps: Optional[list] = None,
) -> int:
    """Build the raw-sample dataframe from the current pipeline state and
    persist one full evaluation via save_evaluation(). Returns the new
    test.id. The caller decides whether a test of the same name may be
    replaced (find_existing_test). `test_id`: when a test is saved again,
    pass its id - it keeps its number, and the old copy is replaced in the
    same go (see save_evaluation), so do not delete it first.
    """
    raw_df = df_display[["Zeit", "CoF"]].copy()
    if filter_active:
        raw_df["Filtered CoF"] = df_proc["CoF"].values
    if filter_params:
        filter_window = int(filter_params["filter_points"])
    else:
        filter_window = None
    return save_evaluation(
        file_name=file_name,
        data_type="OFT",
        filter_window=filter_window,
        static_range=float(eval_params["static_range"]),
        dynamic_min=float(eval_params["dyn_min"]),
        dynamic_max=float(eval_params["dyn_max"]),
        stats_df=stats_result,
        per_cycle_df=cof_eval["cof_res"],
        raw_df=raw_df,
        minima_df=cof_eval["minima"],
        static_method=cof_eval.get("static_method", "fixed_window"),
        step_df=step_df,
        plus_minus_df=plus_minus_result,
        test_id=test_id,
        load_correction=load_correction,
        pulse_boxes=cof_eval.get("pulse_boxes"),
        ignored_steps=ignored_steps,
    )


def tests_to_evaluate_again() -> list[dict]:
    """The tests evaluate_all_again.py works on, {"id", "file_name"}: every
    test nobody has answered "CoF reviewed" for, and that was not evaluated
    with the newest rule for the static peak yet."""
    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT id, file_name, pulse_boxes FROM tests "
            "WHERE cof_reviewed IS NULL ORDER BY file_name"
        )).fetchall()
    tests = []
    for row in rows:
        if not _has_newest_peak_rule(row[2]):
            tests.append({"id": row[0], "file_name": row[1]})
    return tests


def replace_evaluation(test_id: int, cof_eval: dict, stats_result: pd.DataFrame,
                       plus_minus_result: pd.DataFrame) -> bool:
    """Put a new evaluation in the place of a test's old one. Only the
    results change: the signal, the steps, the information typed in, the
    review marks and the id stay. The old results go and the new ones come
    in one go, so if anything fails, the old ones are still there.

    Returns False, and changes nothing, when the test must be left alone:
    somebody has reviewed it, has it open for review right now, has just
    evaluated it, or has put its pulse at another place than the app does."""
    db = SessionLocal()
    try:
        test = db.query(Test).filter(Test.id == test_id).first()
        if test is None or test.cof_reviewed is not None:
            return False
        if test.pulse_boxes is not None:
            if _has_newest_peak_rule(test.pulse_boxes):
                return False
            if _read_pulse_boxes(test.pulse_boxes) != cof_eval["pulse_boxes"]:
                return False
        if test.cof_claim_at is not None and test.cof_claim_at >= _time_text(REVIEW_CLAIM_MINUTES):
            return False
        for table in (Result, PlusMinusResult, PerCycle, Minima):
            db.query(table).filter(table.test_id == test_id).delete(synchronize_session=False)
        _add_evaluation_rows(
            db, test, stats_result, plus_minus_result, cof_eval["cof_res"], cof_eval["minima"],
        )
        test.static_method = cof_eval["static_method"]
        test.pulse_boxes = _write_pulse_boxes(cof_eval["pulse_boxes"])
        db.commit()
        return True
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def get_step_df(test_id: int):
    """The saved test's step table in the shape the pipeline uses
    ("Startzeit [s]", "Endzeit [s]", "inactive", and "Drehzahl" when any
    speed is stored), or None when the test has no steps at all.

    Tests saved before the steps table existed have no Step rows; their
    step windows are recovered from the Result rows' "start-end" time-range
    text instead (no speed is known for those, so no Drehzahl column).
    """
    db = SessionLocal()
    try:
        steps = (
            db.query(Step).filter(Step.test_id == test_id)
            .order_by(Step.step_index).all()
        )
        results = db.query(Result).filter(Result.test_id == test_id).all()
    finally:
        db.close()

    starts = []
    ends = []
    speeds = []
    inactive = []
    if len(steps) > 0:
        for s in steps:
            starts.append(s.start_time)
            ends.append(s.end_time)
            speeds.append(s.speed)
            inactive.append(bool(s.inactive))
    else:
        for r in results:
            time_range = _range_numbers(r.time_range)
            if time_range is None:
                continue
            starts.append(time_range[0])
            ends.append(time_range[1])
            speeds.append(None)
            inactive.append(False)

    if len(starts) == 0:
        return None
    step_df = pd.DataFrame({
        "Startzeit [s]": starts,
        "Endzeit [s]": ends,
        "inactive": inactive,
    })
    has_speed = False
    for v in speeds:
        if v is not None:
            has_speed = True
    if has_speed:
        step_df["Drehzahl"] = speeds
    return step_df


def _write_pulse_boxes(pulse_boxes):
    """The pulse boxes as the text stored in Test.pulse_boxes."""
    stored = {
        "offsets_ms": pulse_boxes["offsets_ms"],
        "reversed": pulse_boxes["reversed"],
        "peak_rule": STATIC_PEAK_RULE,
    }
    return json.dumps(stored)


def _has_newest_peak_rule(text_value):
    """Whether a test with this Test.pulse_boxes was evaluated with the
    newest rule for the static peak. Without a number in it, it was the
    first rule."""
    if text_value is None:
        return False
    return json.loads(text_value).get("peak_rule", 1) >= STATIC_PEAK_RULE


def _read_pulse_boxes(text_value):
    """Test.pulse_boxes as a dict again. JSON turns the step numbers into
    text, so they are made numbers here."""
    stored = json.loads(text_value)
    offsets_ms = {}
    for key in stored["offsets_ms"]:
        offsets_ms[int(key)] = float(stored["offsets_ms"][key])
    return {"offsets_ms": offsets_ms, "reversed": stored["reversed"]}


def load_test_for_analysis(test_id: int, with_pulse_boxes: bool = True) -> dict:
    """Everything the Analysis tab needs to show a saved test as if it had
    just been evaluated: the raw and filtered signal, the parameters, the
    evaluation result in Evaluate()'s own column names, and the step table.
    Returns None if the test does not exist.

    `with_pulse_boxes` False: for a test saved without pulse numbers, do not
    calculate them back (that takes a few seconds)."""
    import pipeline
    from physics import utility_functions

    db = SessionLocal()
    try:
        test = db.query(Test).filter(Test.id == test_id).first()
        if test is None:
            return None
        file_name = test.file_name
        filter_window = test.filter_window
        eval_params = {
            "static_range": str(test.static_range),
            "dyn_min": str(test.dynamic_min),
            "dyn_max": str(test.dynamic_max),
        }
        static_method = test.static_method or "fixed_window"
        pulse_boxes_text = test.pulse_boxes
        ignored_steps = read_ignored_steps(test.ignored_steps)
        _answer, uncertain_steps = read_experimental_steps(test.experimental_steps)
        cycles = (
            db.query(PerCycle).filter(PerCycle.test_id == test_id)
            .order_by(PerCycle.cycle_index).all()
        )
        mins = (
            db.query(Minima).filter(Minima.test_id == test_id)
            .order_by(Minima.crossing_index).all()
        )
    finally:
        db.close()

    raw = get_full_raw_table(test_id)
    step_df = get_step_df(test_id)

    df_display = pd.DataFrame({"Zeit": raw["Time [s]"], "CoF": raw["CoF"]})
    if step_df is not None and "Drehzahl" in step_df.columns:
        df_display = utility_functions.assign_step_speed(df_display, step_df)
    if "Filtered CoF" in raw.columns:
        df_proc = df_display.copy()
        df_proc["CoF"] = raw["Filtered CoF"].values
        filter_params = {"filter_points": str(filter_window)}
    else:
        df_proc = df_display.copy()
        filter_params = None

    def _col(rows, name):
        values = []
        for r in rows:
            values.append(getattr(r, name))
        return values

    cof_res = pd.DataFrame({
        "startdynamicTime": _col(cycles, "start_dynamic_time"),
        "startdynamicCoF": _col(cycles, "start_dynamic_cof"),
        "enddynamicTime": _col(cycles, "end_dynamic_time"),
        "enddynamicCoF": _col(cycles, "end_dynamic_cof"),
        "dynamicCoFTime": _col(cycles, "dynamic_cof_time"),
        "dynamicCoF": _col(cycles, "dynamic_cof"),
        "dynamicCoFSD": _col(cycles, "dynamic_sd"),
        "dynamicCoFn": _col(cycles, "dynamic_n"),
        "dynamicCoFsigma": _col(cycles, "dynamic_sigma"),
        "dynamicCoFvariance": _col(cycles, "dynamic_variance"),
        "staticCoF": _col(cycles, "static_cof"),
        "staticCoFTime": _col(cycles, "static_cof_time"),
    })
    minima = pd.DataFrame({
        "-Min Zeit": _col(mins, "minus_min_time"),
        "-Min CoF": _col(mins, "minus_min_cof"),
        "+Min Zeit": _col(mins, "plus_min_time"),
        "+Min CoF": _col(mins, "plus_min_cof"),
        "Min Zeit": _col(mins, "min_time"),
        "Min CoF": _col(mins, "min_cof"),
    })
    # What the chart's pulse boxes showed (None = evaluated without pulse)
    if static_method != "pulse":
        pulse_boxes = None
    elif pulse_boxes_text is not None:
        pulse_boxes = _read_pulse_boxes(pulse_boxes_text)
    elif not with_pulse_boxes:
        pulse_boxes = None
    else:
        pulse_boxes = pipeline.find_pulse_boxes(
            df_display, df_proc, step_df, minima, cof_res, eval_params,
        )
    return {
        "test_id": test_id,
        # Different at every load, so the chart fills its pulse boxes again
        "load_id": datetime.now().isoformat(),
        "file_name": file_name,
        "df_display": df_display,
        "df_proc": df_proc,
        "filter_params": filter_params,
        "eval_params": eval_params,
        "static_method": static_method,
        "cof_eval": {
            "minima": minima, "cof_res": cof_res, "static_method": static_method,
            "pulse_boxes": pulse_boxes,
        },
        "step_df": step_df,
        "ignored_steps": ignored_steps,
        "uncertain_steps": uncertain_steps,
    }


def write_ignored_steps(ignored_steps):
    """The ignored steps as stored in Test.ignored_steps: None when there
    are none."""
    if ignored_steps is None or len(ignored_steps) == 0:
        return None
    names = []
    for name in ignored_steps:
        names.append(str(name))
    names.sort()
    return json.dumps(names)


def read_ignored_steps(text_value):
    """Test.ignored_steps as a list of step names ([] when there are none)."""
    if text_value is None or str(text_value).strip() == "":
        return []
    names = []
    for name in json.loads(text_value):
        names.append(str(name))
    return names


def get_ignored_steps(test_id):
    """The steps ignored by hand, saved with a test (a list of names)."""
    db = SessionLocal()
    try:
        test = db.query(Test).filter(Test.id == test_id).first()
        if test is None:
            return []
        return read_ignored_steps(test.ignored_steps)
    finally:
        db.close()


# CoF_Stat's column names, which the plus/minus rows use too.
STATS_COLUMNS = [
    "Time Range",
    "Static Avg", "Static Std Dev", "Static N", "Static Avg x N", "Static Var",
    "Dynamic Avg", "Dynamic Std Dev", "Dynamic N", "Dynamic Avg x N", "Dynamic Var",
]


def _result_row_as_dict(r) -> dict:
    """A Result or PlusMinusResult row, with CoF_Stat's column names."""
    return {
        "Time Range": r.time_range,
        "Static Avg": r.static_mean_cof,
        "Static Std Dev": r.static_sd,
        "Static N": r.static_n,
        "Static Avg x N": r.static_sum,
        "Static Var": r.static_variance,
        "Dynamic Avg": r.dynamic_mean_cof,
        "Dynamic Std Dev": r.dynamic_sd,
        "Dynamic N": r.dynamic_n,
        "Dynamic Avg x N": r.dynamic_sum,
        "Dynamic Var": r.dynamic_variance,
    }


def get_stats_df(test_id: int) -> pd.DataFrame:
    """A saved test's per-step results with CoF_Stat's own column names
    (what pipeline.compute_stats returns), in the order they were saved."""
    db = SessionLocal()
    try:
        results = (
            db.query(Result).filter(Result.test_id == test_id)
            .order_by(Result.id).all()
        )
    finally:
        db.close()
    rows = []
    for r in results:
        rows.append(_result_row_as_dict(r))
    return pd.DataFrame(rows, columns=STATS_COLUMNS)


def get_plus_minus_df(test_id: int) -> pd.DataFrame:
    """A saved test's CoF AVG / CoF+ / CoF- rows, in the same shape as
    pipeline.compute_plus_minus_stats (without its "Check" column).

    Tests saved before the plus_minus_results table existed have no rows
    there; for those the rows are calculated from the saved cycles and
    steps instead, which gives the same numbers."""
    db = SessionLocal()
    try:
        stored = (
            db.query(PlusMinusResult).filter(PlusMinusResult.test_id == test_id)
            .order_by(PlusMinusResult.row_index).all()
        )
        cycles = []
        if len(stored) == 0:
            cycles = (
                db.query(PerCycle).filter(PerCycle.test_id == test_id)
                .order_by(PerCycle.cycle_index).all()
            )
    finally:
        db.close()

    columns = ["Group"] + STATS_COLUMNS
    if len(stored) > 0:
        rows = []
        for r in stored:
            row = _result_row_as_dict(r)
            row["Group"] = r.group_name
            rows.append(row)
        return pd.DataFrame(rows, columns=columns)

    if len(cycles) == 0:
        return pd.DataFrame(columns=columns)

    import pipeline

    static_times = []
    static_cofs = []
    dynamic_cofs = []
    dynamic_ns = []
    dynamic_sums = []
    dynamic_variances = []
    for c in cycles:
        static_times.append(c.static_cof_time)
        static_cofs.append(c.static_cof)
        dynamic_cofs.append(c.dynamic_cof)
        dynamic_ns.append(c.dynamic_n)
        dynamic_sums.append(c.dynamic_sigma)
        dynamic_variances.append(c.dynamic_variance)
    cof_res = pd.DataFrame({
        "staticCoFTime": static_times,
        "staticCoF": static_cofs,
        "dynamicCoF": dynamic_cofs,
        "dynamicCoFn": dynamic_ns,
        "dynamicCoFsigma": dynamic_sums,
        "dynamicCoFvariance": dynamic_variances,
    }).astype(float)
    # Only used when the test has no steps: then the whole test is one
    # step, from its first to its last cycle.
    df_display = pd.DataFrame({"Zeit": cof_res["staticCoFTime"]})
    table = pipeline.compute_plus_minus_stats(
        {"cof_res": cof_res}, df_display, get_step_df(test_id), None,
    )
    return table[columns]


def list_info_columns() -> list[dict]:
    """The information columns in use, in the order they are shown:
    built-in ones first, then the added ones, oldest first."""
    db = SessionLocal()
    try:
        rows = db.query(InfoColumn).order_by(InfoColumn.id).all()
    finally:
        db.close()
    columns = []
    for r in rows:
        if not r.deleted:
            columns.append({
                "id": r.id,
                "key": "c%d" % r.id,
                "name": r.name,
                "unit": r.unit or "",
                "label": column_label(r.name, r.unit),
                "kind": r.kind,
                "field": r.field,
                "protected": bool(r.protected),
            })
    columns.sort(key=_column_position)
    return columns


def _column_position(column: dict) -> tuple:
    """Sorts built-in columns in the order of BUILTIN_INFO_COLUMNS, then the
    added ones, oldest first."""
    for position in range(len(BUILTIN_INFO_COLUMNS)):
        if BUILTIN_INFO_COLUMNS[position][3] == column["field"]:
            return (position, 0)
    return (len(BUILTIN_INFO_COLUMNS), column["id"])


def deleted_info_fields() -> list[str]:
    """The Test attributes of the built-in columns that were deleted."""
    db = SessionLocal()
    try:
        rows = db.query(InfoColumn).filter(InfoColumn.deleted == 1).all()
    finally:
        db.close()
    fields = []
    for r in rows:
        fields.append(r.field)
    return fields


def _read_name_and_unit(name: str, unit: str):
    """What was typed for a column: its name and unit, without the spaces
    around them. "[mm]" typed after the name counts as the unit, unless a
    unit was typed separately."""
    name = name.strip()
    unit = unit.strip()
    if unit == "":
        name, unit = split_name_and_unit(name)
    if name == "":
        raise ValueError("type a name for the column")
    if name.lower() in RESERVED_COLUMN_NAMES:
        raise ValueError(f"the table already has a column named {name}")
    return name, unit


def add_info_column(name: str, kind: str, unit: str = "") -> str:
    """Add a column for every test, or bring back a deleted built-in column
    of the same name. Returns the label the column ended up with. Raises
    ValueError when the name is empty or already taken."""
    name, unit = _read_name_and_unit(name, unit)
    wanted = name.lower()
    db = SessionLocal()
    try:
        for r in db.query(InfoColumn).all():
            if r.name.lower() != wanted:
                continue
            if not r.deleted:
                raise ValueError(f"the table already has a column named {r.name}")
            r.deleted = 0
            if unit != "":
                r.unit = unit
            label = column_label(r.name, r.unit)
            db.commit()
            return label
        db.add(InfoColumn(name=name, unit=unit, kind=kind, field=None, protected=0, deleted=0))
        db.commit()
        return column_label(name, unit)
    finally:
        db.close()


def rename_info_column(column_id: int, name: str, unit: str) -> str:
    """Change a column's name and unit; its values stay as they are, so a
    new unit does not convert them. Returns the new label. Raises ValueError
    for a protected column, or when the name is empty or already taken."""
    name, unit = _read_name_and_unit(name, unit)
    wanted = name.lower()
    db = SessionLocal()
    try:
        column = db.query(InfoColumn).filter(InfoColumn.id == column_id).first()
        if column is None:
            raise ValueError("that column no longer exists")
        if column.protected:
            raise ValueError(f"{column.name} is needed by the app and can't be renamed")
        # Deleted built-in columns count too: "Add column" brings them back
        # by name.
        for r in db.query(InfoColumn).all():
            if r.id != column_id and r.name.lower() == wanted:
                raise ValueError(f"the table already has a column named {r.name}")
        column.name = name
        column.unit = unit
        db.commit()
        return column_label(name, unit)
    finally:
        db.close()


def delete_info_column(column_id: int) -> str:
    """Delete a column and all its values, in every test. Returns its name.
    Raises ValueError for a protected column."""
    db = SessionLocal()
    try:
        column = db.query(InfoColumn).filter(InfoColumn.id == column_id).first()
        if column is None:
            raise ValueError("that column no longer exists")
        if column.protected:
            raise ValueError(f"{column.name} is needed by the app and can't be deleted")
        name = column.name
        if column.field is not None:
            for test in db.query(Test).all():
                setattr(test, column.field, None)
            column.deleted = 1
        else:
            db.query(InfoValue).filter(InfoValue.column_id == column_id).delete()
            db.delete(column)
        db.commit()
        return name
    finally:
        db.close()


def _stored_value(text_value, kind):
    """An added column's stored text as the value it stands for."""
    if text_value is None:
        return None
    if kind == "number":
        return float(text_value)
    return text_value


def get_all_info_values() -> dict:
    """Every test's information: {test id: {column id: value or None}}."""
    columns = list_info_columns()
    db = SessionLocal()
    try:
        tests = db.query(Test).all()
        stored = db.query(InfoValue).all()
        all_values = {}
        for test in tests:
            values = {}
            for column in columns:
                if column["field"] is not None:
                    values[column["id"]] = getattr(test, column["field"])
                else:
                    values[column["id"]] = None
            all_values[test.id] = values
        kinds = {}
        for column in columns:
            kinds[column["id"]] = column["kind"]
        for row in stored:
            if row.test_id in all_values and row.column_id in kinds:
                all_values[row.test_id][row.column_id] = _stored_value(
                    row.value, kinds[row.column_id])
        return all_values
    finally:
        db.close()


def get_info_values(test_id: int) -> dict:
    """One test's information: {column id: value or None}. Empty when the
    test does not exist."""
    all_values = get_all_info_values()
    if test_id in all_values:
        return all_values[test_id]
    return {}


def _set_test_sample(db, test, sample_name) -> None:
    """Give a test its sample, and with it the sample's material."""
    if sample_name is not None:
        sample = db.query(Sample).filter(Sample.name == sample_name).first()
        if sample is not None:
            test.material = sample.material
    elif test.sample is not None:
        test.material = None
    test.sample = sample_name


def save_info_values(test_id: int, values: dict) -> bool:
    """Store a test's information. `values` is {column id: value or None};
    columns not in it are left as they are. Returns whether the test was
    found."""
    columns = list_info_columns()
    db = SessionLocal()
    try:
        test = db.query(Test).filter(Test.id == test_id).first()
        if test is None:
            return False
        for column in columns:
            if column["id"] not in values:
                continue
            value = values[column["id"]]
            if column["field"] == "sample":
                _set_test_sample(db, test, value)
                continue
            if column["field"] is not None:
                setattr(test, column["field"], value)
                continue
            (db.query(InfoValue)
             .filter(InfoValue.test_id == test_id, InfoValue.column_id == column["id"])
             .delete())
            if value is not None:
                db.add(InfoValue(test_id=test_id, column_id=column["id"], value=str(value)))
        db.commit()
        return True
    finally:
        db.close()


# The boxes of the Materials tab: (Material attribute, name, unit, kind).
# To add a property, add a Column to Material and a line here; create_tables
# adds the column to the database at the next start.
MATERIAL_FIELDS = [
    ("name", "Name", "", "text"),
    ("density", "Bulk density", "kg/m³", "number"),
    ("hardness", "Hardness", "", "number"),
    ("hardness_scale", "Hardness scale", "", "text"),
    ("elastic_modulus", "Elastic modulus", "GPa", "number"),
    ("poisson_ratio", "Poisson's ratio", "", "number"),
    ("thermal_conductivity", "Thermal conductivity", "W/(m·K)", "number"),
    ("specific_heat", "Specific heat", "J/(kg·K)", "number"),
    ("contact_angle", "Water contact angle", "°", "number"),
    ("note", "Note", "", "text"),
]

# The boxes of the Samples tab, the same way.
SAMPLE_FIELDS = [
    ("name", "Name", "", "text"),
    ("material", "Material", "", "text"),
    ("surface_treatment", "Surface treatment", "", "text"),
    ("chamfer", "Chamfer", "", "text"),
    ("ra", "Ra", "µm", "number"),
    ("rz", "Rz", "µm", "number"),
    ("rq", "Rq", "µm", "number"),
    ("rsk", "Rsk", "", "number"),
    ("rku", "Rku", "", "number"),
    ("note", "Note", "", "text"),
]

SAMPLE_CHOICES = {"chamfer": ["yes", "no"]}


def list_materials() -> list[dict]:
    """Every material, sorted by name: {"id", "n_tests", and one key per
    attribute of MATERIAL_FIELDS}. n_tests is how many tests use it."""
    db = SessionLocal()
    try:
        n_tests = {}
        for row in db.query(Test.material, func.count(Test.id)).group_by(Test.material).all():
            n_tests[row[0]] = row[1]
        materials = []
        for r in db.query(Material).all():
            material = {"id": r.id, "n_tests": n_tests.get(r.name, 0)}
            for field in MATERIAL_FIELDS:
                material[field[0]] = getattr(r, field[0])
            materials.append(material)
    finally:
        db.close()
    materials.sort(key=_name_for_sorting)
    return materials


def _name_for_sorting(item: dict) -> str:
    return item["name"].lower()


def _clean_name(db, model, item_id, name) -> str:
    """The name to store for a Material or Sample (`model`). Raises
    ValueError when it is empty or another one has it already. `item_id` is
    None for a new one."""
    if name is None or name.strip() == "":
        raise ValueError("the name is empty")
    name = name.strip()
    for r in db.query(model).all():
        if r.id != item_id and r.name.lower() == name.lower():
            raise ValueError(f"the name {r.name} is already used")
    return name


def add_material(values: dict) -> str:
    """Store a new material. `values` is {attribute: value or None}. Returns
    its name. Raises ValueError for an empty or taken name."""
    db = SessionLocal()
    try:
        material = Material()
        material.name = _clean_name(db, Material, None, values.get("name"))
        for field in MATERIAL_FIELDS:
            if field[0] != "name":
                setattr(material, field[0], values.get(field[0]))
        db.add(material)
        db.commit()
        return material.name
    finally:
        db.close()


def update_material(material_id: int, values: dict) -> str:
    """Store a material's new values. A new name also goes onto the samples
    and tests that use it. Returns its name. Raises ValueError for an empty
    or taken name."""
    db = SessionLocal()
    try:
        material = db.query(Material).filter(Material.id == material_id).first()
        if material is None:
            raise ValueError("that material no longer exists")
        new_name = _clean_name(db, Material, material_id, values.get("name"))
        (db.query(Test).filter(Test.material == material.name)
         .update({Test.material: new_name}))
        (db.query(Sample).filter(Sample.material == material.name)
         .update({Sample.material: new_name}))
        material.name = new_name
        for field in MATERIAL_FIELDS:
            if field[0] != "name":
                setattr(material, field[0], values.get(field[0]))
        db.commit()
        return new_name
    finally:
        db.close()


def delete_material(material_id: int) -> str:
    """Delete a material. Returns its name. Raises ValueError when samples
    or tests still use it, because they would lose their material."""
    db = SessionLocal()
    try:
        material = db.query(Material).filter(Material.id == material_id).first()
        if material is None:
            raise ValueError("that material no longer exists")
        n_tests = db.query(Test).filter(Test.material == material.name).count()
        if n_tests > 0:
            raise ValueError(
                f"{material.name} is used on {n_tests} test(s). "
                "Choose another material on those tests first"
            )
        n_samples = db.query(Sample).filter(Sample.material == material.name).count()
        if n_samples > 0:
            raise ValueError(
                f"{material.name} is used on {n_samples} sample(s). "
                "Choose another material on those samples first"
            )
        name = material.name
        db.delete(material)
        db.commit()
        return name
    finally:
        db.close()


def list_samples() -> list[dict]:
    """Every sample, sorted by name: {"id", "n_tests", and one key per
    attribute of SAMPLE_FIELDS}. n_tests is how many tests use it."""
    db = SessionLocal()
    try:
        n_tests = {}
        for row in db.query(Test.sample, func.count(Test.id)).group_by(Test.sample).all():
            n_tests[row[0]] = row[1]
        samples = []
        for r in db.query(Sample).all():
            sample = {"id": r.id, "n_tests": n_tests.get(r.name, 0)}
            for field in SAMPLE_FIELDS:
                sample[field[0]] = getattr(r, field[0])
            samples.append(sample)
    finally:
        db.close()
    samples.sort(key=_name_for_sorting)
    return samples


def add_sample(values: dict) -> str:
    """Store a new sample. `values` is {attribute: value or None}. Returns
    its name. Raises ValueError for an empty or taken name."""
    db = SessionLocal()
    try:
        sample = Sample()
        sample.name = _clean_name(db, Sample, None, values.get("name"))
        for field in SAMPLE_FIELDS:
            if field[0] != "name":
                setattr(sample, field[0], values.get(field[0]))
        db.add(sample)
        db.commit()
        return sample.name
    finally:
        db.close()


def update_sample(sample_id: int, values: dict) -> str:
    """Store a sample's new values. Its name and material also go onto the
    tests that use it. Returns its name. Raises ValueError for an empty or
    taken name."""
    db = SessionLocal()
    try:
        sample = db.query(Sample).filter(Sample.id == sample_id).first()
        if sample is None:
            raise ValueError("that sample no longer exists")
        new_name = _clean_name(db, Sample, sample_id, values.get("name"))
        (db.query(Test).filter(Test.sample == sample.name)
         .update({Test.sample: new_name, Test.material: values.get("material")}))
        sample.name = new_name
        for field in SAMPLE_FIELDS:
            if field[0] != "name":
                setattr(sample, field[0], values.get(field[0]))
        db.commit()
        return new_name
    finally:
        db.close()


def delete_sample(sample_id: int) -> str:
    """Delete a sample. Returns its name. Raises ValueError when tests still
    use it, because they would lose their sample."""
    db = SessionLocal()
    try:
        sample = db.query(Sample).filter(Sample.id == sample_id).first()
        if sample is None:
            raise ValueError("that sample no longer exists")
        n_tests = db.query(Test).filter(Test.sample == sample.name).count()
        if n_tests > 0:
            raise ValueError(
                f"{sample.name} is used on {n_tests} test(s). "
                "Choose another sample on those tests first"
            )
        name = sample.name
        db.delete(sample)
        db.commit()
        return name
    finally:
        db.close()


def get_cycles(test_id: int) -> list[dict]:
    """Per-cycle rows for one test, ordered by cycle_index."""
    db = SessionLocal()
    try:
        rows = (
            db.query(PerCycle)
            .filter(PerCycle.test_id == test_id)
            .order_by(PerCycle.cycle_index)
            .all()
        )
        out = []
        for r in rows:
            out.append({
                "cycle_index": r.cycle_index,
                "static_cof_time": r.static_cof_time,
                "static_cof": r.static_cof,
                "dynamic_cof_time": r.dynamic_cof_time,
                "dynamic_cof": r.dynamic_cof,
                "dynamic_sd": r.dynamic_sd,
                "dynamic_n": r.dynamic_n,
                "dynamic_sigma": r.dynamic_sigma,
                "dynamic_variance": r.dynamic_variance,
                "start_dynamic_time": r.start_dynamic_time,
                "start_dynamic_cof": r.start_dynamic_cof,
                "end_dynamic_time": r.end_dynamic_time,
                "end_dynamic_cof": r.end_dynamic_cof,
            })
        return out
    finally:
        db.close()


def get_minima(test_id: int) -> list[dict]:
    """Zero-crossing rows for one test, ordered by crossing_index."""
    db = SessionLocal()
    try:
        rows = (
            db.query(Minima)
            .filter(Minima.test_id == test_id)
            .order_by(Minima.crossing_index)
            .all()
        )
        out = []
        for r in rows:
            out.append({
                "crossing_index": r.crossing_index,
                "minus_min_time": r.minus_min_time,
                "minus_min_cof": r.minus_min_cof,
                "plus_min_time": r.plus_min_time,
                "plus_min_cof": r.plus_min_cof,
                "min_time": r.min_time,
                "min_cof": r.min_cof,
            })
        return out
    finally:
        db.close()


def count_raw_samples(test_id: int) -> int:
    """How many raw samples are saved for a test - a cheap count, without
    fetching the (possibly 100,000+ row) table itself."""
    db = SessionLocal()
    try:
        return db.query(func.count(RawSample.id)).filter(RawSample.test_id == test_id).scalar()
    finally:
        db.close()


def count_cycles(test_id: int) -> int:
    """How many evaluated cycles are saved for a test - a cheap count,
    without fetching the per-cycle table itself."""
    db = SessionLocal()
    try:
        return db.query(func.count(PerCycle.id)).filter(PerCycle.test_id == test_id).scalar()
    finally:
        db.close()


def get_full_raw_table(test_id: int) -> pd.DataFrame:
    """Per-sample table for a saved test: Time, CoF, and (if filtering was
    used) Filtered CoF - one row per raw sample. Same shape as the live
    Results page's raw table (results_table.build_raw_table)."""
    db = SessionLocal()
    try:
        raw = (
            db.query(RawSample).filter(RawSample.test_id == test_id)
            .order_by(RawSample.row_index).all()
        )
    finally:
        db.close()

    times = []
    cofs = []
    filtered_cofs = []
    has_filtered_cof = False
    for r in raw:
        times.append(r.time)
        cofs.append(r.cof)
        filtered_cofs.append(r.filtered_cof)
        if r.filtered_cof is not None:
            has_filtered_cof = True

    cols = {"Time [s]": times, "CoF": cofs}
    if has_filtered_cof:
        cols["Filtered CoF"] = filtered_cofs
    return pd.DataFrame(cols)


def get_full_eval_table(test_id: int) -> pd.DataFrame:
    """Per-cycle/per-step evaluation table for a saved test - one row per
    cycle/step/zero-crossing, padded only up to each other's row count (not
    to the raw sample count). Same shape as the live Results page's
    evaluation table (results_table.build_eval_table)."""
    import numpy as np

    db = SessionLocal()
    try:
        cycles = (
            db.query(PerCycle).filter(PerCycle.test_id == test_id)
            .order_by(PerCycle.cycle_index).all()
        )
        results = db.query(Result).filter(Result.test_id == test_id).all()
        mins = (
            db.query(Minima).filter(Minima.test_id == test_id)
            .order_by(Minima.crossing_index).all()
        )
    finally:
        db.close()

    n = max(len(cycles), len(results), len(mins))

    def _pad(values):
        return list(values) + [np.nan] * (n - len(values))

    def _column(collection, attribute_name):
        """Pull one attribute out of every row in `collection` into a plain
        list, then pad it with NaN so every column ends up the same length."""
        values = []
        for row in collection:
            values.append(getattr(row, attribute_name))
        return _pad(values)

    cols = {}
    cols["Static CoF time [s]"] = _column(cycles, "static_cof_time")
    cols["Static CoF"] = _column(cycles, "static_cof")
    cols["Dynamic CoF time [s]"] = _column(cycles, "dynamic_cof_time")
    cols["Dynamic CoF"] = _column(cycles, "dynamic_cof")
    cols["Dynamic std dev"] = _column(cycles, "dynamic_sd")
    cols["Dynamic N"] = _column(cycles, "dynamic_n")
    cols["Dynamic CoF sum"] = _column(cycles, "dynamic_sigma")
    cols["Dynamic CoF variance"] = _column(cycles, "dynamic_variance")
    cols["Time range [s]"] = _column(results, "time_range")
    cols["Static mean CoF"] = _column(results, "static_mean_cof")
    cols["Static std dev"] = _column(results, "static_sd")
    cols["Static N"] = _column(results, "static_n")
    cols["Static CoF sum"] = _column(results, "static_sum")
    cols["Static CoF variance"] = _column(results, "static_variance")
    cols["Dynamic mean CoF"] = _column(results, "dynamic_mean_cof")
    cols["Dynamic mean std dev"] = _column(results, "dynamic_sd")
    cols["Dynamic mean N"] = _column(results, "dynamic_n")
    cols["Dynamic CoF avg×N"] = _column(results, "dynamic_sum")
    cols["Dynamic CoF var (step)"] = _column(results, "dynamic_variance")
    cols["Note"] = _column(results, "note")
    cols["-Min time [s]"] = _column(mins, "minus_min_time")
    cols["-Min CoF"] = _column(mins, "minus_min_cof")
    cols["+Min time [s]"] = _column(mins, "plus_min_time")
    cols["+Min CoF"] = _column(mins, "plus_min_cof")
    cols["Min time [s]"] = _column(mins, "min_time")
    cols["CoF minima"] = _column(mins, "min_cof")
    cols["Dynamic start time [s]"] = _column(cycles, "start_dynamic_time")
    cols["Dynamic start CoF"] = _column(cycles, "start_dynamic_cof")
    cols["Dynamic end time [s]"] = _column(cycles, "end_dynamic_time")
    cols["Dynamic end CoF"] = _column(cycles, "end_dynamic_cof")

    return pd.DataFrame(cols)


def delete_test(test_id: int) -> bool:
    """Delete a Test (cascades to its Result/PerCycle rows). Returns whether found."""
    db = SessionLocal()
    try:
        test = db.query(Test).filter(Test.id == test_id).first()
        if test is None:
            return False
        db.delete(test)
        db.commit()
        return True
    finally:
        db.close()


# ── Review ──────────────────────────────────────────────────────────────────
# The Review tab gives each person the next test whose "CoF reviewed" (or
# "Parameters reviewed") is not "yes" yet. While a person has a test open,
# it is "claimed" under their name, so somebody reviewing at the same time
# gets a different test. A claim older than REVIEW_CLAIM_MINUTES counts as
# given up (the person closed the app without finishing).

REVIEW_CLAIM_MINUTES = 30


def _review_columns(kind):
    """The tests-table column names for one kind of review, "cof" or
    "params". Never built from what a user typed."""
    if kind != "cof" and kind != "params":
        raise ValueError(f"unknown review kind: {kind}")
    return {
        "reviewed": kind + "_reviewed",
        "by": kind + "_reviewed_by",
        "at": kind + "_reviewed_at",
        "claim_by": kind + "_claim_by",
        "claim_at": kind + "_claim_at",
        "skipped_at": kind + "_skipped_at",
    }


def _time_text(minutes_ago=0):
    """Now (or `minutes_ago` minutes before now) as "YYYY-MM-DD HH:MM:SS".
    Text in this form sorts in time order, so it can be compared in SQL."""
    from datetime import timedelta
    moment = datetime.now() - timedelta(minutes=minutes_ago)
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def review_progress(kind):
    """How far the review has got: {"total": tests, "reviewed": tests
    answered "yes", "skipped": tests not answered "yes" that wait at the end
    of the queue because they were skipped, "being_reviewed": [(name, file
    name), ...] of the tests someone has open right now}."""
    c = _review_columns(kind)
    with engine.connect() as conn:
        total = conn.execute(text("SELECT COUNT(*) FROM tests")).scalar()
        reviewed = conn.execute(text(
            f"SELECT COUNT(*) FROM tests WHERE {c['reviewed']} = 'yes'"
        )).scalar()
        skipped = conn.execute(text(
            f"SELECT COUNT(*) FROM tests WHERE {c['skipped_at']} IS NOT NULL "
            f"AND ({c['reviewed']} IS NULL OR {c['reviewed']} != 'yes')"
        )).scalar()
        rows = conn.execute(text(
            f"SELECT {c['claim_by']}, file_name FROM tests "
            f"WHERE {c['claim_by']} IS NOT NULL AND {c['claim_at']} >= :expired "
            f"ORDER BY {c['claim_by']}, file_name"
        ), {"expired": _time_text(REVIEW_CLAIM_MINUTES)}).fetchall()
    being_reviewed = []
    for row in rows:
        being_reviewed.append((row[0], row[1]))
    return {"total": total, "reviewed": reviewed, "skipped": skipped,
            "being_reviewed": being_reviewed}


def claim_next_for_review(kind, reviewer, skipped_ids):
    """Give `reviewer` the next test to review: the first one (by file
    name) that is not answered "yes", that nobody else has open, and that
    is not in `skipped_ids` (the tests this person skipped). The tests
    anybody skipped come last, the longest-skipped first (see
    skip_for_review). The test this person had open before is let go
    first. Returns {"test_id", "file_name"}, or None when there is nothing
    left.

    Done in one write to the database, so two people clicking at the same
    moment can never get the same test: SQLite lets only one write happen
    at a time, and the second one then sees the first one's claim."""
    c = _review_columns(kind)
    skipped_sql = ""
    if len(skipped_ids) > 0:
        numbers = []
        for test_id in skipped_ids:
            numbers.append(str(int(test_id)))
        skipped_sql = " AND id NOT IN (" + ",".join(numbers) + ")"
    with engine.begin() as conn:
        conn.execute(text(
            f"UPDATE tests SET {c['claim_by']} = NULL, {c['claim_at']} = NULL "
            f"WHERE {c['claim_by']} = :name"
        ), {"name": reviewer})
        conn.execute(text(
            f"UPDATE tests SET {c['claim_by']} = :name, {c['claim_at']} = :now "
            f"WHERE id = (SELECT id FROM tests "
            f"WHERE ({c['reviewed']} IS NULL OR {c['reviewed']} != 'yes') "
            f"AND ({c['claim_by']} IS NULL OR {c['claim_at']} < :expired)"
            # Not skipped first (0 before 1), then by when it was skipped
            f"{skipped_sql} ORDER BY ({c['skipped_at']} IS NOT NULL), {c['skipped_at']}, file_name LIMIT 1)"
        ), {"name": reviewer, "now": _time_text(), "expired": _time_text(REVIEW_CLAIM_MINUTES)})
        row = conn.execute(text(
            f"SELECT id, file_name FROM tests WHERE {c['claim_by']} = :name"
        ), {"name": reviewer}).first()
    if row is None:
        return None
    return {"test_id": row[0], "file_name": row[1]}


def skip_for_review(test_id, kind):
    """A test was skipped: it goes to the end of the review queue, for
    everyone, and stays there (also after the app is closed). Skipped again
    later, it goes to the end again."""
    c = _review_columns(kind)
    with engine.begin() as conn:
        conn.execute(text(
            f"UPDATE tests SET {c['skipped_at']} = :now WHERE id = :id"
        ), {"now": _time_text(), "id": int(test_id)})


def release_review_claim(kind, reviewer):
    """`reviewer` stops reviewing: the test they had open is free again."""
    c = _review_columns(kind)
    with engine.begin() as conn:
        conn.execute(text(
            f"UPDATE tests SET {c['claim_by']} = NULL, {c['claim_at']} = NULL "
            f"WHERE {c['claim_by']} = :name"
        ), {"name": reviewer})


def mark_reviewed(test_id, kind, reviewer, answer):
    """Store the answer ("yes" or "no") for one test, with who gave it and
    when, and let the test go."""
    c = _review_columns(kind)
    with engine.begin() as conn:
        conn.execute(text(
            f"UPDATE tests SET {c['reviewed']} = :answer, {c['by']} = :name, {c['at']} = :now, "
            f"{c['claim_by']} = NULL, {c['claim_at']} = NULL WHERE id = :id"
        ), {"answer": answer, "name": reviewer, "now": _time_text(), "id": int(test_id)})


# Kept when a test is saved again (it is deleted and saved new), so the
# names of who reviewed it, a skipped test's place at the end of the review
# queue, and who has it open right now are not lost. The yes/no answers
# themselves are information columns and are kept by the save form.
_REVIEW_MARK_COLUMNS = ["cof_reviewed_by", "cof_reviewed_at", "params_reviewed_by", "params_reviewed_at",
                        "cof_skipped_at", "params_skipped_at",
                        "cof_claim_by", "cof_claim_at", "params_claim_by", "params_claim_at"]


# The answer "Experimental steps" of the CoF review, as stored.
STEPS_ALL_CORRECT = "all correct"
STEPS_UNCERTAIN = "uncertain: "


def step_label(start, end):
    """How a step is named in the answer, e.g. "102-105 s"."""
    return pulse_step_label(start, end)


def _step_start(label):
    """The start time of a step name like "102-105 s" (for sorting)."""
    try:
        return float(str(label).split("-")[0])
    except ValueError:
        return 0.0


def experimental_steps_text(uncertain_labels):
    """The stored answer: "all correct" when no step is uncertain, else
    "uncertain: 102-105 s, 105-108 s" (in time order)."""
    if len(uncertain_labels) == 0:
        return STEPS_ALL_CORRECT
    return STEPS_UNCERTAIN + ", ".join(sorted(uncertain_labels, key=_step_start))


def read_experimental_steps(text_value):
    """A stored answer read back: ("all", []), ("some", [step labels]) or
    (None, []) when it is not answered (or typed in some other way)."""
    if text_value is None:
        return None, []
    text_value = str(text_value).strip()
    if text_value == STEPS_ALL_CORRECT:
        return "all", []
    if not text_value.startswith(STEPS_UNCERTAIN.strip()):
        return None, []
    labels = []
    for part in text_value[len(STEPS_UNCERTAIN.strip()):].split(","):
        if part.strip() != "":
            labels.append(part.strip())
    return "some", labels


def get_uncertain_steps(test_id):
    """The steps marked experimentally uncertain for a test (a list of
    names like "60-80 s"; [] when none)."""
    _answer, labels = read_experimental_steps(get_experimental_steps(test_id))
    return labels


def get_experimental_steps(test_id):
    """The test's stored answer "Experimental steps", None when not answered."""
    db = SessionLocal()
    try:
        test = db.query(Test).filter(Test.id == test_id).first()
        if test is None:
            return None
        return test.experimental_steps
    finally:
        db.close()


def set_experimental_steps(test_id, text_value):
    """Store the answer "Experimental steps" of one test."""
    db = SessionLocal()
    try:
        test = db.query(Test).filter(Test.id == test_id).first()
        if test is not None:
            test.experimental_steps = text_value
            db.commit()
    finally:
        db.close()


def get_review_marks(test_id):
    """Who reviewed this test and when: {column: value}."""
    db = SessionLocal()
    try:
        test = db.query(Test).filter(Test.id == test_id).first()
        marks = {}
        if test is not None:
            for column in _REVIEW_MARK_COLUMNS:
                marks[column] = getattr(test, column)
        return marks
    finally:
        db.close()


def set_review_marks(test_id, marks):
    """Put back what get_review_marks gave, on the test saved again."""
    db = SessionLocal()
    try:
        test = db.query(Test).filter(Test.id == test_id).first()
        if test is not None:
            for column in marks:
                setattr(test, column, marks[column])
            db.commit()
    finally:
        db.close()


def review_marks_for(test_id, values, reviewer):
    """Who gets the answers "CoF reviewed" / "Parameters reviewed" when a
    form is saved on a test. `values` is the form, {column id: value};
    `test_id` is the test as it is now (None for a new one); `reviewer` is
    the typed name, "" when there is none.

    Returns (marks, missing). `marks` goes to set_review_marks after saving:
    a new or changed answer gets `reviewer` and the time now, an answer that
    was already there keeps its name, an emptied one loses it. `missing`
    lists the answers that need a name but have none - then nothing should
    be saved."""
    marks = {}
    old_answers = {"cof_reviewed": None, "params_reviewed": None}
    if test_id is not None:
        marks = get_review_marks(test_id)
        db = SessionLocal()
        try:
            test = db.query(Test).filter(Test.id == test_id).first()
            if test is not None:
                old_answers["cof_reviewed"] = test.cof_reviewed
                old_answers["params_reviewed"] = test.params_reviewed
        finally:
            db.close()

    missing = []
    for column in list_info_columns():
        field = column["field"]
        if field not in old_answers or column["id"] not in values:
            continue
        answer = values[column["id"]]
        name_column = field + "_by"
        time_column = field + "_at"
        if answer is None:
            marks[name_column] = None
            marks[time_column] = None
        elif answer == old_answers[field] and marks.get(name_column):
            continue    # the same answer as before: it keeps its name
        elif reviewer == "":
            missing.append(column["name"])
        else:
            marks[name_column] = reviewer
            marks[time_column] = _time_text()
    return marks, missing


# ── Load correction ─────────────────────────────────────────────────────────
# The "Load correction" box of the Raw Data card is text: "" means no
# correction, a number N gives CoF = friction / (Belastung - N). (A typed
# "0" has a special meaning there: the raw friction force, not a CoF.) On a
# saved test the value is a number, 0 for "no correction".

def load_correction_from_text(text_value):
    """The box's text as the number stored with the test: 0 for "" (no
    correction), None when it is not a number."""
    if text_value is None:
        return 0.0
    text_value = str(text_value).strip().replace(",", ".")
    if text_value == "":
        return 0.0
    try:
        return float(text_value)
    except ValueError:
        return None


def load_correction_to_text(value):
    """A stored load correction as the box's text: "" for 0 (no
    correction, so a real CoF and not the raw force), else the number."""
    if value is None or value == 0:
        return ""
    return str(value)
