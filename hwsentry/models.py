"""Core data types shared by collectors, featurizer, detector and alerting."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Kind(str, Enum):
    """Metric semantics. Decides how the featurizer treats the value."""

    GAUGE = "gauge"  # absolute level is meaningful: temp, RPM, volts
    COUNTER = "counter"  # monotonic; only the slope carries information
    STATE = "state"  # discrete health flag, 0 == nominal


class Severity(str, Enum):
    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


@dataclass(frozen=True, slots=True)
class Metric:
    name: str
    value: float
    kind: Kind = Kind.GAUGE
    unit: str = ""


@dataclass(slots=True)
class Sample:
    """One poll of one entity: a single drive, or the chassis."""

    entity: str  # stable id: drive serial, or "chassis"
    entity_class: str  # "sata" | "nvme" | "ipmi" -> one model per class
    source: str  # "smart" | "ipmi"
    ts: float = field(default_factory=time.time)
    metrics: dict[str, Metric] = field(default_factory=dict)
    attrs: dict[str, Any] = field(default_factory=dict)  # model, fw, path
    events: list[dict[str, Any]] = field(default_factory=list)  # SEL entries
    health_failed: bool = False  # smartctl overall-health verdict
    collect_error: str | None = None

    def add(
        self,
        name: str,
        value: Any,
        kind: Kind = Kind.GAUGE,
        unit: str = "",
    ) -> None:
        """Add a metric, silently dropping anything non-numeric or non-finite."""
        try:
            v = float(value)
        except (TypeError, ValueError):
            return
        if v != v or v in (float("inf"), float("-inf")):  # NaN / inf
            return
        self.metrics[name] = Metric(name, v, kind, unit)

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity": self.entity,
            "entity_class": self.entity_class,
            "source": self.source,
            "ts": self.ts,
            "metrics": {
                m.name: {"v": m.value, "k": m.kind.value, "u": m.unit}
                for m in self.metrics.values()
            },
            "attrs": self.attrs,
            "events": self.events,
            "health_failed": self.health_failed,
            "collect_error": self.collect_error,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Sample:
        s = cls(
            entity=d["entity"],
            entity_class=d["entity_class"],
            source=d["source"],
            ts=d["ts"],
            attrs=d.get("attrs", {}),
            events=d.get("events", []),
            health_failed=d.get("health_failed", False),
            collect_error=d.get("collect_error"),
        )
        for name, m in d.get("metrics", {}).items():
            s.metrics[name] = Metric(name, m["v"], Kind(m["k"]), m.get("u", ""))
        return s


@dataclass(slots=True)
class Detection:
    """Verdict for one featurized observation."""

    entity: str
    entity_class: str
    ts: float
    score: float  # lower == more anomalous (sklearn convention)
    threshold: float
    anomalous: bool
    confirmed: bool = False  # survived k-of-n persistence
    top_features: list[tuple[str, float]] = field(default_factory=list)


@dataclass(slots=True)
class Alert:
    entity: str
    kind: str  # dedup key component, e.g. "smart_health_failed"
    severity: Severity
    summary: str
    ts: float = field(default_factory=time.time)
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def dedup_key(self) -> str:
        return f"{self.entity}:{self.kind}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts,
            "entity": self.entity,
            "kind": self.kind,
            "severity": self.severity.value,
            "summary": self.summary,
            "detail": self.detail,
        }
