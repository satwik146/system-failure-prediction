#!/usr/bin/env python3
"""Offline trainer for the failure forecaster (PCA health index + LSTM).

This is the heavy half of `hwsentry.forecast`: it turns logged telemetry into
the bundle the live predictor loads. It is deliberately a separate script --
training needs TensorFlow and minutes of CPU, neither of which belongs in the
dashboard's poll loop.

The pipeline mirrors the reference log-analysis notebook, fed by *this machine's
own* logged history instead of a pre-collected CSV:

  1. Read the append-only feature-vector log written by monitoring.py. Keep the
     longest contiguous run of a single schema_version (a sensor appearing or
     vanishing changes the vector width, and PCA needs a fixed width).
  2. Fit PCA(1) on that matrix -> one health-index scalar per poll (the repo's
     `series = df.x`).
  3. MinMaxScaler to [-1, 1], then a moving window of 50 timesteps: window ->
     next value (the repo's supervised frame).
  4. 75/25 train/test split, in time order (no shuffling a time series).
  5. Build and fit the repo's LSTM -- LSTM(50, return_sequences) -> Dropout(0.5)
     -> LSTM(256) -> Dropout(0.5) -> Dense(1) linear, mse/adam, batch 20,
     epochs 50, val_split 0.1 -- ported to modern tf.keras.
  6. Report real train/test MSE on the held-out tail, then pickle the bundle
     (PCA + scaler + serialized .keras model + schema_version) to models/.

Nothing here fabricates data: if the log is too short to build a window plus a
test tail, it says so and exits without writing a bundle.
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import os
import pickle
import sys

import numpy as np

# Reuse the exact constants the live predictor expects, so a bundle can never be
# trained with one window size and scored with another.
from hwsentry.forecast import BUNDLE_NAME, MODEL_DIR, WINDOW

log = logging.getLogger("train_forecaster")

# Repo hyperparameters (mac_1.ipynb). Kept as named constants so the port from
# Keras 1.x is auditable against the source notebook.
LSTM_1_UNITS = 50
LSTM_2_UNITS = 256
DROPOUT = 0.5
EPOCHS = 50
BATCH_SIZE = 20
VAL_SPLIT = 0.1
TEST_FRACTION = 0.25

# Need a full window, at least a handful of training windows, and a non-empty
# test tail. Below this the "held-out MSE" would be theatre.
MIN_ROWS = WINDOW + 40


# --------------------------------------------------------------------------
# Data loading
# --------------------------------------------------------------------------


def load_history(path: str, want_schema: int | None = None) -> tuple[np.ndarray, int]:
    """Read the vector log; return (matrix, schema_version) for one schema run.

    By default the run trained on is the one belonging to the *most recent*
    schema in the log -- the sensor set the dashboard is producing right now.
    That matters after a sensor set changes (e.g. chassis coming online grows
    the vector width): the newest run is small at first, but training the older,
    longer run would model hardware the live app no longer emits, and the live
    predictor would then reject the bundle on a schema mismatch. `want_schema`
    forces a specific schema instead. Raises ValueError with a plain reason on
    any shortfall.
    """
    if not os.path.exists(path):
        raise ValueError(
            f"no history log at {path}. Run monitoring.py for a while first "
            f"(each poll appends one row); see --help."
        )

    # Group rows by schema_version, preserving order. Rows are: ts, schema, v0..
    runs: list[tuple[int, list[list[float]]]] = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            parts = line.split(",")
            if len(parts) < 3:
                continue
            try:
                schema = int(float(parts[1]))
                vec = [float(x) for x in parts[2:]]
            except ValueError:
                continue  # header or malformed row
            if runs and runs[-1][0] == schema and len(runs[-1][1][0]) == len(vec):
                runs[-1][1].append(vec)
            else:
                runs.append((schema, [vec]))

    if not runs:
        raise ValueError(f"{path} has no usable vector rows yet")

    # Merge all rows sharing a schema (a schema can recur if the sensor set
    # flickered), so "rows for schema N" counts every N row, not one run of them.
    by_schema: dict[int, list[list[float]]] = {}
    order: list[int] = []  # schema ids in first-seen order; last element = newest
    for sch, rows in runs:
        if sch not in by_schema:
            by_schema[sch] = []
            order.append(sch)
        by_schema[sch].extend(rows)

    if want_schema is not None:
        if want_schema not in by_schema:
            raise ValueError(
                f"no rows for schema {want_schema} in {path}; present: "
                f"{', '.join(f'{s}({len(by_schema[s])})' for s in order)}"
            )
        schema = want_schema
    else:
        schema = order[-1]  # most recent schema the log saw
    rows = by_schema[schema]
    matrix = np.asarray(rows, dtype=np.float64)
    log.info(
        "history: %d rows across %d schema(s) %s; training schema %d with %d rows, "
        "width %d", sum(len(r) for r in by_schema.values()), len(by_schema),
        ", ".join(f"{s}({len(by_schema[s])})" for s in order), schema,
        matrix.shape[0], matrix.shape[1],
    )
    if matrix.shape[0] < MIN_ROWS:
        raise ValueError(
            f"only {matrix.shape[0]} rows for schema {schema}; need >= {MIN_ROWS} "
            f"(window {WINDOW} + a test tail). Keep logging and retry."
        )
    return matrix, schema


def load_schema_keys(history_path: str, schema: int) -> list[str] | None:
    """Return the ordered column keys for `schema` from the schema.json sidecar.

    monitoring.py writes `%LOCALAPPDATA%\\hwsentry\\schema.json` mapping each
    schema_version to its ordered sensor keys. Storing those keys in the bundle
    lets the live predictor realign a permuted cold-boot vector by identity
    instead of trusting column position. Absent/malformed sidecar -> None, and
    the bundle simply omits schema_keys (predictor falls back to positional).
    """
    path = os.path.join(os.path.dirname(history_path), "schema.json")
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            mapping = json.load(fh)
    except Exception as exc:  # noqa: BLE001
        log.warning("could not read schema.json (%s); bundle omits schema_keys", exc)
        return None
    keys = mapping.get(str(schema))
    if isinstance(keys, list) and all(isinstance(k, str) for k in keys):
        return keys
    log.warning("schema.json has no key list for schema %d; bundle omits schema_keys", schema)
    return None


def health_index(matrix: np.ndarray):
    """PCA(1) over the vector matrix -> (index series, fitted PCA)."""
    from sklearn.decomposition import PCA

    pca = PCA(n_components=1)
    series = pca.fit_transform(matrix)[:, 0]
    ev = float(pca.explained_variance_ratio_[0])
    log.info("PCA(1): first component explains %.1f%% of variance", ev * 100.0)
    return series, pca


def scale_series(series: np.ndarray):
    """MinMaxScaler to [-1, 1] -> (scaled series, fitted scaler)."""
    from sklearn.preprocessing import MinMaxScaler

    scaler = MinMaxScaler(feature_range=(-1, 1))
    scaled = scaler.fit_transform(series.reshape(-1, 1))[:, 0]
    return scaled, scaler


def make_windows(scaled: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Sliding window of WINDOW values -> the next value (repo's supervised frame)."""
    xs, ys = [], []
    for i in range(len(scaled) - WINDOW):
        xs.append(scaled[i : i + WINDOW])
        ys.append(scaled[i + WINDOW])
    x = np.asarray(xs, dtype=np.float32).reshape(-1, WINDOW, 1)
    y = np.asarray(ys, dtype=np.float32)
    return x, y


# --------------------------------------------------------------------------
# Model (repo's architecture, ported to modern tf.keras)
# --------------------------------------------------------------------------


def build_lstm():
    """The reference two-layer LSTM, in modern tf.keras.

    Keras 1.x -> current port: `output_dim=` becomes the positional `units`,
    `Input(shape=...)` replaces the implicit first-layer input_shape, and
    `nb_epoch`/`batch_size` move to the `fit` call. Architecture and dropout are
    unchanged from the source notebook."""
    from tensorflow import keras
    from tensorflow.keras import layers

    model = keras.Sequential(
        [
            keras.Input(shape=(WINDOW, 1)),
            layers.LSTM(LSTM_1_UNITS, return_sequences=True),
            layers.Dropout(DROPOUT),
            layers.LSTM(LSTM_2_UNITS),
            layers.Dropout(DROPOUT),
            layers.Dense(1, activation="linear"),
        ]
    )
    model.compile(loss="mse", optimizer="adam")
    return model


def serialize_model(model) -> bytes:
    """Save the Keras model to an in-memory .keras archive so the whole bundle is
    one pickle. Mirrors how the predictor deserializes it."""
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".keras", delete=False) as fh:
        tmp = fh.name
    try:
        model.save(tmp)
        with open(tmp, "rb") as fh:
            return fh.read()
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


# --------------------------------------------------------------------------
# Driver
# --------------------------------------------------------------------------


def train(history_path: str, out_dir: str, epochs: int, want_schema: int | None = None) -> int:
    matrix, schema = load_history(history_path, want_schema)

    series, pca = health_index(matrix)
    scaled, scaler = scale_series(series)

    x, y = make_windows(scaled)
    if len(x) < 10:
        log.error("only %d windows after framing; keep logging and retry", len(x))
        return 2

    # Time-ordered split: the test set is the most recent tail, never shuffled.
    split = int(len(x) * (1.0 - TEST_FRACTION))
    x_train, x_test = x[:split], x[split:]
    y_train, y_test = y[:split], y[split:]
    log.info("windows: %d train, %d test (window=%d)", len(x_train), len(x_test), WINDOW)

    try:
        model = build_lstm()
    except Exception as exc:  # noqa: BLE001
        log.error(
            "TensorFlow unavailable (%s). Install it (`pip install tensorflow`) "
            "to train the forecaster; the dashboard runs without it.", exc,
        )
        return 3

    log.info("training LSTM: %d epochs, batch %d, val_split %.2f ...",
             epochs, BATCH_SIZE, VAL_SPLIT)
    model.fit(
        x_train, y_train,
        epochs=epochs, batch_size=BATCH_SIZE,
        validation_split=VAL_SPLIT, verbose=2,
    )

    train_mse = float(model.evaluate(x_train, y_train, verbose=0))
    test_mse = float(model.evaluate(x_test, y_test, verbose=0)) if len(x_test) else float("nan")
    log.info("held-out MSE: train %.5f  test %.5f (scaled [-1,1] units)",
             train_mse, test_mse)

    bundle = {
        "pca": pca,
        "scaler": scaler,
        "lstm_keras": serialize_model(model),
        "schema_version": schema,
        "schema_keys": load_schema_keys(history_path, schema),
        "window": WINDOW,
        "train_mse": train_mse,
        "test_mse": test_mse,
    }
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, BUNDLE_NAME)
    with open(out_path, "wb") as fh:
        pickle.dump(bundle, fh)
    log.info("wrote bundle -> %s (schema %d)", out_path, schema)
    print(
        f"\nForecaster trained. schema={schema}  test_mse={test_mse:.5f}\n"
        f"Restart the dashboard/monitor to load it; the Failure Forecast card\n"
        f"will switch from 'learning' to live forecasts once {WINDOW} polls arrive."
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        epilog=(
            "Cold start: the LSTM needs logged history. At the 15s poll cadence "
            f"you need >= {MIN_ROWS} rows (~{MIN_ROWS * 15 // 60} min of running "
            "monitoring.py or the dashboard) before this can train. More history "
            "gives a better forecaster. Until then the predictor honestly shows "
            "'collecting'/'learning' and the trend-ETA still works from minute one."
        ),
    )
    parser.add_argument(
        "--history", default=None,
        help=f"feature-vector log path (default: HW_VECTOR_LOG or {os.path.join(MODEL_DIR, 'history.csv')})",
    )
    parser.add_argument(
        "--out", default=MODEL_DIR,
        help=f"bundle output dir (default: {MODEL_DIR})",
    )
    parser.add_argument("--epochs", type=int, default=EPOCHS)
    parser.add_argument(
        "--schema", type=int, default=None,
        help="train on this schema_version's rows (default: the newest schema in "
             "the log -- the sensor set the dashboard currently emits)",
    )
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )

    history = args.history or os.environ.get(
        "HW_VECTOR_LOG", os.path.join(MODEL_DIR, "history.csv")
    )
    try:
        return train(history, args.out, args.epochs, args.schema)
    except ValueError as exc:
        log.error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
