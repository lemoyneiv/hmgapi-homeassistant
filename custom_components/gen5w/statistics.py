"""Home Assistant Recorder Long-Term Statistics backfill for offline Gen5W drives."""

from __future__ import annotations

from datetime import datetime, timezone
import inspect
import logging
from typing import Any

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


def bucket_hourly_statistics(stat_samples: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Aggregate raw driving/charging/BVM02 samples into hourly mean/min/max buckets."""
    buckets: dict[str, dict[int, list[float]]] = {
        "hv_soc": {},
        "soc_12v": {},
        "pack_temp_c": {},
        "odometer_km": {},
        "bvm02_voltage_v": {},
        "bvm02_temp_c": {},
    }
    for sample in stat_samples:
        ts_ms = int(sample.get("timestamp_ms") or 0)
        if ts_ms <= 1_000_000_000_000:
            continue
        hour_epoch = (ts_ms // 1000 // 3600) * 3600
        for key in buckets:
            val = sample.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                buckets[key].setdefault(hour_epoch, []).append(float(val))

    out: dict[str, list[dict[str, Any]]] = {}
    for metric, by_hour in buckets.items():
        rows: list[dict[str, Any]] = []
        for hour_epoch in sorted(by_hour):
            vals = by_hour[hour_epoch]
            if not vals:
                continue
            rows.append(
                {
                    "start": datetime.fromtimestamp(hour_epoch, tz=timezone.utc),
                    "mean": round(sum(vals) / len(vals), 2),
                    "min": round(min(vals), 2),
                    "max": round(max(vals), 2),
                    "state": round(vals[-1], 2),
                }
            )
        if rows:
            out[metric] = rows
    return out


def build_statistic_metadata(
    meta_cls: Any,
    mean_type_enum: Any | None,
    *,
    statistic_id: str,
    name: str,
    unit: str,
    unit_class: str | None,
    has_sum: bool = False,
) -> Any:
    """Construct StatisticMetaData compatibly across HA 2024.x through HA 2026.12+."""
    kwargs: dict[str, Any] = {
        "has_sum": has_sum,
        "name": name,
        "source": DOMAIN,
        "statistic_id": statistic_id,
        "unit_of_measurement": unit,
    }

    # Inspect supported keys/parameters (handles both TypedDict and dataclass/class forms)
    accepted_keys: set[str] = set()
    for attr in ("__required_keys__", "__optional_keys__", "__annotations__"):
        val = getattr(meta_cls, attr, None)
        if val:
            accepted_keys.update(val.keys() if isinstance(val, dict) else val)
    if not accepted_keys and callable(meta_cls):
        try:
            sig = inspect.signature(meta_cls)
            if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
                accepted_keys.update(sig.parameters.keys())
        except (TypeError, ValueError):
            pass

    if mean_type_enum is not None and (not accepted_keys or "mean_type" in accepted_keys):
        # HA 2026.12+ schema: mean_type + unit_class required; legacy has_mean removed
        kwargs["mean_type"] = mean_type_enum.ARITHMETIC
        if not accepted_keys or "unit_class" in accepted_keys:
            kwargs["unit_class"] = unit_class
        if "has_mean" in accepted_keys and "mean_type" not in getattr(meta_cls, "__required_keys__", ()):
            kwargs["has_mean"] = True
    else:
        # Legacy HA (< 2025.11) fallback
        kwargs["has_mean"] = True
        if "unit_class" in accepted_keys:
            kwargs["unit_class"] = unit_class

    return meta_cls(**kwargs)


async def async_backfill_trip_statistics(
    hass: Any,
    vehicle_id: str,
    vehicle_name: str,
    stat_samples: list[dict[str, Any]],
) -> None:
    """Import offline trip and BVM02 time-series into Home Assistant's external Long-Term Statistics."""
    if not stat_samples:
        return
    bucketed = bucket_hourly_statistics(stat_samples)
    if not bucketed:
        return

    try:
        from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
        from homeassistant.components.recorder.statistics import async_add_external_statistics
    except Exception as err:
        _LOGGER.debug("Recorder statistics API unavailable (%s); skipping backfill", err)
        return

    mean_type_enum: Any | None = None
    try:
        from homeassistant.components.recorder.models import StatisticMeanType

        mean_type_enum = StatisticMeanType
    except Exception:
        pass

    safe_vid = vehicle_id.replace("-", "_")
    # (label, unit_of_measurement, unit_class)
    specs: dict[str, tuple[str, str, str | None]] = {
        "hv_soc": (f"{vehicle_name} HV Battery History", "%", None),
        "soc_12v": (f"{vehicle_name} 12V Battery History", "%", None),
        "pack_temp_c": (f"{vehicle_name} HV Pack Min Temp History", "°C", "temperature"),
        "bvm02_voltage_v": (f"{vehicle_name} 12V Terminal Voltage (BVM02)", "V", "voltage"),
        "bvm02_temp_c": (f"{vehicle_name} 12V Sensor Temperature (BVM02)", "°C", "temperature"),
    }

    for key, (label, unit, unit_class) in specs.items():
        points = bucketed.get(key)
        if not points:
            continue
        stat_id = f"{DOMAIN}:{safe_vid}_{key}"
        try:
            metadata = build_statistic_metadata(
                StatisticMetaData,
                mean_type_enum,
                statistic_id=stat_id,
                name=label,
                unit=unit,
                unit_class=unit_class,
                has_sum=False,
            )
            stat_data = [
                StatisticData(
                    start=pt["start"],
                    mean=pt["mean"],
                    min=pt["min"],
                    max=pt["max"],
                )
                for pt in points
            ]
            async_add_external_statistics(hass, metadata, stat_data)
        except Exception as err:
            _LOGGER.warning("Failed backfilling %s statistics: %s", stat_id, err)
