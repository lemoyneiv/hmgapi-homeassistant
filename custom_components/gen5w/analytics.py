"""EV driving & charging analytics, segment stitching, and HA Recorder cost/efficiency enrichment."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import time
from typing import Any

from .battery_12v import analyze_12v_health
from .store import KM_TO_MI, parse_telemetry_archive

_LOGGER = logging.getLogger(__name__)

DEFAULT_WALL_EFFICIENCY = 0.90
MIN_VALID_TEMP_C = -39.5
MAX_VALID_TEMP_C = 70.0
MIN_REAL_DRIVE_MI = 0.3

# Cache healed outside temps for legacy index.json entries that stored the -40C CAN sentinel
_HEALED_TEMP_CACHE: dict[str, float | None] = {}


def _valid_temp_c(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        f = float(val)
        if MIN_VALID_TEMP_C < f <= MAX_VALID_TEMP_C:
            return f
    return None


def _valid_epoch_ms(val: Any) -> int:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 1_000_000_000_000:
        return int(val)
    return 0


def _heal_record_outside_temp(store: Any, rec: dict[str, Any]) -> float | None:
    """Return a valid ambient temp (C), healing legacy -40C sentinel records once from archive."""
    raw = rec.get("avg_outside_temp_c")
    valid = _valid_temp_c(raw)
    if valid is not None:
        return valid
    if raw is None:
        return None
    # Legacy index.json had <= -39.5 (CAN 0x00 sentinel); try re-reading once with new filter
    fname = str(rec.get("filename") or "")
    if not fname:
        return None
    if fname in _HEALED_TEMP_CACHE:
        return _HEALED_TEMP_CACHE[fname]
    rel = str(rec.get("rel_path") or "")
    if not rel:
        _HEALED_TEMP_CACHE[fname] = None
        return None
    path = store.archives_dir / rel
    if not path.is_file():
        _HEALED_TEMP_CACHE[fname] = None
        return None
    try:
        parsed = parse_telemetry_archive(path.read_bytes(), include_full_logs=False)
        healed = _valid_temp_c(parsed.get("avg_outside_temp_c"))
    except Exception:
        healed = None
    _HEALED_TEMP_CACHE[fname] = healed
    return healed


def stitch_drive_sessions(
    records: list[dict[str, Any]],
    store: Any | None = None,
    *,
    gap_ms: int = 120_000,
    min_distance_mi: float = MIN_REAL_DRIVE_MI,
    include_short: bool = False,
) -> list[dict[str, Any]]:
    """Stitch contiguous 30-min rotated drive archives into single logical trips."""
    drives = [
        r for r in records if r.get("kind") == "drive" and _valid_epoch_ms(r.get("started_ms")) > 0
    ]
    drives.sort(key=lambda r: _valid_epoch_ms(r.get("started_ms")))

    groups: list[list[dict[str, Any]]] = []
    for rec in drives:
        s_ms = _valid_epoch_ms(rec.get("started_ms"))
        if groups:
            prev = groups[-1][-1]
            prev_e = _valid_epoch_ms(prev.get("ended_ms")) or (
                _valid_epoch_ms(prev.get("started_ms")) + int(prev.get("duration_sec") or 0) * 1000
            )
            if -30_000 <= (s_ms - prev_e) <= gap_ms:
                groups[-1].append(rec)
                continue
        groups.append([rec])

    trips: list[dict[str, Any]] = []
    for grp in groups:
        first = grp[0]
        last = grp[-1]
        started_ms = _valid_epoch_ms(first.get("started_ms"))
        ended_ms = _valid_epoch_ms(last.get("ended_ms")) or (
            started_ms + sum(int(r.get("duration_sec") or 0) for r in grp) * 1000
        )
        duration_sec = sum(int(r.get("duration_sec") or 0) for r in grp)
        distance_km = round(sum(float(r.get("distance_km") or 0.0) for r in grp), 2)
        distance_mi = round(distance_km * KM_TO_MI, 2)
        energy_used_kwh = round(sum(float(r.get("energy_used_kwh") or 0.0) for r in grp), 3)

        if not include_short and distance_mi < min_distance_mi:
            continue

        socs_start = [r.get("hv_soc_start") for r in grp if r.get("hv_soc_start") is not None]
        socs_end = [r.get("hv_soc_end") for r in grp if r.get("hv_soc_end") is not None]
        hv_soc_start = socs_start[0] if socs_start else None
        hv_soc_end = socs_end[-1] if socs_end else None

        max_speed_kmh = round(max((float(r.get("max_speed_kmh") or 0.0) for r in grp), default=0.0), 1)
        min_12v_vals = [int(r["min_12v_soc"]) for r in grp if r.get("min_12v_soc") is not None]
        min_12v_soc = min(min_12v_vals) if min_12v_vals else None

        pack_temps = [float(r["pack_temp_min_c"]) for r in grp if r.get("pack_temp_min_c") is not None]
        pack_temp_min_c = round(min(pack_temps), 1) if pack_temps else None

        # Duration-weighted valid ambient temperature across segments
        t_num = 0.0
        t_den = 0.0
        for r in grp:
            ot = _heal_record_outside_temp(store, r) if store is not None else _valid_temp_c(r.get("avg_outside_temp_c"))
            if ot is not None:
                w = max(1.0, float(r.get("duration_sec") or 1))
                t_num += ot * w
                t_den += w
        avg_outside_temp_c = round(t_num / t_den, 1) if t_den > 0 else None

        mi_per_kwh = (
            round(distance_mi / energy_used_kwh, 2)
            if (energy_used_kwh > 0.05 and distance_mi > 0.1)
            else None
        )
        wh_per_mi = (
            round((energy_used_kwh * 1000.0) / distance_mi, 0)
            if (energy_used_kwh > 0.05 and distance_mi > 0.1)
            else None
        )
        avg_speed_mph = round(distance_mi / (duration_sec / 3600.0), 1) if duration_sec >= 30 else 0.0
        max_speed_mph = round(max_speed_kmh * KM_TO_MI, 1)
        speed_class = "highway" if max_speed_mph >= 55.0 else "city"

        trips.append(
            {
                "id": str(first.get("id") or ""),
                "primary_session_id": str(first.get("id") or ""),
                "segment_ids": [str(r.get("id") or "") for r in grp],
                "segment_count": len(grp),
                "started_ms": started_ms,
                "ended_ms": ended_ms,
                "duration_sec": duration_sec,
                "distance_km": distance_km,
                "distance_mi": distance_mi,
                "energy_used_kwh": energy_used_kwh,
                "mi_per_kwh": mi_per_kwh,
                "wh_per_mi": wh_per_mi,
                "hv_soc_start": hv_soc_start,
                "hv_soc_end": hv_soc_end,
                "max_speed_kmh": max_speed_kmh,
                "max_speed_mph": max_speed_mph,
                "avg_speed_mph": avg_speed_mph,
                "speed_class": speed_class,
                "avg_outside_temp_c": avg_outside_temp_c,
                "pack_temp_min_c": pack_temp_min_c,
                "min_12v_soc": min_12v_soc,
                "crash_count": sum(int(r.get("crash_count") or 0) for r in grp),
            }
        )
    return trips


def stitch_charge_sessions(
    records: list[dict[str, Any]],
    store: Any | None = None,
    *,
    gap_ms: int = 300_000,
) -> list[dict[str, Any]]:
    """Stitch contiguous 2-hour rotated charge segments into single logical charging sessions."""
    charges = [
        r for r in records if r.get("kind") == "charge" and _valid_epoch_ms(r.get("started_ms")) > 0
    ]
    charges.sort(key=lambda r: _valid_epoch_ms(r.get("started_ms")))

    groups: list[list[dict[str, Any]]] = []
    for rec in charges:
        s_ms = _valid_epoch_ms(rec.get("started_ms"))
        if groups:
            prev = groups[-1][-1]
            prev_e = _valid_epoch_ms(prev.get("ended_ms")) or (
                _valid_epoch_ms(prev.get("started_ms")) + int(prev.get("duration_sec") or 0) * 1000
            )
            if -30_000 <= (s_ms - prev_e) <= gap_ms:
                groups[-1].append(rec)
                continue
        groups.append([rec])

    sessions: list[dict[str, Any]] = []
    for grp in groups:
        first = grp[0]
        last = grp[-1]
        started_ms = _valid_epoch_ms(first.get("started_ms"))
        ended_ms = _valid_epoch_ms(last.get("ended_ms")) or (
            started_ms + sum(int(r.get("duration_sec") or 0) for r in grp) * 1000
        )
        duration_sec = sum(int(r.get("duration_sec") or 0) for r in grp)
        energy_added_kwh = round(sum(float(r.get("energy_added_kwh") or 0.0) for r in grp), 2)
        max_charge_kw = round(max((float(r.get("max_charge_kw") or 0.0) for r in grp), default=0.0), 1)

        socs_start = [r.get("hv_soc_start") for r in grp if r.get("hv_soc_start") is not None]
        socs_end = [r.get("hv_soc_end") for r in grp if r.get("hv_soc_end") is not None]
        hv_soc_start = socs_start[0] if socs_start else None
        hv_soc_end = socs_end[-1] if socs_end else None

        min_12v_vals = [int(r["min_12v_soc"]) for r in grp if r.get("min_12v_soc") is not None]
        min_12v_soc = min(min_12v_vals) if min_12v_vals else None

        pack_temps = [float(r["pack_temp_min_c"]) for r in grp if r.get("pack_temp_min_c") is not None]
        pack_temp_min_c = round(min(pack_temps), 1) if pack_temps else None

        t_vals = [
            _heal_record_outside_temp(store, r) if store is not None else _valid_temp_c(r.get("avg_outside_temp_c"))
            for r in grp
        ]
        valid_ts = [t for t in t_vals if t is not None]
        avg_outside_temp_c = round(sum(valid_ts) / len(valid_ts), 1) if valid_ts else None

        sessions.append(
            {
                "id": str(first.get("id") or ""),
                "primary_session_id": str(first.get("id") or ""),
                "segment_ids": [str(r.get("id") or "") for r in grp],
                "segment_count": len(grp),
                "started_ms": started_ms,
                "ended_ms": ended_ms,
                "duration_sec": duration_sec,
                "energy_added_kwh": energy_added_kwh,
                "max_charge_kw": max_charge_kw,
                "hv_soc_start": hv_soc_start,
                "hv_soc_end": hv_soc_end,
                "avg_outside_temp_c": avg_outside_temp_c,
                "pack_temp_min_c": pack_temp_min_c,
                "min_12v_soc": min_12v_soc,
                "wall_kwh": None,
                "wall_to_pack_pct": None,
                "avg_rate_cents": None,
                "est_cost_usd": None,
            }
        )
    return sessions


def compute_rollup_metrics(
    store: Any,
    live_state: dict[str, Any] | None,
    *,
    delivery_cents: float = 7.5,
    current_supply_cents: float | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Compute lightweight 30d/7d rollup metrics for native HA sensors (zero Recorder I/O)."""
    eff_now = time.time() if now_ts is None else float(now_ts)
    cutoff_30d_ms = int((eff_now - 30 * 86400) * 1000)
    cutoff_7d_ms = int((eff_now - 7 * 86400) * 1000)

    all_records = store.list_sessions(limit=500)
    trips_all = stitch_drive_sessions(all_records, store=None, include_short=False)
    trips_30d = [t for t in trips_all if t["started_ms"] >= cutoff_30d_ms]

    raw_dist_30d_mi = sum(t["distance_mi"] for t in trips_30d)
    raw_energy_30d_kwh = sum(t["energy_used_kwh"] for t in trips_30d)
    dist_30d_mi = round(raw_dist_30d_mi, 1)
    energy_30d_kwh = round(raw_energy_30d_kwh, 2)
    avg_eff_30d = (
        round(raw_dist_30d_mi / raw_energy_30d_kwh, 2)
        if (raw_energy_30d_kwh > 0.05 and raw_dist_30d_mi > 0.1)
        else None
    )

    supply = current_supply_cents if current_supply_cents is not None else 3.0
    eff_rate_cents = max(0.0, float(supply) + float(delivery_cents))
    est_wall_kwh_30d = energy_30d_kwh / DEFAULT_WALL_EFFICIENCY if energy_30d_kwh > 0 else 0.0
    est_cost_30d_usd = round(est_wall_kwh_30d * eff_rate_cents / 100.0, 2) if energy_30d_kwh > 0 else 0.0
    est_cost_per_mile_cents = (
        round((est_cost_30d_usd * 100.0) / dist_30d_mi, 2) if dist_30d_mi > 0.1 else None
    )

    s12_vals: list[int] = []
    for rec in all_records:
        ts_ms = _valid_epoch_ms(rec.get("ended_ms")) or _valid_epoch_ms(rec.get("started_ms"))
        if ts_ms >= cutoff_7d_ms and rec.get("min_12v_soc") is not None:
            s12_vals.append(int(rec["min_12v_soc"]))
    veh = (live_state or {}).get("vehicle") if isinstance(live_state, dict) else {}
    if isinstance(veh, dict) and isinstance(veh.get("soc_12v"), (int, float)) and veh["soc_12v"] > 0:
        s12_vals.append(int(round(veh["soc_12v"])))
    min_12v_7d = min(s12_vals) if s12_vals else None

    return {
        "avg_efficiency_30d_mi_kwh": avg_eff_30d,
        "distance_30d_mi": dist_30d_mi,
        "energy_used_30d_kwh": energy_30d_kwh,
        "trip_count_30d": len(trips_30d),
        "est_driving_cost_30d_usd": est_cost_30d_usd,
        "est_cost_per_mile_cents": est_cost_per_mile_cents,
        "effective_rate_cents": round(eff_rate_cents, 2),
        "delivery_cents": round(float(delivery_cents), 2),
        "min_12v_7d_pct": min_12v_7d,
    }


def _parse_float_state(state_obj: Any) -> float | None:
    try:
        raw = getattr(state_obj, "state", None)
        if raw in (None, "", "unknown", "unavailable"):
            return None
        return float(raw)
    except (TypeError, ValueError):
        return None


def _integrate_monotonic_energy_delta(
    points: list[tuple[float, float]],
    start_ts: float,
    end_ts: float,
) -> float | None:
    """Sum positive increments of a daily-resetting kWh meter across [start_ts, end_ts]."""
    if not points:
        return None
    # Include the last known value right before start_ts as baseline
    prev_val: float | None = None
    in_window: list[tuple[float, float]] = []
    for ts, val in points:
        if ts < start_ts:
            prev_val = val
        elif ts <= end_ts:
            in_window.append((ts, val))
        else:
            break
    if not in_window:
        return None

    total = 0.0
    cur_prev = prev_val
    for _ts, val in in_window:
        if cur_prev is not None:
            if val >= cur_prev:
                total += val - cur_prev
                cur_prev = val
            elif cur_prev >= 1.0 and val < (cur_prev * 0.35):
                # Genuine midnight reset (energy_today rolled back near 0)
                total += val
                cur_prev = val
            # Otherwise ignore minor meter rounding/jitter dips and hold high-water mark
        else:
            cur_prev = val
    return round(total, 3) if total > 0.0 else None


def _avg_price_in_window(
    price_points: list[tuple[float, float]],
    start_ts: float,
    end_ts: float,
) -> float | None:
    """Return time-weighted average supply price (c/kWh) across [start_ts, end_ts]."""
    if not price_points:
        return None
    last_before: float | None = None
    window: list[tuple[float, float]] = []
    for ts, val in price_points:
        if ts <= start_ts:
            last_before = val
        elif ts < end_ts:
            window.append((ts, val))
        else:
            break
    if last_before is None and not window:
        return None

    cur_ts = start_ts
    cur_val = last_before if last_before is not None else window[0][1]
    weighted = 0.0
    total_dur = 0.0
    for ts, val in window:
        dt = max(0.0, ts - cur_ts)
        weighted += cur_val * dt
        total_dur += dt
        cur_ts = ts
        cur_val = val
    tail_dt = max(0.0, end_ts - cur_ts)
    weighted += cur_val * tail_dt
    total_dur += tail_dt
    return round(weighted / total_dur, 2) if total_dur > 0 else round(cur_val, 2)


def _compute_daily_evse_breakdown(
    primary_pts: list[tuple[float, float]],
    secondary_pts: list[tuple[float, float]],
    price_pts: list[tuple[float, float]],
    *,
    delivery_cents: float,
    fallback_supply_cents: float,
    days: int,
    now_ts: float,
) -> list[dict[str, Any]]:
    """Aggregate daily wall kWh and estimated ComEd supply+delivery cost for primary & secondary EVSEs."""
    local_tz = datetime.now().astimezone().tzinfo or timezone.utc
    today_local = datetime.fromtimestamp(now_ts, tz=local_tz).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    out: list[dict[str, Any]] = []
    for offset in range(days - 1, -1, -1):
        day_start = today_local - timedelta(days=offset)
        day_end = day_start + timedelta(days=1)
        s_ts = day_start.timestamp()
        e_ts = min(now_ts, day_end.timestamp())
        if e_ts <= s_ts:
            continue
        p_kwh = _integrate_monotonic_energy_delta(primary_pts, s_ts, e_ts) or 0.0
        s_kwh = _integrate_monotonic_energy_delta(secondary_pts, s_ts, e_ts) or 0.0
        tot_kwh = round(p_kwh + s_kwh, 2)
        avg_sup = _avg_price_in_window(price_pts, s_ts, e_ts)
        eff_rate = max(0.0, (avg_sup if avg_sup is not None else fallback_supply_cents) + delivery_cents)
        cost_usd = round(tot_kwh * eff_rate / 100.0, 2)
        out.append(
            {
                "date": day_start.strftime("%Y-%m-%d"),
                "label": day_start.strftime("%m/%d"),
                "primary_kwh": round(p_kwh, 2),
                "secondary_kwh": round(s_kwh, 2),
                "total_kwh": tot_kwh,
                "avg_rate_cents": round(eff_rate, 2),
                "est_cost_usd": cost_usd,
            }
        )
    return out


def _range_to_days(range_key: str) -> int | None:
    rk = (range_key or "30d").strip().lower()
    if rk in ("24h", "1d"):
        return 1
    if rk == "3d":
        return 3
    if rk == "7d":
        return 7
    if rk == "14d":
        return 14
    if rk == "30d":
        return 30
    if rk == "90d":
        return 90
    return None


def _fetch_recorder_series_sync(
    hass: Any,
    entity_ids: list[str],
    start_dt: datetime,
    end_dt: datetime,
) -> dict[str, list[tuple[float, float]]]:
    """Read numeric state history from HA Recorder (gracefully returns empty dict if unavailable)."""
    clean_ids = [e for e in entity_ids if e]
    if hass is None or not clean_ids:
        return {}
    try:
        from homeassistant.components.recorder import history as recorder_history

        raw = recorder_history.get_significant_states(
            hass,
            start_dt,
            end_dt,
            entity_ids=clean_ids,
            include_start_time_state=True,
            significant_changes_only=False,
            minimal_response=False,
        )
    except Exception as err:
        _LOGGER.debug("Gen5W analytics recorder history fetch skipped: %s", err)
        return {}

    result: dict[str, list[tuple[float, float]]] = {}
    for eid, states in (raw or {}).items():
        pts: list[tuple[float, float]] = []
        for st in states or []:
            val = _parse_float_state(st)
            if val is None:
                continue
            dt = getattr(st, "last_updated", None) or getattr(st, "last_changed", None)
            if dt is not None:
                pts.append((dt.timestamp(), val))
        pts.sort(key=lambda x: x[0])
        result[eid] = pts
    return result


async def async_build_analytics_payload(
    hass: Any,
    coord: Any,
    *,
    range_key: str = "30d",
    include_short: bool = False,
) -> dict[str, Any]:
    """Build the full EV Analytics payload for the dashboard tab (executes disk/Recorder I/O off-loop)."""
    now_ts = time.time()
    days = _range_to_days(range_key)
    cutoff_ms = int((now_ts - days * 86400) * 1000) if days is not None else 0

    delivery_cents = coord.electricity_delivery_cents
    price_entity = coord.price_entity
    evse_primary = coord.evse_energy_entity
    evse_secondary = coord.secondary_evse_energy_entity

    current_supply_cents = 3.0
    if hass is not None and price_entity:
        st = hass.states.get(price_entity)
        val = _parse_float_state(st)
        if val is not None:
            current_supply_cents = val

    # Query HA Recorder using its dedicated DB executor (required by HA 2026+ frame helper)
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
            _LOGGER.debug("Gen5W analytics recorder executor fetch skipped: %s", err)

    def _compute_sync() -> dict[str, Any]:
        all_records = coord.store.list_sessions(limit=500)
        trips_all = stitch_drive_sessions(all_records, store=coord.store, include_short=include_short)
        charges_all = stitch_charge_sessions(all_records, store=coord.store)

        trips = [t for t in trips_all if t["started_ms"] >= cutoff_ms]
        charges = [c for c in charges_all if c["started_ms"] >= cutoff_ms]

        price_pts = rec_series.get(price_entity, [])
        primary_pts = rec_series.get(evse_primary, [])
        secondary_pts = rec_series.get(evse_secondary, [])

        # Enrich stitched charging sessions with Emporia wall kWh + ComEd supply+delivery cost
        matched_wall_kwh = 0.0
        matched_pack_kwh = 0.0
        total_charge_cost_usd = 0.0
        weighted_rate_num = 0.0
        weighted_rate_den = 0.0

        for chg in charges:
            s_ts = chg["started_ms"] / 1000.0
            e_ts = max(s_ts + 60.0, chg["ended_ms"] / 1000.0)
            wall_kwh = _integrate_monotonic_energy_delta(primary_pts, s_ts - 180.0, e_ts + 180.0)
            avg_sup = _avg_price_in_window(price_pts, s_ts, e_ts)
            eff_rate = max(
                0.0,
                (avg_sup if avg_sup is not None else current_supply_cents) + delivery_cents,
            )
            chg["avg_rate_cents"] = round(eff_rate, 2)

            pack_kwh = float(chg.get("energy_added_kwh") or 0.0)
            if wall_kwh is not None and wall_kwh >= 0.4 and pack_kwh > 0.1:
                eff_pct = round((pack_kwh / wall_kwh) * 100.0, 1)
                if 70.0 <= eff_pct <= 105.0:
                    chg["wall_kwh"] = round(wall_kwh, 2)
                    chg["wall_to_pack_pct"] = eff_pct
                    matched_wall_kwh += wall_kwh
                    matched_pack_kwh += pack_kwh
                    cost_basis = wall_kwh
                else:
                    cost_basis = pack_kwh / DEFAULT_WALL_EFFICIENCY
            else:
                cost_basis = pack_kwh / DEFAULT_WALL_EFFICIENCY

            cost_usd = round(cost_basis * eff_rate / 100.0, 2)
            chg["est_cost_usd"] = cost_usd
            total_charge_cost_usd += cost_usd
            if cost_basis > 0:
                weighted_rate_num += eff_rate * cost_basis
                weighted_rate_den += cost_basis

        avg_wall_to_pack_pct = (
            round((matched_pack_kwh / matched_wall_kwh) * 100.0, 1) if matched_wall_kwh > 0.5 else None
        )
        eff_wall_ratio = (avg_wall_to_pack_pct / 100.0) if avg_wall_to_pack_pct else DEFAULT_WALL_EFFICIENCY
        avg_eff_rate_cents = (
            round(weighted_rate_num / weighted_rate_den, 2)
            if weighted_rate_den > 0
            else round(max(0.0, current_supply_cents + delivery_cents), 2)
        )

        # Driving KPIs
        total_dist_km = round(sum(t["distance_km"] for t in trips), 2)
        total_dist_mi = round(sum(t["distance_mi"] for t in trips), 2)
        total_energy_used_kwh = round(sum(t["energy_used_kwh"] for t in trips), 2)
        avg_mi_per_kwh = (
            round(total_dist_mi / total_energy_used_kwh, 2)
            if (total_energy_used_kwh > 0.05 and total_dist_mi > 0.1)
            else None
        )
        avg_wh_per_mi = (
            round((total_energy_used_kwh * 1000.0) / total_dist_mi, 0)
            if (total_energy_used_kwh > 0.05 and total_dist_mi > 0.1)
            else None
        )
        est_drive_wall_kwh = total_energy_used_kwh / eff_wall_ratio if total_energy_used_kwh > 0 else 0.0
        est_driving_cost_usd = round(est_drive_wall_kwh * avg_eff_rate_cents / 100.0, 2)
        est_cost_per_mile_cents = (
            round((est_driving_cost_usd * 100.0) / total_dist_mi, 2) if total_dist_mi > 0.1 else None
        )

        # Battery & 12V health time series across all sessions in range
        health_series: list[dict[str, Any]] = []
        recent_records = [
            r
            for r in reversed(all_records)
            if (_valid_epoch_ms(r.get("ended_ms")) or _valid_epoch_ms(r.get("started_ms"))) >= cutoff_ms
        ]
        for rec in recent_records:
            ts_ms = _valid_epoch_ms(rec.get("ended_ms")) or _valid_epoch_ms(rec.get("started_ms"))
            s12 = rec.get("min_12v_soc")
            pk_c = rec.get("pack_temp_min_c")
            out_c = _heal_record_outside_temp(coord.store, rec)
            if s12 is None and pk_c is None:
                continue
            health_series.append(
                {
                    "t": ts_ms,
                    "kind": rec.get("kind"),
                    "min_12v_soc": int(s12) if s12 is not None else None,
                    "pack_temp_min_c": float(pk_c) if pk_c is not None else None,
                    "outside_temp_c": out_c,
                }
            )

        veh = (coord.state or {}).get("vehicle") or {}
        s12_period = [p["min_12v_soc"] for p in health_series if p["min_12v_soc"] is not None]
        if isinstance(veh.get("soc_12v"), (int, float)) and veh["soc_12v"] > 0:
            s12_period.append(int(round(veh["soc_12v"])))
        pk_period = [p["pack_temp_min_c"] for p in health_series if p["pack_temp_min_c"] is not None]

        daily_days = min(days if days is not None else 14, 30)
        daily_charging = _compute_daily_evse_breakdown(
            primary_pts,
            secondary_pts,
            price_pts,
            delivery_cents=delivery_cents,
            fallback_supply_cents=current_supply_cents,
            days=daily_days,
            now_ts=now_ts,
        )

        # Efficiency vs outside temp scatter points
        temp_scatter = [
            {
                "id": t["primary_session_id"],
                "t": t["started_ms"],
                "temp_c": t["avg_outside_temp_c"],
                "mi_per_kwh": t["mi_per_kwh"],
                "distance_mi": t["distance_mi"],
                "max_speed_mph": t["max_speed_mph"],
                "speed_class": t["speed_class"],
            }
            for t in trips
            if t["avg_outside_temp_c"] is not None and t["mi_per_kwh"] is not None
        ]

        # Ensure pre-existing drive archives have compact 12V IBS features backfilled once
        if hasattr(coord.store, "ensure_12v_features_backfilled_sync"):
            coord.store.ensure_12v_features_backfilled_sync()
        bvm02_samples = coord.store.get_bvm02_samples() if hasattr(coord.store, "get_bvm02_samples") else []
        bvm02_meta = coord.store.get_bvm02_meta() if hasattr(coord.store, "get_bvm02_meta") else {}
        battery_12v = analyze_12v_health(
            coord.store.list_sessions(limit=500),
            coord.state,
            bvm02_samples=bvm02_samples,
            bvm02_meta=bvm02_meta,
            now_ts=now_ts,
            range_days=days,
            battery_type=getattr(coord, "battery_12v_type", "flooded"),
        )
        bvm_info = battery_12v.get("bvm02") or {}

        return {
            "ok": True,
            "vehicle_id": coord.vehicle_id,
            "vehicle_name": coord.vehicle_name,
            "range": range_key,
            "generated_at": int(now_ts),
            "pricing": {
                "price_entity": price_entity,
                "current_supply_cents": round(current_supply_cents, 2),
                "delivery_cents": round(delivery_cents, 2),
                "effective_rate_cents": avg_eff_rate_cents,
                "evse_primary_entity": evse_primary,
                "evse_secondary_entity": evse_secondary,
            },
            "kpis": {
                "trip_count": len(trips),
                "total_distance_km": total_dist_km,
                "total_distance_mi": total_dist_mi,
                "total_energy_used_kwh": total_energy_used_kwh,
                "avg_mi_per_kwh": avg_mi_per_kwh,
                "avg_wh_per_mi": avg_wh_per_mi,
                "est_driving_cost_usd": est_driving_cost_usd,
                "est_cost_per_mile_cents": est_cost_per_mile_cents,
                "charge_count": len(charges),
                "total_energy_added_kwh": round(sum(c["energy_added_kwh"] for c in charges), 2),
                "total_charge_cost_usd": round(total_charge_cost_usd, 2),
                "avg_wall_to_pack_pct": avg_wall_to_pack_pct,
                "hv_soh": veh.get("hv_soh"),
                "hv_soc": veh.get("hv_soc"),
                "hv_energy_kwh": veh.get("hv_energy_kwh"),
                "hv_capacity_kwh": veh.get("hv_capacity_kwh"),
                "pack_temp_min_c": round(min(pk_period), 1) if pk_period else veh.get("hv_pack_temp_min_c"),
                "pack_temp_max_c": round(max(pk_period), 1) if pk_period else veh.get("hv_pack_temp_min_c"),
                "current_12v_soc": veh.get("soc_12v"),
                "min_12v_soc": min(s12_period) if s12_period else None,
                "battery_12v_verdict": battery_12v.get("verdict"),
                "bvm02_voltage_v": bvm_info.get("live_voltage_v"),
                "bvm02_resting_ocv_v": bvm_info.get("resting_ocv_7d_v"),
                "bvm02_topups_7d": bvm_info.get("topups_7d") if battery_12v.get("bvm02_available") else None,
            },
            "battery_12v": battery_12v,
            "trips": list(reversed(trips)),
            "charges": list(reversed(charges)),
            "temp_scatter": temp_scatter,
            "health_series": health_series,
            "daily_charging": daily_charging,
        }

    if hass is not None:
        return await hass.async_add_executor_job(_compute_sync)
    return _compute_sync()
