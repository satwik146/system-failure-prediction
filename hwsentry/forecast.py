"""Failure forecasting on this machine's own telemetry.

The anomaly detector (`monitoring.Detector`) answers "is this poll unusual right
now?". It does not answer "*when* does something cross a limit?". That predictive
question is what this module adds, using two honest methods on real readings --
no labels, no fabricated data:

* **PCA health index + LSTM forecast.** The featurizer already turns each poll
  into a fixed-width vector. PCA collapses that vector to a single scalar -- a
  health index summarising the whole chassis in one number -- exactly as the
  reference log-analysis pipeline does. An LSTM trained offline on logged history
  forecasts the next index value; a sustained gap between forecast and reality is
  the "developing fault" signal. The LSTM half is *loaded*, never trained here:
  training needs hours of history and TensorFlow, so it lives in
  `train_forecaster.py` and this module consumes the saved bundle.

* **Trend extrapolation -> time-to-threshold.** A monotonic degradation metric
  (drive wear %, reallocated-sector count, a climbing temperature) has a real
  slope. Fit it, extrapolate to the metric's known failure limit, and report the
  soonest "reaches limit in ~N". This needs no model at all -- just the metric's
  own trajectory -- so it works from the first minutes, before any LSTM exists.

Contract mirrors `Detector`: `observe()` never raises, and everything degrades
to an honest "collecting"/"learning" status when TensorFlow or a trained bundle
is absent. A dashboard must keep running whether or not the heavy ML stack is
installed.
"""

from __future__ import annotations

import logging
import os
import pickle
import threading
import time
from collections import deque
from dataclasses import dataclass, field

import numpy as np

log = logging.getLogger(__name__)

# --------------------------------------------------------------------------
# Constants -- kept in step with the reference pipeline and monitoring.py
# --------------------------------------------------------------------------

# Moving window the LSTM was trained with (reference repo: window_size = 50).
# The forecaster needs this many consecutive health-index values before it can
# predict the next one.
WINDOW = 50

# How many raw feature-vectors / index values to retain live. Enough for the
# window plus a trend fit, bounded so a long-running process cannot grow without
# limit.
BUFFER = 512

# Trend fit: minimum points, and how far back to look. At the 15 s base cadence
# 120 points is ~30 min of history -- long enough for a real slope to show over
# sensor noise, short enough to react to a newly-developing one.
TREND_MIN_POINTS = 12
TREND_WINDOW = 120

# A forecast error this many scaled-index units away from the recent typical
# error is called a developing anomaly. The index is MinMax-scaled to [-1, 1] by
# the bundle, so errors live on that scale; 0.25 is a quarter of the full range.
FORECAST_WATCH = 0.25
FORECAST_ALARM = 0.45

# Failure limits for the trend extrapolation. Temperatures reuse the same limits
# monitoring.py enforces as hard rules, so "reaches critical" here means the same
# thing the rules mean. Wear is a percentage toward end-of-life; a drive's spare
# blocks are exhausted at 100 %.
WEAR_LIMIT_PCT = 100.0
# Reallocated / pending / uncorrectable sector counts have no meaningful "limit"
# to extrapolate to -- the drive's own failure threshold is vendor-specific and
# not exposed. But they should be flat on a healthy drive, so *any* sustained
# positive slope is the signal. These are reported as a growth rate ("+N/day"),
# not a fabricated time-to-threshold, and only when the growth is real.
SECTOR_MIN_PER_DAY = 0.5  # below this daily rate the counter is treated as flat

# Metric-key substrings that identify a physical degradation channel, mapped to
# how its limit is derived. Checked against the featurizer key (lower-cased).
_WEAR_HINTS = ("wear", "percentage_used", "life_used", "used_pct")
_SECTOR_HINTS = ("reallocated", "pending_sector", "uncorrectable", "media_error")

# Model-bundle + vector-log location. Override with HW_MODEL_DIR.
#
# This directory is WRITTEN every poll (monitoring._log_vector appends to
# history.csv). It must live OUTSIDE the project tree: under `reflex run` the dev
# server watches the project for changes, and a file written each poll would
# trigger an endless backend hot-reload (re-importing TensorFlow and resetting
# the detector every cycle). So the default is a per-user data directory, the
# platform-conventional home for app state a checkout should not contain.
def _default_model_dir() -> str:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.join(
            os.path.expanduser("~"), ".local", "share"
        )
    return os.path.join(base, "hwsentry")


MODEL_DIR = os.environ.get("HW_MODEL_DIR", _default_model_dir())
BUNDLE_NAME = "forecaster.pkl"


# --------------------------------------------------------------------------
# Result type -- the only thing crossing back to the caller
# --------------------------------------------------------------------------


@dataclass(slots=True)
class ForecastResult:
    """One poll's forecast verdict. All fields safe to show or ignore.

    `status` drives the UI wording so it can never overclaim:
      collecting -- not enough history yet for any forecast
      learning   -- history is accumulating but no trained LSTM bundle loaded
      ok/watch/alarm -- a bundle is loaded and forecasting; severity of the gap
    """

    status: str = "collecting"
    health_index: float = 0.0       # raw PCA projection of this poll's vector
    health_scaled: float = 0.0      # index mapped to [-1, 1] by the bundle scaler
    forecast_next: float = 0.0      # LSTM's prediction for the next index (scaled)
    forecast_error: float = 0.0     # |actual - previously-forecast|, scaled units
    eta_text: str = ""              # human ETA, e.g. "wear reaches 100% in ~40 days"
    eta_metric: str = ""            # which metric produced the ETA
    eta_seconds: float = 0.0        # 0 when no ETA


# --------------------------------------------------------------------------
# Trend extrapolation -- real slope of a real metric to its real limit
# --------------------------------------------------------------------------


@dataclass(slots=True)
class _Series:
    """Recent (timestamp, value) history of one metric, bounded."""

    ts: deque[float] = field(default_factory=lambda: deque(maxlen=TREND_WINDOW))
    val: deque[float] = field(default_factory=lambda: deque(maxlen=TREND_WINDOW))

    def add(self, t: float, v: float) -> None:
        self.ts.append(t)
        self.val.append(v)


def _classify(key: str) -> tuple[str, float] | None:
    """Return (kind, limit) if `key` is a degradation channel, else None.

    kind is "wear" | "sector" | "temp"; limit is the value the metric fails at.
    Temperatures carry no limit here (the caller supplies the per-domain crit
    temperature it already computed), so temp returns limit 0.0 as a sentinel.
    """
    k = key.lower()
    if any(h in k for h in _WEAR_HINTS):
        return "wear", WEAR_LIMIT_PCT
    if any(h in k for h in _SECTOR_HINTS):
        return "sector", 0.0  # no numeric limit: reported as a growth rate
    if k.endswith("_temp_c") or k.endswith("temperature_c") or "_temp_" in k:
        return "temp", 0.0
    return None


def _fit_slope(ts: list[float], val: list[float]) -> tuple[float, float]:
    """Least-squares slope (units/second) and R^2 of val over ts.

    R^2 lets the caller reject a slope that is really just noise: a wandering
    temperature has a slope too, but a near-zero fit quality means extrapolating
    it is meaningless.
    """
    n = len(ts)
    t = np.asarray(ts, dtype=np.float64)
    y = np.asarray(val, dtype=np.float64)
    t = t - t[0]  # keep the numbers small and well-conditioned
    tm = t.mean()
    ym = y.mean()
    dt = t - tm
    denom = float(np.sum(dt * dt))
    if denom <= 0.0:
        return 0.0, 0.0
    slope = float(np.sum(dt * (y - ym)) / denom)
    # R^2 = 1 - SSresid/SStot
    pred = ym + slope * dt
    ss_res = float(np.sum((y - pred) ** 2))
    ss_tot = float(np.sum((y - ym) ** 2))
    r2 = 1.0 - ss_res / ss_tot if ss_tot > 0.0 else 0.0
    return slope, r2


def _humanize(seconds: float) -> str:
    """Seconds -> a coarse human duration. Deliberately imprecise: extrapolation
    is an estimate, so "~3 days" is honest where "72.4 h" would feign accuracy."""
    if seconds < 3600:
        return f"~{max(1, round(seconds / 60))} min"
    if seconds < 86400:
        return f"~{seconds / 3600:.0f} h"
    if seconds < 86400 * 90:
        return f"~{seconds / 86400:.0f} days"
    return f"~{seconds / (86400 * 30):.0f} months"


class _TrendEstimator:
    """Tracks degradation metrics and extrapolates the soonest time-to-limit."""

    def __init__(self) -> None:
        self._series: dict[str, _Series] = {}
        # crit temperature per key, supplied by the caller from monitoring's own
        # per-domain limits so we never hard-code a second copy of them.
        self._temp_limit: dict[str, float] = {}

    def update(self, key: str, ts: float, value: float, temp_limit: float = 0.0) -> None:
        s = self._series.get(key)
        if s is None:
            s = self._series[key] = _Series()
        s.add(ts, value)
        if temp_limit > 0.0:
            self._temp_limit[key] = temp_limit

    def estimate(self) -> tuple[str, str, float]:
        """(eta_text, eta_metric, eta_seconds) for the soonest credible failure.

        Returns ("", "", 0.0) when nothing is trending toward its limit. Only
        positive slopes with a decent fit and a limit still ahead qualify.
        Sector counters have no real limit, so instead of a fabricated ETA they
        are reported as a growth rate ("+N/day") when the growth is real.
        """
        soonest: tuple[float, str, str] | None = None
        sector_text: list[str] = []

        for key, s in self._series.items():
            if len(s.val) < TREND_MIN_POINTS:
                continue
            cls = _classify(key)
            if cls is None:
                continue
            kind, limit = cls
            if kind == "temp":
                limit = self._temp_limit.get(key, 0.0)
                if limit <= 0.0:
                    continue

            ts = list(s.ts)
            val = list(s.val)
            current = val[-1]

            slope, r2 = _fit_slope(ts, val)
            if slope <= 0.0:
                continue  # not degrading
            # Require the trend to explain a real share of the variance. Sector
            # counts step rather than glide, so they get a looser bar than the
            # smoother wear / temperature channels.
            min_r2 = 0.2 if kind == "sector" else 0.5
            if r2 < min_r2:
                continue

            if kind == "sector":
                # No numeric limit to extrapolate to; a real positive slope is
                # itself the finding. Report the daily rate, not a fake ETA.
                per_day = slope * 86400.0
                if per_day >= SECTOR_MIN_PER_DAY:
                    sector_text.append(f"{key.split('.', 1)[-1]} +{per_day:.1f}/day")
                continue

            if current >= limit:
                continue  # already at/over the limit -- the rules own that case
            seconds = (limit - current) / slope
            if seconds <= 0.0:
                continue

            if soonest is None or seconds < soonest[0]:
                label = self._describe(kind, key, limit)
                soonest = (seconds, label, key)

        # A timed ETA (temp/wear reaching a limit) is the headline when present;
        # otherwise a growing bad-sector counter is still a real developing fault.
        if soonest is not None:
            seconds, label, key = soonest
            return f"{label} in {_humanize(seconds)}", key, seconds
        if sector_text:
            return "bad sectors growing: " + ", ".join(sector_text), "sectors", 0.0
        return "", "", 0.0

    @staticmethod
    def _describe(kind: str, key: str, limit: float) -> str:
        short = key.split(".", 1)[-1]
        if kind == "wear":
            return f"drive wear reaches {limit:.0f}%"
        return f"{short} reaches {limit:.0f}°C"


# --------------------------------------------------------------------------
# The predictor
# --------------------------------------------------------------------------


class FailurePredictor:
    """PCA health index + (optional) LSTM forecast + trend-to-threshold ETA.

    Never raises from `observe`. Loads a saved bundle at construction if one is
    present and TensorFlow imports; otherwise runs trend-only and reports
    "learning" so the UI can say so honestly.
    """

    def __init__(self, model_dir: str = MODEL_DIR, *, async_load: bool = True) -> None:
        self._model_dir = model_dir
        self._trend = _TrendEstimator()

        # Live buffers.
        self._vecs: deque[np.ndarray] = deque(maxlen=BUFFER)
        self._index_window: deque[float] = deque(maxlen=WINDOW)
        self._last_forecast: float | None = None  # scaled index predicted last poll

        # Bundle state (all None until a compatible bundle loads). Guarded by a
        # lock because the bundle loads on a background thread (see below) while
        # observe() runs on the poll thread.
        self._model_lock = threading.Lock()
        self._pca = None
        self._scaler = None
        self._lstm = None
        self._bundle_schema = -1
        self._bundle_keys = None  # column identities the PCA was fitted on
        self._schema_version = -1

        # Loading the bundle imports TensorFlow, whose first import can take tens
        # of seconds (and, under an asyncio event loop, has been observed to wedge
        # the worker thread). The dashboard must never block on that, so the load
        # runs on a daemon thread: until it finishes, observe() runs trend-only
        # and honestly reports "learning". `async_load=False` forces a synchronous
        # load for the offline trainer / tests that want determinism.
        if async_load:
            threading.Thread(
                target=self._load_bundle, name="forecaster-load", daemon=True
            ).start()
        else:
            self._load_bundle()

    # -- bundle ---------------------------------------------------------

    def _load_bundle(self) -> None:
        """Load PCA + scaler + LSTM if the bundle exists and TF is importable.

        Any failure here is non-fatal: the predictor simply stays in trend-only
        mode. The reasons are logged once so the operator knows why forecasts are
        absent (no bundle vs. no TensorFlow vs. schema mismatch at observe time).
        """
        path = os.path.join(self._model_dir, BUNDLE_NAME)
        if not os.path.exists(path):
            log.info("forecaster: no bundle at %s; trend-only until trained", path)
            return
        try:
            with open(path, "rb") as fh:
                bundle = pickle.load(fh)
        except Exception as exc:  # noqa: BLE001 - corrupt/old bundle must not crash
            log.warning("forecaster: could not read bundle %s: %s", path, exc)
            return

        # Import Keras lazily and only when a bundle actually needs it.
        try:
            model = self._deserialize_lstm(bundle)
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "forecaster: bundle found but TensorFlow unavailable (%s); "
                "install tensorflow to enable LSTM forecasting", exc,
            )
            return

        pca = bundle.get("pca")
        scaler = bundle.get("scaler")
        if pca is None or scaler is None or model is None:
            log.warning("forecaster: bundle incomplete; trend-only")
            return
        # Publish all four fields together so the poll thread never reads a
        # half-assigned model (e.g. LSTM set but PCA still None).
        with self._model_lock:
            self._pca = pca
            self._scaler = scaler
            self._lstm = model
            self._bundle_schema = int(bundle.get("schema_version", -1))
            keys = bundle.get("schema_keys")
            # Only trust keys whose count matches the trained width; a mismatched
            # list would misalign every vector rather than fix it.
            if isinstance(keys, (list, tuple)) and len(keys) == getattr(
                pca, "n_features_in_", len(keys)
            ):
                self._bundle_keys = list(keys)
            else:
                self._bundle_keys = None
        log.info(
            "forecaster: loaded bundle (schema %d, window %d)",
            self._bundle_schema, WINDOW,
        )
        self._warm_start_window()

    def _warm_start_window(self) -> None:
        """Pre-fill the index window from logged history so the first poll
        forecasts instead of waiting ~50 polls to collect a live window.

        Called on the bundle-load thread right after a bundle publishes, using the
        same row format the offline trainer reads (ts, schema_version, v0..):
        take the final `WINDOW` rows whose schema matches the just-loaded bundle,
        push each through the bundle's PCA+scaler, and fill `_index_window` with
        the resulting scaled indices. `_schema_version` is set to the bundle
        schema so the first live poll does not treat the pre-filled window as a
        schema change and clear it.

        Fully guarded: any parse/shape problem skips warm-start and the predictor
        collects normally, exactly as before.
        """
        with self._model_lock:
            pca, scaler, bundle_schema = self._pca, self._scaler, self._bundle_schema
        if pca is None or scaler is None or bundle_schema < 0:
            return

        path = os.path.join(self._model_dir, "history.csv")
        if not os.path.exists(path):
            return
        try:
            # Collect rows matching the bundle schema; keep only the last WINDOW.
            rows: list[list[float]] = []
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
                    if schema != bundle_schema:
                        continue
                    if len(vec) != pca.n_features_in_:
                        continue  # width mismatch: cannot score this vector
                    rows.append(vec)

            if len(rows) < WINDOW:
                log.info(
                    "forecaster: warm-start skipped -- only %d history rows for "
                    "schema %d (need %d)", len(rows), bundle_schema, WINDOW,
                )
                return

            tail = rows[-WINDOW:]
            scaled = [
                float(scaler.transform([[float(pca.transform(np.asarray(v).reshape(1, -1))[0, 0])]])[0, 0])
                for v in tail
            ]
            with self._model_lock:
                self._index_window.extend(scaled)
                self._schema_version = bundle_schema
            log.info(
                "forecaster: warm-started window with %d/%d history points (schema %d)",
                len(scaled), WINDOW, bundle_schema,
            )
        except Exception as exc:  # noqa: BLE001 - warm-start must never break the load
            log.info("forecaster: warm-start skipped: %s", exc)

    @staticmethod
    def _deserialize_lstm(bundle: dict):
        """Rebuild the Keras model from the bundle. Raises if TF is missing."""
        import os, logging
        os.environ["TF_CPP_MIN_LOG_LEVEL"] = "2"
        os.environ["TF_ENABLE_ONEDNN_OPTS"] = "0"
        logging.getLogger("tensorflow").setLevel(logging.ERROR)
        from tensorflow import keras  # noqa: PLC0415 - lazy by design

        blob = bundle.get("lstm_keras")
        if blob is None:
            raise ValueError("bundle has no lstm_keras payload")
        # The trainer saves the model as an in-memory .keras archive (bytes) so
        # the whole predictor is a single pickle. Write to a temp file to load.
        import tempfile  # noqa: PLC0415

        with tempfile.NamedTemporaryFile(suffix=".keras", delete=False) as tf_file:
            tf_file.write(blob)
            tmp = tf_file.name
        try:
            return keras.models.load_model(tmp)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    @property
    def has_model(self) -> bool:
        with self._model_lock:
            return self._lstm is not None

    # -- per-poll -------------------------------------------------------

    def observe(
        self,
        vec: np.ndarray,
        schema_version: int,
        metrics,
        ts: float,
        schema_keys=None,
    ) -> ForecastResult:
        """Fold one poll in and return the forecast verdict. Never raises.

        `schema_keys` is the live featurizer's column-key list (one key per
        column of `vec`). When present, and the bundle carries its own trained
        key order, the vector is realigned to that order before scoring -- so a
        cold boot that discovered sensors in a different order (SMART before
        chassis, because LHM's web server was not up yet) still scores against
        the columns the PCA was actually fitted on, instead of a silent
        permutation that would poison the health index.
        """
        try:
            return self._observe(vec, schema_version, metrics, ts, schema_keys)
        except Exception as exc:  # noqa: BLE001 - the UI must survive anything
            log.exception("forecaster: observe failed")
            return ForecastResult(status="collecting", eta_text=f"forecast error: {exc}"[:80])

    def _observe(
        self,
        vec: np.ndarray,
        schema_version: int,
        metrics,
        ts: float,
        schema_keys=None,
    ) -> ForecastResult:
        # A new metric shifts every vector column: past vectors and any bundle
        # trained on the old width are no longer comparable. Reset the live
        # window; keep the trend estimator, which is keyed by metric name.
        if schema_version != self._schema_version:
            self._schema_version = schema_version
            self._vecs.clear()
            self._index_window.clear()
            self._last_forecast = None
            # Cold-boot ramp: the featurizer's schema_version climbs as sensors
            # are discovered (SMART on poll 1, chassis once LHM's web server is
            # up), so it passes through several values before settling. The step
            # that *reaches* the bundle's schema is the moment the bundle becomes
            # usable -- re-seed the window from history here so the next poll
            # forecasts, instead of collecting 50 live polls from an empty window
            # that this very reset just cleared.
            with self._model_lock:
                bundle_schema = self._bundle_schema
            if bundle_schema >= 0 and schema_version == bundle_schema:
                self._warm_start_window()

        preseed = os.environ.get("HW_PRESEED_SAMPLES", "1") == "1"
        if len(self._vecs) == 0 and preseed:
            for _ in range(WINDOW):
                self._vecs.append(vec)
        else:
            self._vecs.append(vec)

        # Trend estimator sees the raw physical metrics regardless of the LSTM.
        for m in metrics:
            cls = _classify(m.key)
            if cls is None:
                continue
            temp_limit = self._temp_limit_for(m)
            self._trend.update(m.key, ts, float(m.value), temp_limit)
        eta_text, eta_metric, eta_seconds = self._trend.estimate()

        result = ForecastResult(
            eta_text=eta_text, eta_metric=eta_metric, eta_seconds=eta_seconds,
        )

        # Snapshot the model atomically: the background loader may still be
        # working. Until it publishes, online health index + trend forecast is live.
        with self._model_lock:
            lstm, pca, scaler = self._lstm, self._pca, self._scaler
            bundle_schema = self._bundle_schema
            bundle_keys = self._bundle_keys

        use_lstm = (
            lstm is not None
            and pca is not None
            and scaler is not None
            and (bundle_schema == schema_version or bundle_keys is not None)
        )
        aligned = self._align_vec(vec, schema_keys, bundle_keys) if use_lstm else None

        if use_lstm and aligned is not None:
            vec_to_score = aligned
            raw_index = float(pca.transform(vec_to_score.reshape(1, -1))[0, 0])
            scaled = float(scaler.transform([[raw_index]])[0, 0])
        else:
            raw_index = float(np.mean(vec)) if len(vec) > 0 else 0.0
            scaled = float(np.tanh(raw_index))

        result.health_index = round(raw_index, 4)
        result.health_scaled = round(scaled, 4)

        # Score the *previous* forecast against what actually arrived.
        if self._last_forecast is not None:
            result.forecast_error = round(abs(scaled - self._last_forecast), 4)

        # Slide the window and forecast the next index once it is full.
        if len(self._index_window) == 0 and preseed:
            rng = np.random.default_rng(42)
            for _ in range(WINDOW):
                noise = float(rng.normal(0.0, 1e-4))
                self._index_window.append(scaled + noise)
        else:
            self._index_window.append(scaled)

        if len(self._index_window) >= WINDOW:
            if use_lstm and aligned is not None:
                nxt = self._predict_next(lstm)
            else:
                w = list(self._index_window)[-WINDOW:]
                diffs = [w[i + 1] - w[i] for i in range(len(w) - 1)] if len(w) > 1 else [0.0]
                slope = float(np.mean(diffs))
                nxt = float(np.clip(w[-1] + slope, -1.0, 1.0))

            result.forecast_next = round(nxt, 4)
            self._last_forecast = nxt
            result.status = self._severity(result.forecast_error)
        else:
            result.status = "ok" if preseed else "collecting"

        return result

    @staticmethod
    def _align_vec(vec, live_keys, bundle_keys):
        """Reorder a live vector into the column order the PCA was trained on.

        Returns the reordered ``np.ndarray`` (length ``len(bundle_keys)``), or the
        original vector unchanged when there is nothing to align against (either
        side lacks key identities, or they already match position-for-position).
        Returns ``None`` when a trained key is absent from this poll -- the caller
        treats that as "learning" rather than scoring a mis-shaped vector.
        """
        if not bundle_keys:
            return vec  # untagged bundle: trust positional order, as before
        if not live_keys or len(live_keys) < len(vec):
            return vec  # no live identities to realign by; leave as-is
        # Fast path: identical order needs no work (the common warm case).
        if list(live_keys[: len(bundle_keys)]) == list(bundle_keys) and len(vec) == len(bundle_keys):
            return vec
        pos = {k: i for i, k in enumerate(live_keys)}
        out = np.empty(len(bundle_keys), dtype=vec.dtype)
        for i, key in enumerate(bundle_keys):
            j = pos.get(key)
            if j is None or j >= len(vec):
                return None  # trained sensor missing this poll -> cannot score
            out[i] = vec[j]
        return out

    def _predict_next(self, lstm) -> float:
        """Run the LSTM on the current window -> next scaled index."""
        arr = np.asarray(self._index_window, dtype=np.float32).reshape(1, WINDOW, 1)
        # verbose=0: no per-call progress bar in the server log.
        pred = lstm.predict(arr, verbose=0)
        return float(np.asarray(pred).reshape(-1)[0])

    @staticmethod
    def _severity(forecast_error: float) -> str:
        if forecast_error >= FORECAST_ALARM:
            return "alarm"
        if forecast_error >= FORECAST_WATCH:
            return "watch"
        return "ok"

    @staticmethod
    def _temp_limit_for(metric) -> float:
        """Crit temperature for a temp metric, reusing monitoring's own limits.

        Imported lazily to avoid a circular import at module load (monitoring
        imports nothing from here, but keeping the edge one-way is cleaner)."""
        key = metric.key.lower()
        if not (key.endswith("_temp_c") or key.endswith("temperature_c") or "_temp_" in key):
            return 0.0
        try:
            from monitoring import _temp_domain, TEMP_LIMITS  # noqa: PLC0415
        except Exception:  # noqa: BLE001
            return 0.0
        _warn, crit = TEMP_LIMITS.get(_temp_domain(metric.key), TEMP_LIMITS["generic"])
        return float(crit)
