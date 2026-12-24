"""Deep EV analytics & stitched 1 Hz trip telemetry endpoints for the ECharts EV Lab tab."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import statistics
import time
from typing import Any

from .analytics import (
    DEFAULT_WALL_EFFICIENCY,
    _avg_price_in_window,
    _fetch_recorder_series_sync,
    _integrate_monotonic_energy_delta,
    _parse_float_state,
    _range_to_days,
    stitch_charge_sessions,
    stitch_drive_sessions,
)
from .battery_12v import (
    _build_active_windows,
    _build_ibs_drives_and_parks,
    _ewma,
    analyze_12v_health,
    slice_bvm02_window,
)
from .store import parse_telemetry_archive

_LOGGER = logging.getLogger(__name__)

# Standard temperature buckets in Celsius (displayed in F or C on frontend)
_TEMP_EDGES_C: tuple[tuple[float | None, float | None, str, str], ...] = (
    (None, -6.67, "<20°F", "<-7°C"),
    (-6.67, 0.0, "20–32°F", "-7–0°C"),
    (0.0, 7.22, "32–45°F", "0–7°C"),
    (7.22, 15.56, "45–60°F", "7–16°C"),
    (15.56, 23.89, "60–75°F", "16–24°C"),
    (23.89, None, "75°F+", "24°C+"),
)

# Average trip speed buckets in mph
_SPEED_EDGES_MPH: tuple[tuple[float | None, float | None, str, str], ...] = (
    (None, 25.0, "<25 mph", "<40 km/h"),
    (25.0, 40.0, "25–40 mph", "40–64 km/h"),
    (40.0, 55.0, "40–55 mph", "64–89 km/h"),
    (55.0, 65.0, "55–65 mph", "89–105 km/h"),
    (65.0, None, "65+ mph", "105+ km/h"),
)


def _bucket_index(val: float, edges: tuple[tuple[float | None, float | None, str, str], ...]) -> int:
    for idx, (lo, hi, _, _) in enumerate(edges):
        if (lo is None or val >= lo) and (hi is None or val < hi):
            return idx
    return len(edges) - 1


def _build_efficiency_matrix(
    trips: list[dict[str, Any]],
    drive_records: list[dict[str, Any]],
    hv_cap_kwh: float = 77.4,
) -> dict[str, Any]:
    """Compute 1 Hz Temp x Instantaneous-Speed efficiency heatmap cells and trip bubble scatter."""
    cells: dict[tuple[int, int], dict[str, Any]] = {}
    used_1hz = False

    # Prefer 1 Hz per-speed-band buckets so highway speeds (55-65, 65+ mph) populate from mixed commutes
    for rec in drive_records:
        se = rec.get("spd_eff")
        if not isinstance(se, dict) or not se.get("b"):
            continue
        for row in se["b"]:
            if not isinstance(row, list) or len(row) < 5:
                continue
            ti, si, dist_mi, kwh, secs = int(row[0]), int(row[1]), float(row[2]), float(row[3]), int(row[4])
            if dist_mi <= 0.0:
                continue
            used_1hz = True
            b = cells.setdefault(
                (ti, si),
                {"temp_idx": ti, "speed_idx": si, "dist_mi": 0.0, "kwh": 0.0, "secs": 0, "trips": 0},
            )
            b["dist_mi"] += dist_mi
            b["kwh"] += kwh
            b["secs"] += secs
            b["trips"] += 1

    bubbles: list[dict[str, Any]] = []
    for t in trips:
        eff = t.get("mi_per_kwh")
        temp_c = t.get("avg_outside_temp_c")
        avg_mph = t.get("avg_speed_mph")
        dist_mi = float(t.get("distance_mi") or 0.0)
        used_kwh = float(t.get("energy_used_kwh") or 0.0)
        if eff is None or temp_c is None or avg_mph is None or avg_mph <= 1.0 or used_kwh <= 0.05:
            continue

        if not used_1hz:
            ti = _bucket_index(float(temp_c), _TEMP_EDGES_C)
            si = _bucket_index(float(avg_mph), _SPEED_EDGES_MPH)
            bucket = cells.setdefault(
                (ti, si),
                {"temp_idx": ti, "speed_idx": si, "dist_mi": 0.0, "kwh": 0.0, "secs": 0, "trips": 0},
            )
            bucket["dist_mi"] += dist_mi
            bucket["kwh"] += used_kwh
            bucket["secs"] += int(t.get("duration_sec") or 0)
            bucket["trips"] += 1

        bubbles.append(
            {
                "id": t["primary_session_id"],
                "t": t["started_ms"],
                "temp_c": round(float(temp_c), 1),
                "avg_mph": round(float(avg_mph), 1),
                "max_mph": round(float(t.get("max_speed_mph") or 0.0), 1),
                "mi_per_kwh": round(float(eff), 2),
                "distance_mi": round(dist_mi, 2),
                "energy_kwh": round(used_kwh, 2),
                "speed_class": t.get("speed_class", "city"),
            }
        )

    heatmap_cells: list[dict[str, Any]] = []
    min_dist = 1.0 if used_1hz else 0.25
    for (_ti, _si), b in sorted(cells.items()):
        # Require meaningful cruising distance (>= 1.0 mi on 1 Hz) to suppress ramp/outlier noise
        if b["dist_mi"] < min_dist or b["kwh"] <= 0.05:
            continue
        w_eff = round(b["dist_mi"] / b["kwh"], 2)
        if w_eff < 0.8 or w_eff > 8.0:
            continue
        # 70% usable window (80% -> 10% SoC) projected range
        est_range_70 = round(w_eff * hv_cap_kwh * 0.70, 0)
        heatmap_cells.append(
            {
                "temp_idx": b["temp_idx"],
                "speed_idx": b["speed_idx"],
                "mi_per_kwh": w_eff,
                "trips": b["trips"],
                "minutes": round(b["secs"] / 60.0, 1),
                "distance_mi": round(b["dist_mi"], 1),
                "est_range_70pct_mi": int(est_range_70),
            }
        )

    return {
        "mode": "1hz_speed_bands" if used_1hz else "trip_avg",
        "temp_labels_f": [e[2] for e in _TEMP_EDGES_C],
        "temp_labels_c": [e[3] for e in _TEMP_EDGES_C],
        "speed_labels_mph": [e[2] for e in _SPEED_EDGES_MPH],
        "speed_labels_kmh": [e[3] for e in _SPEED_EDGES_MPH],
        "cells": heatmap_cells,
        "bubbles": bubbles,
    }


def _build_comed_charging_heatmaps(
    price_pts: list[tuple[float, float]],
    primary_pts: list[tuple[float, float]],
    secondary_pts: list[tuple[float, float]],
    *,
    delivery_cents: float,
    now_ts: float,
    days: int,
) -> dict[str, Any]:
    """Build 7x24 Hour-of-Day x Day-of-Week ComEd rate & EVSE kWh draw heatmaps + 24h profile."""
    local_tz = datetime.now().astimezone().tzinfo or timezone.utc
    end_local = datetime.fromtimestamp(now_ts, tz=local_tz).replace(minute=0, second=0, microsecond=0) + timedelta(
        hours=1
    )
    total_hours = max(24, min(days * 24, 35 * 24))
    start_local = end_local - timedelta(hours=total_hours)

    rate_buckets: dict[tuple[int, int], list[float]] = {}
    kwh_buckets: dict[tuple[int, int], float] = {}
    hour_rates: dict[int, list[float]] = {h: [] for h in range(24)}
    hour_black: dict[int, float] = {h: 0.0 for h in range(24)}
    hour_white: dict[int, float] = {h: 0.0 for h in range(24)}

    cur = start_local
    while cur < end_local:
        nxt = cur + timedelta(hours=1)
        s_ts = cur.timestamp()
        e_ts = min(now_ts, nxt.timestamp())
        if e_ts > s_ts:
            dow = cur.weekday()  # 0=Mon..6=Sun
            hr = cur.hour
            avg_sup = _avg_price_in_window(price_pts, s_ts, e_ts)
            if avg_sup is not None:
                eff_rate = round(max(0.0, avg_sup + delivery_cents), 2)
                rate_buckets.setdefault((dow, hr), []).append(eff_rate)
                hour_rates[hr].append(eff_rate)
            p_kwh = _integrate_monotonic_energy_delta(primary_pts, s_ts, e_ts) or 0.0
            s_kwh = _integrate_monotonic_energy_delta(secondary_pts, s_ts, e_ts) or 0.0
            if p_kwh > 0 or s_kwh > 0:
                kwh_buckets[(dow, hr)] = kwh_buckets.get((dow, hr), 0.0) + p_kwh + s_kwh
                hour_black[hr] += p_kwh
                hour_white[hr] += s_kwh
        cur = nxt

    rate_grid: list[list[Any]] = []
    kwh_grid: list[list[Any]] = []
    for dow in range(7):
        for hr in range(24):
            r_vals = rate_buckets.get((dow, hr))
            if r_vals:
                rate_grid.append([hr, dow, round(sum(r_vals) / len(r_vals), 2)])
            k_val = round(kwh_buckets.get((dow, hr), 0.0), 2)
            kwh_grid.append([hr, dow, k_val])

    hourly_profile = []
    for hr in range(24):
        r_vals = hour_rates[hr]
        hourly_profile.append(
            {
                "hour": hr,
                "avg_rate_cents": round(sum(r_vals) / len(r_vals), 2) if r_vals else None,
                "black_kwh": round(hour_black[hr], 2),
                "white_kwh": round(hour_white[hr], 2),
                "total_kwh": round(hour_black[hr] + hour_white[hr], 2),
            }
        )

    return {
        "days_labels": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "rate_grid": rate_grid,
        "kwh_grid": kwh_grid,
        "hourly_profile": hourly_profile,
    }


def _build_b12_longitudinal(
    records: list[dict[str, Any]],
    b12_summary: dict[str, Any],
    bvm02_samples: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return daily 12V range + resting OCV summary and >=4h parked drain intervals."""
    drives, parks = _build_ibs_drives_and_parks(records)
    local_tz = datetime.now().astimezone().tzinfo or timezone.utc

    # 1. Daily 12V SoC min/max from drives + sessions
    daily_socs: dict[str, list[float]] = {}
    for d in drives:
        dk = datetime.fromtimestamp(d["start_ms"] / 1000.0, tz=local_tz).strftime("%Y-%m-%d")
        bucket = daily_socs.setdefault(dk, [])
        bucket.extend([d["v_start"], d["v_end"], d["v_min"]])
    for rec in records:
        ts = int(rec.get("ended_ms") or rec.get("started_ms") or 0)
        s12 = rec.get("min_12v_soc")
        if ts >= 1_577_836_800_000 and s12 is not None:
            dk = datetime.fromtimestamp(ts / 1000.0, tz=local_tz).strftime("%Y-%m-%d")
            daily_socs.setdefault(dk, []).append(float(s12))

    # 2. Daily cold-soak resting voltage from BVM02 (excluding drives/charges + 60m cooldown & >=13.2V)
    daily_ocv: dict[str, list[float]] = {}
    if bvm02_samples:
        _, all_active_wins = _build_active_windows(records)
        cooldown_wins = [(s, e + 60 * 60_000) for s, e in all_active_wins]
        for raw in bvm02_samples:
            if not isinstance(raw, dict):
                continue
            t_ms = int(raw.get("t") or 0)
            v = raw.get("v")
            if t_ms < 1_577_836_800_000 or not isinstance(v, (int, float)):
                continue
            vf = float(v)
            if vf < 10.5 or vf >= 13.2:
                continue
            in_cool = False
            for ws, we in cooldown_wins:
                if ws <= t_ms <= we:
                    in_cool = True
                    break
                if ws > t_ms:
                    break
            if not in_cool:
                dk = datetime.fromtimestamp(t_ms / 1000.0, tz=local_tz).strftime("%Y-%m-%d")
                daily_ocv.setdefault(dk, []).append(vf)

    all_days = sorted(set(daily_socs.keys()) | set(daily_ocv.keys()))
    daily_summary: list[dict[str, Any]] = []
    for dk in all_days:
        dt_noon = datetime.strptime(dk, "%Y-%m-%d").replace(hour=12, tzinfo=local_tz)
        s_vals = daily_socs.get(dk) or []
        o_vals = daily_ocv.get(dk) or []
        if not s_vals and not o_vals:
            continue
        daily_summary.append(
            {
                "date": dk,
                "label": dt_noon.strftime("%m/%d"),
                "t": int(dt_noon.timestamp() * 1000),
                "min_soc": round(min(s_vals), 0) if s_vals else None,
                "max_soc": round(max(s_vals), 0) if s_vals else None,
                "resting_ocv_v": round(statistics.median(o_vals), 2) if len(o_vals) >= 5 else None,
            }
        )

    # 3. Clean parked intervals >= 4h (eliminates noisy 1-2h +/-110%/day extrapolation spikes)
    overnight_parks: list[dict[str, Any]] = []
    for prev, cur in zip(drives, drives[1:]):
        hrs = max(0.0, (cur["start_s"] - prev["end_s"]) / 3600.0)
        if hrs < 4.0:
            continue
        hv_low = cur["hv"] is not None and cur["hv"] < 20.0
        if hv_low:
            continue
        delta = round(cur["v_start"] - prev["v_end"], 1)
        recharged = delta >= 1.0
        drain_day = 0.0 if recharged else round(max(0.0, (-delta / hrs) * 24.0), 1)
        end_dt = datetime.fromtimestamp(cur["start_ms"] / 1000.0, tz=local_tz)
        overnight_parks.append(
            {
                "t": cur["start_ms"],
                "label": end_dt.strftime("%m/%d %I:%M %p").lstrip("0"),
                "hours": round(hrs, 1),
                "v_start": round(prev["v_end"], 0),
                "v_end": round(cur["v_start"], 0),
                "delta_pct": delta,
                "drain_per_day": drain_day,
                "recharged": recharged,
            }
        )

    ibs = b12_summary.get("ibs") or {}
    return {
        "verdict": b12_summary.get("verdict"),
        "reasons": b12_summary.get("reasons") or [],
        "provisional": bool(b12_summary.get("provisional")),
        "drain_baseline": ibs.get("parked_drain_baseline_pct_day"),
        "daily": daily_summary,
        "overnight_parks": overnight_parks,
    }


def _build_bvm_event_bands(
    records: list[dict[str, Any]],
    start_ms: int | None,
    end_ms: int | None,
) -> list[dict[str, Any]]:
    """Return clipped drive & charge bands for ECharts markArea overlays on the 24/7 BVM02 chart."""
    bands: list[dict[str, Any]] = []
    for rec in records:
        kind = rec.get("kind")
        if kind not in ("drive", "charge"):
            continue
        s_ms = int(rec.get("started_ms") or 0)
        e_ms = int(rec.get("ended_ms") or 0)
        if s_ms < 1_577_836_800_000:
            continue
        if e_ms <= s_ms:
            e_ms = s_ms + max(60, int(rec.get("duration_sec") or 60)) * 1000
        if start_ms is not None and e_ms < start_ms:
            continue
        if end_ms is not None and s_ms > end_ms:
            continue
        cs = max(s_ms, start_ms) if start_ms is not None else s_ms
        ce = min(e_ms, end_ms) if end_ms is not None else e_ms
        if ce > cs:
            bands.append({"start_ms": cs, "end_ms": ce, "kind": kind})
    bands.sort(key=lambda b: b["start_ms"])
    # Merge adjacent same-kind segments within 5 min so rotated 30m chunks draw as one band
    merged: list[dict[str, Any]] = []
    for b in bands:
        if merged and merged[-1]["kind"] == b["kind"] and (b["start_ms"] - merged[-1]["end_ms"]) <= 300_000:
            merged[-1]["end_ms"] = max(merged[-1]["end_ms"], b["end_ms"])
        else:
            merged.append(b)
    return merged[-250:]


async def async_build_deep_analytics_payload(
    hass: Any,
    coord: Any,
    *,
    range_key: str = "30d",
    bvm_range_key: str = "7d",
    include_short: bool = False,
) -> dict[str, Any]:
    """Build all 5 rich ECharts datasets for the EV Lab tab off the event loop."""
    now_ts = time.time()
    days = _range_to_days(range_key)
    cutoff_ms = int((now_ts - days * 86400) * 1000) if days is not None else 0

    bvm_days = _range_to_days(bvm_range_key)
    bvm_start_ms: int | None = None
    if bvm_range_key.strip().lower() == "6h":
        bvm_start_ms = int((now_ts - 6 * 3600) * 1000)
    elif bvm_days is not None:
        bvm_start_ms = int((now_ts - bvm_days * 86400) * 1000)

    delivery_cents = coord.electricity_delivery_cents
    price_entity = coord.price_entity
    evse_primary = coord.evse_energy_entity
    evse_secondary = coord.secondary_evse_energy_entity

    current_supply_cents = 3.0
    if hass is not None and price_entity:
        val = _parse_float_state(hass.states.get(price_entity))
        if val is not None:
            current_supply_cents = val

    hist_days = min(days if days is not None else 30, 35)
    end_dt = datetime.fromtimestamp(now_ts, tz=timezone.utc)
    start_dt = end_dt - timedelta(days=hist_days)
    rec_series: dict[str, list[tuple[float, float]]] = {}
    rec_entity_ids = [e for e in (price_entity, evse_primary, evse_secondary) if e]
    if hass is not None and rec_entity_ids:
        try:
            from homeassistant.components.recorder import get_instance as get_recorder_instance

            rec_instance = get_recorder_instance(hass)
            rec_series = await rec_instance.async_add_executor_job(
                _fetch_recorder_series_sync, hass, rec_entity_ids, start_dt, end_dt
            )
        except Exception as err:
            _LOGGER.debug("Gen5W deep analytics recorder fetch skipped: %s", err)

    def _compute_sync() -> dict[str, Any]:
        if hasattr(coord.store, "ensure_12v_features_backfilled_sync"):
            coord.store.ensure_12v_features_backfilled_sync()
        if hasattr(coord.store, "ensure_speed_efficiency_backfilled_sync"):
            coord.store.ensure_speed_efficiency_backfilled_sync()
        all_records = coord.store.list_sessions(limit=500)
        trips_all = stitch_drive_sessions(all_records, store=coord.store, include_short=include_short)
        charges_all = stitch_charge_sessions(all_records, store=coord.store)

        trips = [t for t in trips_all if t["started_ms"] >= cutoff_ms]
        charges = [c for c in charges_all if c["started_ms"] >= cutoff_ms]

        price_pts = rec_series.get(price_entity, [])
        primary_pts = rec_series.get(evse_primary, [])
        secondary_pts = rec_series.get(evse_secondary, [])

        # Enrich charging sessions for Wall-to-Pack vs Outside Temp scatter
        wall_vs_temp: list[dict[str, Any]] = []
        for chg in charges:
            s_ts = chg["started_ms"] / 1000.0
            e_ts = max(s_ts + 60.0, chg["ended_ms"] / 1000.0)
            wall_kwh = _integrate_monotonic_energy_delta(primary_pts, s_ts - 180.0, e_ts + 180.0)
            avg_sup = _avg_price_in_window(price_pts, s_ts, e_ts)
            eff_rate = round(
                max(0.0, (avg_sup if avg_sup is not None else current_supply_cents) + delivery_cents), 2
            )
            pack_kwh = float(chg.get("energy_added_kwh") or 0.0)
            if wall_kwh is not None and wall_kwh >= 0.5 and pack_kwh > 0.2:
                eff_pct = round((pack_kwh / wall_kwh) * 100.0, 1)
                if 65.0 <= eff_pct <= 105.0:
                    wall_vs_temp.append(
                        {
                            "id": chg["primary_session_id"],
                            "t": chg["started_ms"],
                            "wall_kwh": round(wall_kwh, 2),
                            "pack_kwh": round(pack_kwh, 2),
                            "eff_pct": eff_pct,
                            "loss_kwh": round(max(0.0, wall_kwh - pack_kwh), 2),
                            "temp_c": chg.get("avg_outside_temp_c"),
                            "pack_temp_c": chg.get("pack_temp_min_c"),
                            "max_kw": chg.get("max_charge_kw"),
                            "avg_rate_cents": eff_rate,
                            "est_cost_usd": round(wall_kwh * eff_rate / 100.0, 2),
                        }
                    )

        veh = (coord.state or {}).get("vehicle") or {}
        hv_cap = float(veh.get("hv_capacity_kwh") or 77.4)

        bvm02_samples = coord.store.get_bvm02_samples() if hasattr(coord.store, "get_bvm02_samples") else []
        bvm02_meta = coord.store.get_bvm02_meta() if hasattr(coord.store, "get_bvm02_meta") else {}
        b12_summary = analyze_12v_health(
            all_records,
            coord.state,
            bvm02_samples=bvm02_samples,
            bvm02_meta=bvm02_meta,
            now_ts=now_ts,
            range_days=days,
            battery_type=getattr(coord, "battery_12v_type", "flooded"),
        )

        # 1. 24/7 BVM02 Timeline + shaded drive/charge event bands
        bvm_slice = slice_bvm02_window(
            all_records,
            bvm02_samples,
            bvm02_meta,
            coord.state,
            start_ms=bvm_start_ms,
            end_ms=None,
            max_points=1200,
        )
        bvm_slice["available"] = bool(b12_summary.get("bvm02_available"))
        bvm_slice["battery_type"] = b12_summary.get("battery_type", "flooded")
        bvm_slice["rest_watch_v"] = (b12_summary.get("bvm02") or {}).get("rest_watch_v")
        bvm_slice["event_bands"] = _build_bvm_event_bands(
            all_records,
            bvm_slice.get("start_ms"),
            bvm_slice.get("end_ms"),
        )
        bvm_slice["bvm_range"] = bvm_range_key

        # 2. Daily 12V Health Summary & >=4h Overnight Parks (filtered to range_key when bounded)
        b12_long = _build_b12_longitudinal(all_records, b12_summary, bvm02_samples=bvm02_samples)
        if cutoff_ms > 0:
            b12_long["daily"] = [x for x in b12_long["daily"] if x["t"] >= cutoff_ms]
            b12_long["overnight_parks"] = [x for x in b12_long["overnight_parks"] if x["t"] >= cutoff_ms]

        # 3. 1 Hz Temp x Speed Efficiency Matrix + Bubble Scatter
        drive_recs_in_range = [
            r for r in all_records
            if r.get("kind") == "drive" and int(r.get("started_ms") or 0) >= cutoff_ms
        ]
        eff_matrix = _build_efficiency_matrix(trips, drive_recs_in_range, hv_cap_kwh=hv_cap)

        # 4. ComEd Rate & Charging Lab
        comed_heat = _build_comed_charging_heatmaps(
            price_pts,
            primary_pts,
            secondary_pts,
            delivery_cents=delivery_cents,
            now_ts=now_ts,
            days=hist_days,
        )
        comed_heat["wall_vs_temp"] = wall_vs_temp
        comed_heat["delivery_cents"] = round(float(delivery_cents), 2)
        comed_heat["current_supply_cents"] = round(float(current_supply_cents), 2)

        # 5. Recent stitched trips list for the 1 Hz Trip Telemetry Oscilloscope selector
        scope_trips = [
            {
                "id": t["primary_session_id"],
                "segment_count": t["segment_count"],
                "started_ms": t["started_ms"],
                "ended_ms": t["ended_ms"],
                "duration_sec": t["duration_sec"],
                "distance_km": t["distance_km"],
                "distance_mi": t["distance_mi"],
                "mi_per_kwh": t["mi_per_kwh"],
                "energy_used_kwh": t["energy_used_kwh"],
                "avg_outside_temp_c": t["avg_outside_temp_c"],
                "pack_temp_min_c": t["pack_temp_min_c"],
                "max_speed_mph": t["max_speed_mph"],
                "speed_class": t["speed_class"],
            }
            for t in reversed(trips_all[-45:])
        ]

        return {
            "ok": True,
            "vehicle_id": coord.vehicle_id,
            "vehicle_name": coord.vehicle_name,
            "range": range_key,
            "bvm_range": bvm_range_key,
            "generated_at": int(now_ts),
            "bvm02_timeline": bvm_slice,
            "b12_longitudinal": b12_long,
            "efficiency_matrix": eff_matrix,
            "comed_charging_lab": comed_heat,
            "scope_trips": scope_trips,
        }

    if hass is not None:
        return await hass.async_add_executor_job(_compute_sync)
    return _compute_sync()


def load_stitched_trip_telemetry_sync(
    store: Any,
    session_id: str,
    *,
    max_points: int = 1200,
) -> dict[str, Any] | None:
    """Load and merge 1 Hz / 5 s telemetry across all contiguous segments of a stitched trip."""
    all_records = store.list_sessions(limit=500)
    trips = stitch_drive_sessions(all_records, store=None, include_short=True)
    target_trip = None
    for t in trips:
        if t["primary_session_id"] == session_id or session_id in (t.get("segment_ids") or []):
            target_trip = t
            break

    seg_ids = list(target_trip["segment_ids"]) if target_trip else [session_id]
    merged_series: list[dict[str, Any]] = []
    for sid in seg_ids:
        found = store.get_session_archive_path(sid)
        if not found:
            continue
        path, _ = found
        try:
            parsed = parse_telemetry_archive(path.read_bytes(), include_full_logs=False)
        except Exception:
            continue
        for pt in parsed.get("series") or []:
            if isinstance(pt, dict) and int(pt.get("t") or 0) >= 1_577_836_800_000:
                merged_series.append(pt)

    if not merged_series:
        return None

    merged_series.sort(key=lambda p: int(p["t"]))

    # Collapse per-second buckets so dyn (1 Hz) and ev (5 s) rows at the same timestamp combine cleanly
    by_sec: dict[int, dict[str, Any]] = {}
    for pt in merged_series:
        sec_key = int(pt["t"]) // 1000
        row = by_sec.setdefault(sec_key, {"t": sec_key * 1000})
        for k in ("spd", "kw", "soc", "s12", "pack_c", "out_c", "ac_w", "htr_w", "aux_w", "pdl", "brk"):
            if k in pt and pt[k] is not None:
                row[k] = pt[k]

    combined = [by_sec[k] for k in sorted(by_sec.keys())]

    # Forward-fill slow-changing EV sensors (SoC, 12V, pack_c, out_c, hvac watts) for smooth synced crosshairs
    last_vals: dict[str, Any] = {}
    for row in combined:
        for k in ("soc", "s12", "pack_c", "out_c", "ac_w", "htr_w", "aux_w"):
            if k in row:
                last_vals[k] = row[k]
            elif k in last_vals:
                row[k] = last_vals[k]
        ac = float(row.get("ac_w") or 0.0)
        htr = float(row.get("htr_w") or 0.0)
        aux = float(row.get("aux_w") or 0.0)
        if "ac_w" in row or "htr_w" in row:
            row["hvac_kw"] = round((ac + htr) / 1000.0, 2)
        if "aux_w" in row:
            row["aux_kw"] = round(aux / 1000.0, 2)

    # Compute summary stats on full resolution before optional downsampling
    kws = [float(r["kw"]) for r in combined if r.get("kw") is not None]
    spds = [float(r["spd"]) for r in combined if r.get("spd") is not None]
    hvacs = [float(r["hvac_kw"]) for r in combined if r.get("hvac_kw") is not None]
    peak_drive_kw = round(max((k for k in kws if k > 0), default=0.0), 1)
    peak_regen_kw = round(abs(min((k for k in kws if k < 0), default=0.0)), 1)
    avg_hvac_kw = round(statistics.mean(hvacs), 2) if hvacs else None
    max_spd_kmh = round(max(spds), 1) if spds else 0.0

    # Stride downsample if > max_points while always preserving first/last and local kw peaks
    cap = max(200, min(3000, int(max_points or 1200)))
    if len(combined) > cap:
        stride = max(1, len(combined) // cap)
        sampled: list[dict[str, Any]] = []
        for i in range(0, len(combined), stride):
            chunk = combined[i : i + stride]
            # Pick point with largest |kw| in chunk to preserve acceleration & regen spikes
            best = max(chunk, key=lambda r: abs(float(r.get("kw") or 0.0)))
            sampled.append(best)
        if sampled[-1]["t"] != combined[-1]["t"]:
            sampled.append(combined[-1])
        points = sampled
    else:
        points = combined

    return {
        "ok": True,
        "session_id": target_trip["primary_session_id"] if target_trip else session_id,
        "segment_count": len(seg_ids),
        "trip": target_trip,
        "raw_seconds": len(combined),
        "returned_points": len(points),
        "stats": {
            "peak_drive_kw": peak_drive_kw,
            "peak_regen_kw": peak_regen_kw,
            "avg_hvac_kw": avg_hvac_kw,
            "max_speed_kmh": max_spd_kmh,
        },
        "points": points,
    }
