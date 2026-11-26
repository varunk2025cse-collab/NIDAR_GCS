"""Host health: CPU, memory, temperature -- only what the host actually reports."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any


def _read(path: str) -> str | None:
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def host_health() -> dict[str, Any]:
    """Linux /proc and /sys readings; None where the platform does not provide them."""
    out: dict[str, Any] = {"at": time.time(), "cpu_count": os.cpu_count()}
    try:
        out["load_1m"] = os.getloadavg()[0]
    except (AttributeError, OSError):
        out["load_1m"] = None
    meminfo = _read("/proc/meminfo")
    if meminfo:
        kv = {line.split(":")[0]: int(line.split()[1]) for line in meminfo.splitlines()
              if line.split()[1:2] and line.split()[1].isdigit()}
        total, avail = kv.get("MemTotal"), kv.get("MemAvailable")
        out["memory_used_pct"] = (round(100 * (1 - avail / total), 1)
                                  if total and avail is not None else None)
    else:
        out["memory_used_pct"] = None
    temps = []
    for zone in sorted(Path("/sys/class/thermal").glob("thermal_zone*")) \
            if Path("/sys/class/thermal").exists() else []:
        raw = _read(str(zone / "temp"))
        if raw and raw.lstrip("-").isdigit():
            temps.append(int(raw) / 1000.0)
    out["temperature_c_max"] = max(temps) if temps else None
    try:
        import resource

        out["process_rss_mb"] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
    except ImportError:
        out["process_rss_mb"] = None
    return out
