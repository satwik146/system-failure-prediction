"""Hardware collectors. Each one owns its cadence and its failure modes."""

from hwsentry.collectors.base import Collector
from hwsentry.collectors.ipmi import IpmiCollector
from hwsentry.collectors.smart import SmartCollector

__all__ = ["Collector", "IpmiCollector", "SmartCollector"]
