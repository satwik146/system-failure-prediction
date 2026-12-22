"""Sample stream -> fixed-width feature vectors.

The detector needs three things the raw samples do not give it:

* **Fixed width, stable order.** A model fitted on 40 columns cannot score a
  39-column row. Metric names are discovered at runtime -- drives differ, BMCs
  differ -- so each entity class owns an append-only `Schema`. When it grows,
  the version bumps and the detector retrains rather than silently misaligning
  columns against an old model.
* **Counters as rates.** `power_on_hours` and `reallocated_sectors` only ever
  rise. Their level says how old the drive is, which a model will happily learn
  as "normal"; their slope says what is happening right now, which is what we
  want to alert on. Counters therefore contribute a rate and nothing else.
* **Gaps handled honestly.** A parked drive and a wedged `ipmitool` both yield a
  sample with no readings. Holding the last value keeps the row scoreable, but a
  held value is not an observation: it must never move the baseline, and past
  `max_staleness_s` the row is marked stale so the detector can decline to
  train on it.

Per-entity z-scores are what make one model per *class* workable. Two SATA
drives of different models expose different attributes and sit at different
absolute levels; normalising each metric against that entity's own EWMA
baseline is what lets them share a decision function.
"""

from __future__ import annotations

import logging
import math
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass

import numpy as np

from hwsentry.config import FeatureConfig
from hwsentry.models import Kind, Sample

log = logging.getLogger(__name__)

# Z-scores are clipped: one sensor glitch should widen the feature space, not
# define it. Below MIN_Z_SAMPLES observations the variance estimate is noise.
Z_CLIP = 12.0
MIN_Z_SAMPLES = 10

# __TAIL__
