"""Configuration. Defaults are production-sane; override via YAML or env."""

from __future__ import annotations

import dataclasses
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class SmartConfig:
    enabled: bool = True
    interval_s: float = 60.0
    smartctl: str = "/usr/sbin/smartctl"
    timeout_s: float = 30.0
    # Explicit device list; empty means autodiscover via `smartctl --scan-open`.
    devices: list[str] = field(default_factory=list)
    rescan_every_s: float = 900.0
    # Do not spin up drives that are parked. "standby" == skip if not active.
    nocheck: str = "standby"


@dataclass
class IpmiConfig:
    enabled: bool = True
    interval_s: float = 15.0
    ipmitool: str = "/usr/bin/ipmitool"
    timeout_s: float = 20.0
    # Cache the SDR repository to disk: turns a ~2s enumeration into ~200ms.
    sdr_cache: str = "/var/cache/hwsentry/sdr.bin"
    sdr_cache_ttl_s: float = 86400.0
    read_sel: bool = True
    sel_interval_s: float = 60.0
    read_power: bool = True  # `dcmi power reading`, not on every BMC


@dataclass
class FeatureConfig:
    history: int = 240  # ring buffer depth per entity
    ewma_alpha: float = 0.05  # ~ last 20 samples dominate
    delta_window_s: float = 120.0  # counters: rise over this window
    max_staleness_s: float = 300.0  # forward-fill limit before imputing


@dataclass
class DetectorConfig:
    n_estimators: int = 200
    max_samples: str | int = "auto"
    contamination: float = 0.01  # only shapes sklearn's own offset_
    random_state: int = 42
    # Threshold = this quantile of the training score distribution.
    threshold_quantile: float = 0.005
    # Persistence: need `confirm_k` anomalies inside the last `confirm_n`.
    confirm_k: int = 3
    confirm_n: int = 5
    min_train_samples: int = 500
    model_dir: str = "/var/lib/hwsentry/models"


@dataclass
class AlertConfig:
    webhook_url: str = ""
    webhook_timeout_s: float = 5.0
    log_path: str = "/var/log/hwsentry/alerts.jsonl"
    cooldown_s: float = 900.0  # per (entity, kind)
    escalate_after: int = 3  # repeats within cooldown -> CRITICAL
    queue_max: int = 1000


@dataclass
class StorageConfig:
    enabled: bool = True
    path: str = "/var/lib/hwsentry/telemetry"
    retention_days: int = 30
    flush_every: int = 20  # samples between fsync-less flushes


@dataclass
class Config:
    smart: SmartConfig = field(default_factory=SmartConfig)
    ipmi: IpmiConfig = field(default_factory=IpmiConfig)
    features: FeatureConfig = field(default_factory=FeatureConfig)
    detector: DetectorConfig = field(default_factory=DetectorConfig)
    alerts: AlertConfig = field(default_factory=AlertConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    metrics_port: int = 0  # 0 disables the Prometheus endpoint
    log_level: str = "INFO"
    # Refuse to score until the model has seen a real baseline.
    warmup_s: float = 120.0

    @classmethod
    def load(cls, path: str | os.PathLike[str] | None = None) -> Config:
        """Build config from defaults <- YAML file <- HWSENTRY_* env vars."""
        cfg = cls()
        if path:
            p = Path(path)
            if p.exists():
                import yaml  # optional dep; only needed if a file is used

                raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
                cfg = _merge(cfg, raw)
        return _apply_env(cfg)


def _merge(cfg: Any, raw: dict[str, Any]) -> Any:
    """Recursively overlay a dict onto a nested dataclass instance."""
    if not dataclasses.is_dataclass(cfg) or not isinstance(raw, dict):
        return cfg
    fields = {f.name: f for f in dataclasses.fields(cfg)}
    updates: dict[str, Any] = {}
    for key, value in raw.items():
        if key not in fields:
            raise ValueError(f"unknown config key: {key}")
        current = getattr(cfg, key)
        if dataclasses.is_dataclass(current) and isinstance(value, dict):
            updates[key] = _merge(current, value)
        else:
            updates[key] = value
    return dataclasses.replace(cfg, **updates)


def _apply_env(cfg: Config) -> Config:
    """HWSENTRY_ALERTS_WEBHOOK_URL=... -> cfg.alerts.webhook_url.

    Secrets belong in the environment (systemd EnvironmentFile), not in YAML
    that ends up in a git repo.
    """
    for section_field in dataclasses.fields(cfg):
        section = getattr(cfg, section_field.name)
        if not dataclasses.is_dataclass(section):
            env_key = f"HWSENTRY_{section_field.name.upper()}"
            if env_key in os.environ:
                setattr(cfg, section_field.name, _coerce(
                    section_field.type, os.environ[env_key]))
            continue
        for f in dataclasses.fields(section):
            env_key = f"HWSENTRY_{section_field.name.upper()}_{f.name.upper()}"
            if env_key in os.environ:
                setattr(section, f.name, _coerce(f.type, os.environ[env_key]))
    return cfg


def _coerce(type_hint: Any, value: str) -> Any:
    hint = str(type_hint)
    if "bool" in hint:
        return value.strip().lower() in ("1", "true", "yes", "on")
    if "list" in hint:
        return [v.strip() for v in value.split(",") if v.strip()]
    if "int" in hint and "str" not in hint:
        return int(value)
    if "float" in hint:
        return float(value)
    return value
