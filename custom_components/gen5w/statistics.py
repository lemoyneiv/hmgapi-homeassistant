"""Home Assistant Recorder Long-Term Statistics backfill for offline Gen5W drives."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


def bucket_hourly_statistics(stat_samples: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Aggregate raw driving/charging samples into hourly mean/min/max buckets."""
    buckets: dict[str, dict[int, list[float]]] = {
        "hv_soc": {},
        "soc_12v": {},
        "pack_temp_c": {},
        "odometer_km": {},
    }
    for sample in stat_samples:
        ts_ms = int(sample.get("timestamp_ms") or 0)
        if ts_ms <= 1_000_000_000_000:
            continue
        hour_epoch = (ts_ms // 1000 // 3600) * 3600
        for key in buckets:
            val = sample.get(key)
            if isinstance(val, (int, float)):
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


async def async_backfill_trip_statistics(
    hass: Any,
    vehicle_id: str,
    vehicle_name: str,
    stat_samples: list[dict[str, Any]],
) -> None:
    """Import offline trip time-series into Home Assistant's external Long-Term Statistics."""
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

    safe_vid = vehicle_id.replace("-", "_")
    specs = {
        "hv_soc": (f"{vehicle_name} HV Battery History", "%", True, False),
        "soc_12v": (f"{vehicle_name} 12V Battery History", "%", True, False),
        "pack_temp_c": (f"{vehicle_name} HV Pack Min Temp History", "°C", True, False),
    }

    for key, (label, unit, has_mean, has_sum) in specs.items():
        points = bucketed.get(key)
        if not points:
            continue
        stat_id = f"{DOMAIN}:{safe_vid}_{key}"
        meta_kwargs: dict[str, Any] = {
            "has_mean": has_mean,
            "has_sum": has_sum,
            "name": label,
            "source": DOMAIN,
            "statistic_id": stat_id,
            "unit_of_measurement": unit,
        }
        try:
            from homeassistant.components.recorder.models import StatisticMeanType

            meta_kwargs["mean_type"] = StatisticMeanType.ARITHMETIC
        except Exception:
            pass
        try:
            metadata = StatisticMetaData(**meta_kwargs)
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
