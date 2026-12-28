"""12V auxiliary battery degradation heuristics (IBS + optional 24/7 BVM02 voltage analysis).

IBS drive/park degradation heuristics (charge acceptance, long-drive ceiling, parked drain
with <20% HV exclusion, robust median/MAD baseline vs 7-day z-score verdict, and jump
filtering) are ported from zpoon/gen5w-BatteryWatchdog (tools/analyze.py, MIT License,
Copyright (c) zpoon), extended here with IBS sensor fault escalation, parked collapse
tracking, and optional 24/7 BVM02 BLE terminal voltage analytics (parked ICCU top-up
pulse counting, cold-soak resting OCV, IBS-vs-OCV drift, and drive charging checks).
"""

from __future__ import annotations

import math
import statistics
import time
from typing import Any

# Ported BatteryWatchdog constants (zpoon/gen5w-BatteryWatchdog, MIT)
MIN_OFF_S = 600          # stops shorter than 10 min continue the same logical drive
EARLY_MIN = 15           # early drive charge-acceptance window
CEILING_MIN = 30         # drives >= 30 min count toward 12V SoC ceiling
BASELINE_DAYS = 14       # first 14 days establish car's own baseline
JUMP_PTS = 8.0           # single-step SoC jump >= 8 pts indicates IBS recalibration
COLLAPSE_SOC_FLOOR = 20.0
COLLAPSE_DROP_PTS = 50.0

# BVM02 12V terminal voltage thresholds (scaled 2x automatically if is_24v=True)
BVM02_TOPUP_VOLTS = 13.80
BVM02_REST_MAX_VOLTS = 13.20
BVM02_ACTIVE_PAD_MS = 5 * 60_000
BVM02_PULSE_GAP_MS = 6 * 60_000
BVM02_TOPUP_MIN_DURATION_MIN = 6
BVM02_TOPUP_MIN_SAMPLES = 3
BVM02_REST_COOLDOWN_MS = 60 * 60_000
BVM02_REST_TROUGH_WINDOW_MS = 15 * 60_000
BVM02_REST_TROUGH_MIN_SPAN_MS = 8 * 60_000
BVM02_REST_TROUGH_MIN_SAMPLES = 5
BVM02_REST_WATCH_V = 12.10
BVM02_REST_CHECK_V = 11.80
BVM02_REST_MED_WATCH_V = 12.20
BVM02_REST_MED_CHECK_V = 11.95
# E-GMP ICCU LDC intentionally floats at ~12.8-13.2V once the 12V battery nears full SoC
# during a drive; genuine LDC charging faults pull driving median below 12.65V / 12.45V.
BVM02_DRIVE_WATCH_LOW_V = 12.65
BVM02_DRIVE_CHECK_LOW_V = 12.45
BVM02_DRIVE_LOW_V = BVM02_DRIVE_CHECK_LOW_V
BVM02_DRIVE_HIGH_V = 15.30
BVM02_TOPUP_WATCH_PER_DAY = 2.0
BVM02_TOPUP_CHECK_PER_DAY = 4.0
BVM02_TOPUP_WATCH_24H = 3
BVM02_TOPUP_CHECK_24H = 6
BVM02_DRIFT_WARN_PTS = 15.0

MIN_VALID_EPOCH_MS = 1_577_836_800_000  # 2020-01-01T00:00:00Z
B12_FEATURE_VERSION = 1

# Piecewise 12V resting OCV -> SoC% curves by battery chemistry
_OCV_CURVE_FLOODED: tuple[tuple[float, float], ...] = (
    (10.50, 0.0),
    (11.30, 10.0),
    (11.60, 20.0),
    (11.90, 40.0),
    (12.10, 50.0),
    (12.20, 60.0),
    (12.30, 70.0),
    (12.40, 80.0),
    (12.50, 90.0),
    (12.60, 95.0),
    (12.70, 100.0),
)
_OCV_CURVE_AGM: tuple[tuple[float, float], ...] = (
    (10.80, 0.0),
    (11.50, 10.0),
    (11.80, 20.0),
    (12.05, 40.0),
    (12.20, 50.0),
    (12.32, 60.0),
    (12.44, 70.0),
    (12.56, 80.0),
    (12.70, 90.0),
    (12.78, 95.0),
    (12.86, 100.0),
)
_OCV_CURVE_LIFEPO4: tuple[tuple[float, float], ...] = (
    (10.00, 0.0),
    (12.00, 10.0),
    (12.80, 20.0),
    (13.00, 30.0),
    (13.10, 40.0),
    (13.15, 50.0),
    (13.20, 70.0),
    (13.30, 90.0),
    (13.40, 99.0),
    (13.60, 100.0),
)
_OCV_CURVE_12V = _OCV_CURVE_FLOODED
_OCV_CURVES_12V: dict[str, tuple[tuple[float, float], ...]] = {
    "flooded": _OCV_CURVE_FLOODED,
    "agm": _OCV_CURVE_AGM,
    "lifepo4": _OCV_CURVE_LIFEPO4,
}
# (min_watch_v, min_check_v, med_watch_v, med_check_v, rest_max_v)
_REST_THRESHOLDS_12V: dict[str, tuple[float, float, float, float, float]] = {
    "flooded": (BVM02_REST_WATCH_V, BVM02_REST_CHECK_V, BVM02_REST_MED_WATCH_V, BVM02_REST_MED_CHECK_V, BVM02_REST_MAX_VOLTS),
    "agm": (12.20, 11.90, 12.30, 12.05, 13.25),
    "lifepo4": (12.90, 12.60, 13.00, 12.75, 13.65),
}


def normalize_battery_12v_type(battery_type: str | None) -> str:
    raw = str(battery_type or "flooded").strip().lower()
    return raw if raw in _OCV_CURVES_12V else "flooded"


def estimate_soc_from_ocv(
    volts: float,
    *,
    is_24v: bool = False,
    battery_type: str = "flooded",
) -> float:
    """Estimate 12V SoC% from resting open-circuit terminal voltage for the configured chemistry."""
    curve = _OCV_CURVES_12V.get(normalize_battery_12v_type(battery_type), _OCV_CURVE_FLOODED)
    v = float(volts) / 2.0 if is_24v else float(volts)
    if v <= curve[0][0]:
        return 0.0
    if v >= curve[-1][0]:
        return 100.0
    for (v0, p0), (v1, p1) in zip(curve, curve[1:]):
        if v0 <= v <= v1:
            frac = (v - v0) / (v1 - v0)
            return round(p0 + frac * (p1 - p0), 1)
    return 100.0


def _opt_float(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and not math.isnan(float(val)):
        return float(val)
    return None


def _opt_int(val: Any) -> int | None:
    f = _opt_float(val)
    return int(round(f)) if f is not None else None


def _compute_early_slope(pts_s: list[tuple[float, float]]) -> float | None:
    """Ordinary least squares slope (pts / 10 min) over the first EARLY_MIN minutes."""
    if len(pts_s) < 3:
        return None
    t0 = pts_s[0][0]
    early = [(t, p) for t, p in pts_s if (t - t0) <= EARLY_MIN * 60.0]
    if len(early) < 3 or (early[-1][0] - t0) < 5.0 * 60.0:
        return None
    xs = [(t - t0) / 600.0 for t, _ in early]
    ys = [p for _, p in early]
    mx = statistics.mean(xs)
    my = statistics.mean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx <= 0.0:
        return None
    return round(sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx, 2)


def extract_archive_12v_features(
    driving_rows: list[dict[str, Any]],
    started_ms: int,
    ended_ms: int,
) -> dict[str, Any]:
    """Extract compact 12V IBS features and 1-minute SoC samples from driving.ndjson rows."""
    raw_pts: list[tuple[int, int]] = []
    b12_error = False
    b12_invalid = False
    b12_state: int | None = None
    saver_12v: bool | None = None

    for row in driving_rows:
        if not isinstance(row, dict):
            continue
        ts_ms = _opt_int(row.get("t")) or 0
        s12 = _opt_float(row.get("soc12v"))
        if s12 is None:
            s12 = _opt_float(row.get("s12"))
        if s12 is not None and 1.0 <= s12 <= 100.0 and ts_ms >= MIN_VALID_EPOCH_MS:
            raw_pts.append((ts_ms, int(round(s12))))

        err = _opt_int(row.get("b12Err"))
        if err is not None and err > 0:
            b12_error = True
        inv = _opt_int(row.get("b12Inv"))
        if inv is not None and inv > 0:
            b12_invalid = True
        st = _opt_int(row.get("b12St"))
        if st is not None and st >= 0:
            b12_state = st
        sav = _opt_int(row.get("sav12v"))
        if sav is not None and sav >= 0:
            saver_12v = sav > 0

    raw_pts.sort(key=lambda x: x[0])

    # Downsample to 1-minute buckets while always preserving first and last point cleanly
    samples_1m: list[list[int]] = []
    last_bucket = -1
    for idx, (ts_ms, s12) in enumerate(raw_pts):
        bucket = ts_ms // 60_000
        if idx == 0 or idx == len(raw_pts) - 1 or bucket != last_bucket:
            if samples_1m and (samples_1m[-1][0] // 60_000) == bucket and idx == len(raw_pts) - 1:
                samples_1m[-1] = [ts_ms, s12]
            else:
                samples_1m.append([ts_ms, s12])
            last_bucket = bucket

    pts_s = [(t / 1000.0, float(p)) for t, p in raw_pts]
    dur_min = (pts_s[-1][0] - pts_s[0][0]) / 60.0 if len(pts_s) >= 2 else max(0.0, (ended_ms - started_ms) / 60_000.0)
    jumps = sum(1 for a, b in zip(raw_pts, raw_pts[1:]) if abs(b[1] - a[1]) >= JUMP_PTS)
    early_slope = _compute_early_slope(pts_s)
    ceiling = max(p for _, p in raw_pts) if (raw_pts and dur_min >= CEILING_MIN) else None

    return {
        "b12_v": B12_FEATURE_VERSION,
        "soc_12v_start": raw_pts[0][1] if raw_pts else None,
        "soc_12v_end": raw_pts[-1][1] if raw_pts else None,
        "soc_12v_min": min(p for _, p in raw_pts) if raw_pts else None,
        "soc_12v_max": max(p for _, p in raw_pts) if raw_pts else None,
        "soc_12v_early_slope": early_slope,
        "soc_12v_ceiling": ceiling,
        "soc_12v_jumps": jumps,
        "b12_sensor_error": b12_error,
        "b12_sensor_invalid": b12_invalid,
        "b12_sensor_state": b12_state,
        "saver_12v": saver_12v,
        "samples_1m": samples_1m,
    }


def _robust(values: list[float | None]) -> tuple[float, float] | None:
    """Return (median, max(MAD, 0.5)) when >= 3 non-null samples exist (BatteryWatchdog)."""
    v = [float(x) for x in values if x is not None]
    if len(v) < 3:
        return None
    med = statistics.median(v)
    mad = statistics.median([abs(x - med) for x in v]) or 0.5
    return med, max(mad, 0.5)


def _robust_z(x: float | None, base: tuple[float, float] | None) -> float | None:
    if x is None or base is None:
        return None
    return (x - base[0]) / (1.4826 * base[1])


def _ewma(values: list[float | None], alpha: float = 0.3) -> list[float | None]:
    out: list[float | None] = []
    cur: float | None = None
    for v in values:
        if v is None:
            out.append(round(cur, 2) if cur is not None else None)
            continue
        cur = float(v) if cur is None else (alpha * float(v) + (1.0 - alpha) * cur)
        out.append(round(cur, 2))
    return out


def _build_ibs_drives_and_parks(
    records: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Reconstruct merged logical drives (merging stops < MIN_OFF_S) and parked intervals."""
    raw_drives: list[dict[str, Any]] = []
    for rec in records:
        if rec.get("kind") != "drive":
            continue
        s_ms = _opt_int(rec.get("started_ms")) or 0
        e_ms = _opt_int(rec.get("ended_ms")) or 0
        if s_ms < MIN_VALID_EPOCH_MS:
            continue
        if e_ms < s_ms:
            dur = _opt_int(rec.get("duration_sec")) or 0
            e_ms = s_ms + max(0, dur) * 1000

        b12 = rec.get("b12") if isinstance(rec.get("b12"), dict) else {}
        samples_1m: list[tuple[int, float]] = []
        raw_s1m = b12.get("samples_1m")
        if isinstance(raw_s1m, list):
            for pair in raw_s1m:
                if isinstance(pair, (list, tuple)) and len(pair) >= 2:
                    t_m = _opt_int(pair[0])
                    p_m = _opt_float(pair[1])
                    if t_m is not None and t_m >= MIN_VALID_EPOCH_MS and p_m is not None and 1.0 <= p_m <= 100.0:
                        samples_1m.append((t_m, p_m))
        if not samples_1m:
            s_start = _opt_float(b12.get("soc_12v_start"))
            s_end = _opt_float(b12.get("soc_12v_end"))
            s_min = _opt_float(rec.get("min_12v_soc"))
            if s_start is not None and s_end is not None:
                samples_1m.append((s_ms, s_start))
                if e_ms > s_ms:
                    samples_1m.append((e_ms, s_end))
            elif s_min is not None and 1.0 <= s_min <= 100.0:
                samples_1m.append((s_ms, s_min))
                if e_ms > s_ms:
                    samples_1m.append((e_ms, s_min))

        if not samples_1m:
            continue

        raw_drives.append(
            {
                "started_ms": s_ms,
                "ended_ms": e_ms,
                "samples": samples_1m,
                "hv_soc_start": _opt_float(rec.get("hv_soc_start")),
                "temp_c": _opt_float(rec.get("avg_outside_temp_c")),
                "sensor_error": bool(b12.get("b12_sensor_error")),
                "sensor_invalid": bool(b12.get("b12_sensor_invalid")),
                "sensor_state": _opt_int(b12.get("b12_sensor_state")),
                "precomputed_jumps": _opt_int(b12.get("soc_12v_jumps")) or 0,
            }
        )

    raw_drives.sort(key=lambda r: r["started_ms"])
    if not raw_drives:
        return [], []

    # Merge contiguous drive segments and brief stops (< MIN_OFF_S = 10 min)
    groups: list[list[dict[str, Any]]] = []
    for seg in raw_drives:
        if groups:
            prev_end = groups[-1][-1]["ended_ms"]
            gap_s = (seg["started_ms"] - prev_end) / 1000.0
            if gap_s < MIN_OFF_S:
                groups[-1].append(seg)
                continue
        groups.append([seg])

    drives: list[dict[str, Any]] = []
    for grp in groups:
        pts: list[tuple[int, float]] = []
        for seg in grp:
            pts.extend(seg["samples"])
        pts.sort(key=lambda x: x[0])
        if not pts:
            continue

        t0_ms = pts[0][0]
        t1_ms = max(pts[-1][0], grp[-1]["ended_ms"])
        t0_s = t0_ms / 1000.0
        t1_s = t1_ms / 1000.0
        mins = (t1_s - t0_s) / 60.0
        p0 = pts[0][1]
        p1 = pts[-1][1]

        pts_s = [(t / 1000.0, p) for t, p in pts]
        acc = _compute_early_slope(pts_s)
        ceiling = max(p for _, p in pts) if mins >= CEILING_MIN else None

        # Combine within-segment high-res jump counts plus cross-segment boundary jumps
        seg_jumps = sum(seg["precomputed_jumps"] for seg in grp)
        boundary_jumps = 0
        for a, b in zip(grp, grp[1:]):
            if abs(b["samples"][0][1] - a["samples"][-1][1]) >= JUMP_PTS:
                boundary_jumps += 1
        pts_jumps = sum(1 for a, b in zip(pts, pts[1:]) if abs(b[1] - a[1]) >= JUMP_PTS)
        jumps = max(seg_jumps + boundary_jumps, pts_jumps)

        hv = next((seg["hv_soc_start"] for seg in grp if seg["hv_soc_start"] is not None), None)
        temp_c = next((seg["temp_c"] for seg in grp if seg["temp_c"] is not None), None)

        drives.append(
            {
                "start_ms": t0_ms,
                "end_ms": t1_ms,
                "start_s": t0_s,
                "end_s": t1_s,
                "minutes": round(mins, 1),
                "v_start": round(p0, 1),
                "v_end": round(p1, 1),
                "v_min": round(min(p for _, p in pts), 1),
                "change": round(p1 - p0, 1),
                "acceptance": acc,
                "ceiling": round(ceiling, 1) if ceiling is not None else None,
                "jumps": jumps,
                "hv": hv,
                "temp_c": temp_c,
                "sensor_error": any(seg["sensor_error"] for seg in grp),
                "sensor_invalid": any(seg["sensor_invalid"] for seg in grp),
                "sensor_state": next(
                    (seg["sensor_state"] for seg in reversed(grp) if seg["sensor_state"] is not None),
                    None,
                ),
            }
        )

    parks: list[dict[str, Any]] = []
    for prev, cur in zip(drives, drives[1:]):
        hrs = max(0.0, (cur["start_s"] - prev["end_s"]) / 3600.0)
        change = cur["v_start"] - prev["v_end"]
        drain_per_day = round(-change / hrs * 24.0, 2) if hrs >= 1.0 else None
        collapsed = bool(cur["v_start"] < COLLAPSE_SOC_FLOOR or change <= -COLLAPSE_DROP_PTS)
        parks.append(
            {
                "start_ms": prev["end_ms"],
                "end_ms": cur["start_ms"],
                "start_s": prev["end_s"],
                "end_s": cur["start_s"],
                "hours": round(hrs, 2),
                "change": round(change, 1),
                "drain_per_day": drain_per_day,
                "recharged": change >= 1.0,
                "hv_low": cur["hv"] is not None and cur["hv"] < 20.0,
                "collapsed": collapsed,
                "temp_c": cur["temp_c"],
            }
        )

    return drives, parks


def _build_active_windows(records: list[dict[str, Any]]) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    """Return (drive_windows, all_drive_or_charge_windows) in epoch ms with ±5-min padding."""
    drive_wins: list[tuple[int, int]] = []
    all_wins: list[tuple[int, int]] = []
    pad_ms = BVM02_ACTIVE_PAD_MS
    for rec in records:
        kind = rec.get("kind")
        if kind not in ("drive", "charge"):
            continue
        s_ms = _opt_int(rec.get("started_ms")) or 0
        e_ms = _opt_int(rec.get("ended_ms")) or 0
        if s_ms < MIN_VALID_EPOCH_MS:
            continue
        if e_ms < s_ms:
            e_ms = s_ms + max(0, _opt_int(rec.get("duration_sec")) or 0) * 1000
        win = (s_ms - pad_ms, e_ms + pad_ms)
        all_wins.append(win)
        if kind == "drive":
            drive_wins.append((s_ms, e_ms))
    drive_wins.sort()
    all_wins.sort()
    return drive_wins, all_wins


def _in_any_window(ts_ms: int, windows: list[tuple[int, int]]) -> bool:
    for s, e in windows:
        if s <= ts_ms <= e:
            return True
        if s > ts_ms:
            break
    return False


def _downsample_minmax_voltage(
    samples: list[dict[str, Any]],
    max_points: int = 450,
) -> list[dict[str, Any]]:
    """Min/max-preserving downsampler so 14.4V ICCU top-up spikes and voltage troughs stay sharp."""
    if len(samples) <= max_points:
        return [
            {
                "t": s["t"],
                "v": s["v"],
                "parked": s["parked"],
                "topup": s["topup"],
                "temp_c": s.get("temp_c"),
            }
            for s in samples
        ]

    bucket_count = max(1, max_points // 2)
    step = len(samples) / float(bucket_count)
    out: list[dict[str, Any]] = []
    for i in range(bucket_count):
        lo = int(math.floor(i * step))
        hi = int(math.floor((i + 1) * step))
        if hi <= lo:
            hi = min(len(samples), lo + 1)
        chunk = samples[lo:hi]
        if not chunk:
            continue
        min_s = min(chunk, key=lambda x: x["v"])
        max_s = max(chunk, key=lambda x: x["v"])
        pair = [min_s] if min_s is max_s else sorted([min_s, max_s], key=lambda x: x["t"])
        for s in pair:
            out.append(
                {
                    "t": s["t"],
                    "v": s["v"],
                    "parked": s["parked"],
                    "topup": s["topup"],
                    "temp_c": s.get("temp_c"),
                }
            )
    return out


def _analyze_bvm02_layer(
    bvm02_samples: list[dict[str, Any]],
    bvm02_meta: dict[str, Any] | None,
    live_veh: dict[str, Any],
    drive_wins: list[tuple[int, int]],
    all_active_wins: list[tuple[int, int]],
    *,
    now_ms: int,
    range_days: int | None,
    ibs_ref_soc: float | None,
    battery_type: str = "flooded",
) -> dict[str, Any]:
    """Analyze 24/7 BVM02 2-minute voltage history for top-up pulses, resting OCV, and drive charging."""
    chem = normalize_battery_12v_type(battery_type)
    rest_watch_v, rest_check_v, rest_med_watch_v, rest_med_check_v, rest_max_v = _REST_THRESHOLDS_12V[chem]
    meta = bvm02_meta if isinstance(bvm02_meta, dict) else {}
    is_24v = bool(meta.get("is_24v") or live_veh.get("bvm02_is_24v"))
    scale = 2.0 if is_24v else 1.0

    # Normalize & sort valid samples
    norm: list[dict[str, Any]] = []
    for raw in bvm02_samples or []:
        if not isinstance(raw, dict):
            continue
        t_ms = _opt_int(raw.get("t")) or 0
        if t_ms < MIN_VALID_EPOCH_MS:
            continue
        v = _opt_float(raw.get("v"))
        if v is None:
            cv = _opt_int(raw.get("cv"))
            if cv is not None and cv > 0:
                v = round(cv / 100.0, 2)
        if v is None or v < (6.0 * scale) or v > (18.0 * scale):
            continue
        temp_c = _opt_int(raw.get("temp_c"))
        in_drive = _in_any_window(t_ms, drive_wins)
        in_active = in_drive or _in_any_window(t_ms, all_active_wins)
        parked = not in_active
        topup = parked and v >= (BVM02_TOPUP_VOLTS * scale)
        norm.append(
            {
                "t": t_ms,
                "v": round(v, 2),
                "temp_c": temp_c,
                "in_drive": in_drive,
                "parked": parked,
                "topup": topup,
            }
        )
    norm.sort(key=lambda x: x["t"])

    live_v = _opt_float(live_veh.get("bvm02_voltage_v"))
    if live_v is None:
        live_v = _opt_float(meta.get("volts"))
    if live_v is None and norm:
        live_v = norm[-1]["v"]

    live_temp = _opt_int(live_veh.get("bvm02_temp_c"))
    if live_temp is None and meta.get("has_temp") and meta.get("temp_c") is not None:
        live_temp = _opt_int(meta.get("temp_c"))
    if live_temp is None:
        for s in reversed(norm):
            if s.get("temp_c") is not None:
                live_temp = s["temp_c"]
                break

    synced_at_ms = (
        _opt_int(live_veh.get("bvm02_synced_at_ms"))
        or _opt_int(meta.get("synced_at_ms"))
        or (norm[-1]["t"] if norm else None)
    )
    available = bool(norm or live_v is not None)
    if not available:
        return {
            "available": False,
            "is_24v": False,
            "battery_type": chem,
            "rest_watch_v": round(rest_watch_v * scale, 2),
            "rest_check_v": round(rest_check_v * scale, 2),
            "sample_count": 0,
            "live_voltage_v": None,
            "live_temp_c": None,
            "live_status": None,
            "synced_at_ms": None,
            "mac": None,
            "protocol": None,
            "protocol_label": None,
            "fw_version": None,
            "topup_events": [],
            "topups_24h": 0,
            "topups_7d": 0,
            "topups_30d": 0,
            "topups_per_day_7d": None,
            "resting_ocv_latest_v": None,
            "resting_ocv_7d_v": None,
            "resting_ocv_min_7d_v": None,
            "resting_ocv_baseline_v": None,
            "ocv_est_soc_pct": None,
            "ibs_vs_ocv_drift_pts": None,
            "drive_charge_v_min": None,
            "drive_charge_v_median": None,
            "drive_charge_v_max": None,
            "voltage_series": [],
            "findings": [],
        }

    ref_ms = max(now_ms, norm[-1]["t"]) if norm else now_ms
    cutoff_24h = ref_ms - 86_400_000
    cutoff_7d = ref_ms - 7 * 86_400_000
    cutoff_30d = ref_ms - 30 * 86_400_000

    # 1. Detect sustained parked ICCU / Aux Battery Saver+ top-up pulses (>= 6 min, >= 3 samples)
    topup_events = _extract_topup_events(norm)

    topups_24h = sum(1 for e in topup_events if e["start_ms"] >= cutoff_24h)
    topups_7d = sum(1 for e in topup_events if e["start_ms"] >= cutoff_7d)
    topups_30d = sum(1 for e in topup_events if e["start_ms"] >= cutoff_30d)

    # Observed span in the last 7d for rate calculation
    recent_norm = [s for s in norm if s["t"] >= cutoff_7d]
    obs_days_7d = (
        (recent_norm[-1]["t"] - recent_norm[0]["t"]) / 86_400_000.0
        if len(recent_norm) >= 2
        else 0.0
    )
    topups_per_day_7d = round(topups_7d / max(obs_days_7d, 0.5), 2) if obs_days_7d >= 0.5 else None

    # 2. Cold-soak resting OCV (>= 60 min after any drive, charge, or parked top-up pulse)
    cooldown_windows: list[tuple[int, int]] = []
    for s_ms, e_ms in all_active_wins:
        cooldown_windows.append((s_ms, e_ms + BVM02_REST_COOLDOWN_MS))
    for ev in topup_events:
        cooldown_windows.append((ev["start_ms"], ev["end_ms"] + BVM02_REST_COOLDOWN_MS))
    cooldown_windows.sort()

    resting_all: list[dict[str, Any]] = []
    for s in norm:
        if not s["parked"] or s["v"] >= (rest_max_v * scale):
            continue
        if _in_any_window(s["t"], cooldown_windows):
            continue
        resting_all.append(s)

    resting_7d_pts = [(s["t"], s["v"]) for s in resting_all if s["t"] >= cutoff_7d]
    resting_7d = [v for _, v in resting_7d_pts]
    base_end_ms = (norm[0]["t"] + BASELINE_DAYS * 86_400_000) if norm else ref_ms
    resting_base = [s["v"] for s in resting_all if s["t"] < base_end_ms] or [s["v"] for s in resting_all]

    resting_ocv_latest_v = resting_all[-1]["v"] if resting_all else None
    resting_ocv_7d_v = round(statistics.median(resting_7d), 2) if resting_7d else None
    resting_ocv_min_7d_v = _sustained_resting_min_v(resting_7d_pts)
    resting_ocv_baseline_v = round(statistics.median(resting_base), 2) if len(resting_base) >= 3 else None

    ocv_for_soc = resting_ocv_7d_v if resting_ocv_7d_v is not None else resting_ocv_latest_v
    ocv_est_soc_pct = (
        estimate_soc_from_ocv(ocv_for_soc, is_24v=is_24v, battery_type=chem) if ocv_for_soc is not None else None
    )
    ibs_vs_ocv_drift_pts = (
        round(ibs_ref_soc - ocv_est_soc_pct, 1)
        if (ibs_ref_soc is not None and ocv_est_soc_pct is not None)
        else None
    )

    # 3. Active drive ICCU/LDC charging voltage check
    drive_vs_7d = [s["v"] for s in recent_norm if s["in_drive"]]
    drive_v_min = round(min(drive_vs_7d), 2) if len(drive_vs_7d) >= 3 else None
    drive_v_med = round(statistics.median(drive_vs_7d), 2) if len(drive_vs_7d) >= 3 else None
    drive_v_max = round(max(drive_vs_7d), 2) if len(drive_vs_7d) >= 3 else None

    # 4. BVM02-sourced degradation findings [(severity, reason)]
    findings: list[tuple[int, str]] = []
    if topups_24h >= BVM02_TOPUP_CHECK_24H or (
        topups_per_day_7d is not None and obs_days_7d >= 1.5 and topups_per_day_7d >= BVM02_TOPUP_CHECK_PER_DAY
    ):
        findings.append(
            (
                2,
                f"frequent parked ICCU 12V top-ups ({topups_24h} in 24h, {topups_7d} in 7d"
                + (f" / {topups_per_day_7d:.1f}/day)" if topups_per_day_7d is not None else ")"),
            )
        )
    elif topups_24h >= BVM02_TOPUP_WATCH_24H or (
        topups_per_day_7d is not None and obs_days_7d >= 1.5 and topups_per_day_7d >= BVM02_TOPUP_WATCH_PER_DAY
    ):
        findings.append(
            (
                1,
                f"elevated parked ICCU 12V top-ups ({topups_24h} in 24h, {topups_7d} in 7d"
                + (f" / {topups_per_day_7d:.1f}/day)" if topups_per_day_7d is not None else ")"),
            )
        )

    if resting_ocv_min_7d_v is not None and resting_ocv_min_7d_v < (rest_check_v * scale):
        findings.append(
            (
                2,
                f"cold-soak resting voltage dropped to {resting_ocv_min_7d_v:.2f}V"
                + (f" (7d median {resting_ocv_7d_v:.2f}V)" if resting_ocv_7d_v is not None else ""),
            )
        )
    elif resting_ocv_7d_v is not None and resting_ocv_7d_v < (rest_med_check_v * scale):
        findings.append((2, f"7-day median resting voltage is critically low ({resting_ocv_7d_v:.2f}V)"))
    elif (resting_ocv_min_7d_v is not None and resting_ocv_min_7d_v < (rest_watch_v * scale)) or (
        resting_ocv_7d_v is not None and resting_ocv_7d_v < (rest_med_watch_v * scale)
    ):
        findings.append(
            (
                1,
                f"resting 12V OCV is low (7d min {resting_ocv_min_7d_v:.2f}V, median {resting_ocv_7d_v:.2f}V)",
            )
        )

    if drive_v_med is not None and drive_v_med < (BVM02_DRIVE_CHECK_LOW_V * scale):
        findings.append(
            (
                2,
                f"low ICCU charging voltage while driving (median {drive_v_med:.2f}V < {BVM02_DRIVE_CHECK_LOW_V * scale:.2f}V)",
            )
        )
    elif drive_v_med is not None and drive_v_med < (BVM02_DRIVE_WATCH_LOW_V * scale):
        findings.append(
            (
                1,
                f"low ICCU float voltage while driving (median {drive_v_med:.2f}V < {BVM02_DRIVE_WATCH_LOW_V * scale:.2f}V)",
            )
        )
    if drive_v_max is not None and drive_v_max > (BVM02_DRIVE_HIGH_V * scale):
        findings.append(
            (2, f"12V over-voltage observed while driving (peak {drive_v_max:.2f}V > {BVM02_DRIVE_HIGH_V * scale:.1f}V)")
        )

    if ibs_vs_ocv_drift_pts is not None and abs(ibs_vs_ocv_drift_pts) >= BVM02_DRIFT_WARN_PTS:
        direction = "higher" if ibs_vs_ocv_drift_pts > 0 else "lower"
        findings.append(
            (
                1,
                f"IBS SoC reads {abs(ibs_vs_ocv_drift_pts):.0f} pts {direction} than resting OCV "
                f"({ocv_est_soc_pct:.0f}% est from {ocv_for_soc:.2f}V) — IBS may need recalibration",
            )
        )

    # 5. Range-filtered downsampled voltage series for dashboard chart
    if range_days is not None and range_days > 0:
        chart_cutoff = ref_ms - (range_days * 86_400_000)
        chart_src = [s for s in norm if s["t"] >= chart_cutoff]
    else:
        chart_src = norm
    voltage_series = _downsample_minmax_voltage(chart_src, max_points=450)
    range_topups = (
        [e for e in topup_events if e["start_ms"] >= (ref_ms - range_days * 86_400_000)]
        if (range_days is not None and range_days > 0)
        else topup_events
    )

    return {
        "available": True,
        "is_24v": is_24v,
        "battery_type": chem,
        "rest_watch_v": round(rest_watch_v * scale, 2),
        "rest_check_v": round(rest_check_v * scale, 2),
        "sample_count": len(norm),
        "observed_days_7d": round(obs_days_7d, 2),
        "live_voltage_v": round(live_v, 2) if live_v is not None else None,
        "live_temp_c": live_temp,
        "live_status": live_veh.get("bvm02_status") or meta.get("status") or None,
        "synced_at_ms": synced_at_ms,
        "mac": live_veh.get("bvm02_mac") or meta.get("mac") or None,
        "protocol": live_veh.get("bvm02_protocol") or meta.get("protocol") or None,
        "protocol_label": (
            live_veh.get("bvm02_protocol_label")
            or meta.get("protocol_label")
            or live_veh.get("bvm02_name")
            or meta.get("name")
            or None
        ),
        "fw_version": _opt_float(live_veh.get("bvm02_fw")) or _opt_float(meta.get("fw_version")),
        "topup_events": range_topups[-60:],
        "topups_24h": topups_24h,
        "topups_7d": topups_7d,
        "topups_30d": topups_30d,
        "topups_per_day_7d": topups_per_day_7d,
        "resting_ocv_latest_v": resting_ocv_latest_v,
        "resting_ocv_7d_v": resting_ocv_7d_v,
        "resting_ocv_min_7d_v": resting_ocv_min_7d_v,
        "resting_ocv_baseline_v": resting_ocv_baseline_v,
        "ocv_est_soc_pct": ocv_est_soc_pct,
        "ibs_vs_ocv_drift_pts": ibs_vs_ocv_drift_pts,
        "drive_charge_v_min": drive_v_min,
        "drive_charge_v_median": drive_v_med,
        "drive_charge_v_max": drive_v_max,
        "voltage_series": voltage_series,
        "findings": findings,
    }


def _finalize_topup_pulse(samples: list[dict[str, Any]]) -> dict[str, Any]:
    start_ms = samples[0]["t"]
    end_ms = samples[-1]["t"]
    # Each 2-min sample covers ~2 min
    dur_min = max(2, int(round((end_ms - start_ms) / 60_000.0)) + 2)
    peak_v = round(max(s["v"] for s in samples), 2)
    return {
        "start_ms": start_ms,
        "end_ms": end_ms,
        "duration_min": dur_min,
        "peak_v": peak_v,
        "samples": len(samples),
    }


def _extract_topup_events(samples: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group parked >=13.8V samples into sustained ICCU top-up pulses and clear sub-threshold blips."""
    topup_events: list[dict[str, Any]] = []
    cur_pulse: list[dict[str, Any]] = []

    def _flush(pulse: list[dict[str, Any]]) -> None:
        if not pulse:
            return
        ev = _finalize_topup_pulse(pulse)
        if ev["samples"] >= BVM02_TOPUP_MIN_SAMPLES and ev["duration_min"] >= BVM02_TOPUP_MIN_DURATION_MIN:
            topup_events.append(ev)
        else:
            for item in pulse:
                item["topup"] = False

    for s in samples:
        if s["topup"]:
            if cur_pulse and (s["t"] - cur_pulse[-1]["t"]) <= BVM02_PULSE_GAP_MS:
                cur_pulse.append(s)
            else:
                _flush(cur_pulse)
                cur_pulse = [s]
        else:
            if cur_pulse and (s["t"] - cur_pulse[-1]["t"]) > BVM02_PULSE_GAP_MS:
                _flush(cur_pulse)
                cur_pulse = []
    _flush(cur_pulse)
    return topup_events


def slice_bvm02_window(
    records: list[dict[str, Any]],
    bvm02_samples: list[dict[str, Any]],
    bvm02_meta: dict[str, Any] | None = None,
    live_state: dict[str, Any] | None = None,
    *,
    start_ms: int | None = None,
    end_ms: int | None = None,
    max_points: int = 900,
) -> dict[str, Any]:
    """Return a high-resolution, min/max-preserving BVM02 voltage slice for interactive chart zoom."""
    meta = bvm02_meta if isinstance(bvm02_meta, dict) else {}
    veh = (live_state or {}).get("vehicle") if isinstance(live_state, dict) else {}
    if not isinstance(veh, dict):
        veh = {}
    is_24v = bool(meta.get("is_24v") or veh.get("bvm02_is_24v"))
    scale = 2.0 if is_24v else 1.0
    max_pts = max(100, min(2000, int(max_points or 900)))

    drive_wins, all_active_wins = _build_active_windows(records)

    all_ts_min: int | None = None
    all_ts_max: int | None = None
    total_valid = 0
    windowed: list[dict[str, Any]] = []

    for raw in bvm02_samples or []:
        if not isinstance(raw, dict):
            continue
        t_ms = _opt_int(raw.get("t")) or 0
        if t_ms < MIN_VALID_EPOCH_MS:
            continue
        v = _opt_float(raw.get("v"))
        if v is None:
            cv = _opt_int(raw.get("cv"))
            if cv is not None and cv > 0:
                v = round(cv / 100.0, 2)
        if v is None or v < (6.0 * scale) or v > (18.0 * scale):
            continue
        total_valid += 1
        if all_ts_min is None or t_ms < all_ts_min:
            all_ts_min = t_ms
        if all_ts_max is None or t_ms > all_ts_max:
            all_ts_max = t_ms
        if start_ms is not None and t_ms < start_ms:
            continue
        if end_ms is not None and t_ms > end_ms:
            continue
        temp_c = _opt_int(raw.get("temp_c"))
        in_drive = _in_any_window(t_ms, drive_wins)
        in_active = in_drive or _in_any_window(t_ms, all_active_wins)
        parked = not in_active
        topup = parked and v >= (BVM02_TOPUP_VOLTS * scale)
        windowed.append(
            {
                "t": t_ms,
                "v": round(v, 2),
                "temp_c": temp_c,
                "in_drive": in_drive,
                "parked": parked,
                "topup": topup,
            }
        )

    windowed.sort(key=lambda x: x["t"])

    topup_events = _extract_topup_events(windowed)

    vals = [s["v"] for s in windowed]
    parked_rest = [s["v"] for s in windowed if s["parked"] and s["v"] < (BVM02_REST_MAX_VOLTS * scale)]
    stats = {
        "min_v": round(min(vals), 2) if vals else None,
        "max_v": round(max(vals), 2) if vals else None,
        "median_v": round(statistics.median(vals), 2) if vals else None,
        "resting_median_v": round(statistics.median(parked_rest), 2) if parked_rest else None,
        "topup_count": len(topup_events),
    }

    series = _downsample_minmax_voltage(windowed, max_points=max_pts)
    return {
        "ok": True,
        "is_24v": is_24v,
        "protocol": veh.get("bvm02_protocol") or meta.get("protocol") or None,
        "protocol_label": (
            veh.get("bvm02_protocol_label")
            or meta.get("protocol_label")
            or veh.get("bvm02_name")
            or meta.get("name")
            or None
        ),
        "total_samples": total_valid,
        "window_samples": len(windowed),
        "returned_points": len(series),
        "all_min_ms": all_ts_min,
        "all_max_ms": all_ts_max,
        "start_ms": windowed[0]["t"] if windowed else start_ms,
        "end_ms": windowed[-1]["t"] if windowed else end_ms,
        "stats": stats,
        "topup_events": topup_events[-200:],
        "voltage_series": series,
    }


def _sustained_resting_min_v(resting_pts: list[tuple[int, float]]) -> float | None:
    """Return the lowest sustained cold-soak resting OCV (15-min rolling median).

    Ignores brief 1-5 min transient load dips (door/hatch open, Bluelink wake,
    Dark Standby Wi-Fi check-in) while accurately capturing genuine overnight
    cold-soak voltage troughs. Falls back to raw minimum on sparse history.
    """
    if not resting_pts:
        return None
    best_sustained: float | None = None
    lo = 0
    for hi, (t_hi, _) in enumerate(resting_pts):
        while lo < hi and (t_hi - resting_pts[lo][0]) > BVM02_REST_TROUGH_WINDOW_MS:
            lo += 1
        count = hi - lo + 1
        if (
            count >= BVM02_REST_TROUGH_MIN_SAMPLES
            and (t_hi - resting_pts[lo][0]) >= BVM02_REST_TROUGH_MIN_SPAN_MS
        ):
            med = statistics.median(v for _, v in resting_pts[lo : hi + 1])
            if best_sustained is None or med < best_sustained:
                best_sustained = med
    if best_sustained is not None:
        return round(best_sustained, 2)
    return round(min(v for _, v in resting_pts), 2)


def detect_bvm02_clock_shift(
    records: list[dict[str, Any]],
    bvm02_samples: list[dict[str, Any]],
    local_utc_offset_hours: float,
    *,
    is_24v: bool = False,
) -> dict[str, Any] | None:
    """Detect a one-time local-time -> UTC RTC jump in BVM02 flash history.

    When a BVM02 previously ran on local time (e.g. CST = UTC-6) and was later
    synced to UTC, flash history shows a clean ~|offset|-hour empty gap between
    dense pre-jump flash hours and dense post-jump UTC hours, and shifting pre-gap
    high-voltage samples (>= 13.8V) by -local_utc_offset_hours dramatically snaps
    them into HA's recorded UTC drive and HV-charging windows.
    """
    delta_h = int(round(-float(local_utc_offset_hours)))
    if delta_h < 2 or delta_h > 11 or not bvm02_samples or len(bvm02_samples) < 500:
        return None

    _, all_active_wins = _build_active_windows(records)
    if len(all_active_wins) < 3:
        return None

    scale = 2.0 if is_24v else 1.0
    hour_counts: dict[int, int] = {}
    valid_rows: list[tuple[int, float]] = []
    for raw in bvm02_samples:
        if not isinstance(raw, dict):
            continue
        t_ms = _opt_int(raw.get("t")) or 0
        if t_ms < MIN_VALID_EPOCH_MS:
            continue
        v = _opt_float(raw.get("v"))
        if v is None:
            cv = _opt_int(raw.get("cv"))
            if cv is not None and cv > 0:
                v = cv / 100.0
        if v is None or v < (6.0 * scale) or v > (18.0 * scale):
            continue
        valid_rows.append((t_ms, v))
        h = t_ms // 3_600_000
        hour_counts[h] = hour_counts.get(h, 0) + 1

    dense_hours = sorted(h for h, cnt in hour_counts.items() if cnt >= 15)
    if len(dense_hours) < 10:
        return None

    shift_ms = delta_h * 3_600_000
    min_win_s = all_active_wins[0][0] - shift_ms
    max_win_e = all_active_wins[-1][1] + shift_ms
    high_v_thresh = BVM02_TOPUP_VOLTS * scale

    for idx in range(len(dense_hours) - 1, 0, -1):
        h_next = dense_hours[idx]
        h_prev = dense_hours[idx - 1]
        gap_h = h_next - h_prev
        if gap_h < delta_h or gap_h > (delta_h + 2):
            continue
        cutoff_ms = (h_prev + 1) * 3_600_000
        pre_count = 0
        high_v_ts: list[int] = []
        for t_ms, v in valid_rows:
            if t_ms < cutoff_ms:
                pre_count += 1
                if v >= high_v_thresh and min_win_s <= t_ms <= max_win_e:
                    high_v_ts.append(t_ms)
        if pre_count < 500 or len(high_v_ts) < 20:
            continue

        hits_zero = sum(1 for t_ms in high_v_ts if _in_any_window(t_ms, all_active_wins))
        hits_shifted = sum(1 for t_ms in high_v_ts if _in_any_window(t_ms + shift_ms, all_active_wins))
        hits_opposite = sum(1 for t_ms in high_v_ts if _in_any_window(t_ms - shift_ms, all_active_wins))
        if (
            hits_shifted >= 20
            and hits_shifted >= max(20, hits_zero * 2)
            and hits_shifted > hits_opposite * 1.5
        ):
            return {
                "cutoff_ms": cutoff_ms,
                "shift_hours": delta_h,
                "pre_count": pre_count,
                "hits_before": hits_zero,
                "hits_after": hits_shifted,
            }
    return None


def analyze_12v_health(
    records: list[dict[str, Any]],
    live_state: dict[str, Any] | None = None,
    *,
    bvm02_samples: list[dict[str, Any]] | None = None,
    bvm02_meta: dict[str, Any] | None = None,
    now_ts: float | None = None,
    range_days: int | None = None,
    battery_type: str = "flooded",
) -> dict[str, Any]:
    """Compute unified 12V battery health verdict and diagnostics from IBS archives + optional BVM02."""
    chem = normalize_battery_12v_type(battery_type)
    eff_now = time.time() if now_ts is None else float(now_ts)
    now_ms = int(eff_now * 1000)
    veh = (live_state or {}).get("vehicle") if isinstance(live_state, dict) else {}
    if not isinstance(veh, dict):
        veh = {}

    drives, parks = _build_ibs_drives_and_parks(records)
    drive_wins, all_active_wins = _build_active_windows(records)

    live_soc_12v = _opt_float(veh.get("soc_12v"))
    live_b12_err = _opt_int(veh.get("b12_sensor_error"))
    live_b12_inv = _opt_int(veh.get("b12_sensor_invalid"))
    live_b12_st = _opt_int(veh.get("b12_sensor_state"))

    recent_start_soc_ref: float | None = None
    if drives:
        recent_anchor = drives[-1]["start_s"] - 7 * 86400.0
        rec_starts = [d["v_start"] for d in drives if d["start_s"] >= recent_anchor]
        if len(rec_starts) >= 3:
            recent_start_soc_ref = statistics.median(rec_starts)
    # Compare 7d median parked-start IBS against 7d median resting OCV (apples-to-apples),
    # falling back to live IBS when fewer than 3 drives exist in the last 7d.
    ibs_ref_soc = recent_start_soc_ref if recent_start_soc_ref is not None else live_soc_12v

    bvm = _analyze_bvm02_layer(
        bvm02_samples or [],
        bvm02_meta,
        veh,
        drive_wins,
        all_active_wins,
        now_ms=now_ms,
        range_days=range_days,
        ibs_ref_soc=ibs_ref_soc,
        battery_type=chem,
    )

    reasons: list[str] = []
    notes: list[str] = []
    level = 0  # 0=Normal, 1=Watch, 2=Check battery

    def bump(sev: int, why: str) -> None:
        nonlocal level
        level = max(level, sev)
        reasons.append(why)

    span_days = 0.0
    provisional = True
    ibs_metrics: dict[str, Any] = {
        "drive_count": len(drives),
        "park_count": len(parks),
        "span_days": 0.0,
        "baseline_days": BASELINE_DAYS,
        "provisional": True,
        "acceptance_7d_pts_10m": None,
        "acceptance_baseline_pts_10m": None,
        "ceiling_7d_pct": None,
        "ceiling_baseline_pct": None,
        "parked_drain_7d_pct_day": None,
        "parked_drain_baseline_pct_day": None,
        "parked_recharges_7d_per_day": None,
        "parked_recharges_baseline_per_day": None,
        "start_soc_7d_pct": None,
        "start_soc_baseline_pct": None,
        "non_recovery_drives_7d": 0,
        "collapses_30d": 0,
        "collapses_90d": 0,
        "jumps_7d": 0,
        "sensor_error": bool(live_b12_err and live_b12_err > 0),
        "sensor_invalid": bool(live_b12_inv and live_b12_inv > 0),
        "sensor_state": live_b12_st,
        "saver_12v": veh.get("saver_12v"),
    }

    if drives:
        span_days = max(0.0, (drives[-1]["end_s"] - drives[0]["start_s"]) / 86400.0)
        provisional = span_days < BASELINE_DAYS
        t_base = drives[0]["start_s"] + BASELINE_DAYS * 86400.0
        base_d = [d for d in drives if d["start_s"] < t_base] or drives
        base_p = [p for p in parks if p["start_s"] < t_base] or parks

        ref_drive_s = drives[-1]["start_s"]
        recent_d = [d for d in drives if d["start_s"] >= ref_drive_s - 7 * 86400.0]
        recent_p = [p for p in parks if p["start_s"] >= ref_drive_s - 7 * 86400.0]

        # 1. Not charging while driving (ICCU / LDC non-recovery)
        bad_drives = [
            d for d in recent_d if d["minutes"] >= 20.0 and d["change"] < 0.0 and d["jumps"] == 0
        ]
        if len(bad_drives) >= 2:
            bump(
                2,
                f"{len(bad_drives)} drives of 20+ min in the last week ended lower than they started",
            )

        # 2. Early charge acceptance vs car's own baseline
        acc_base = _robust([d["acceptance"] for d in base_d])
        acc_recent = [d["acceptance"] for d in recent_d if d["acceptance"] is not None]
        acc_med = round(statistics.median(acc_recent), 2) if acc_recent else None
        if acc_base and len(acc_recent) >= 3:
            zr = _robust_z(acc_med, acc_base)
            if zr is not None and zr < -3.0:
                bump(
                    2,
                    f"12V recovers much more slowly at the start of drives "
                    f"(median {acc_med:+.2f} pts/10 min vs usual {acc_base[0]:+.2f})",
                )
            elif zr is not None and zr < -2.0:
                bump(
                    1,
                    f"12V recovers more slowly at the start of drives "
                    f"({acc_med:+.2f} vs usual {acc_base[0]:+.2f} pts/10 min)",
                )

        # 3. Long-drive ceiling (>= 30 min)
        ceil_base = _robust([d["ceiling"] for d in base_d])
        ceil_recent = [d["ceiling"] for d in recent_d if d["ceiling"] is not None]
        ceil_med = round(statistics.median(ceil_recent), 1) if ceil_recent else None
        if ceil_base and len(ceil_recent) >= 2 and ceil_med is not None:
            drop = ceil_base[0] - ceil_med
            if drop >= 6.0:
                bump(
                    2,
                    f"12V tops out {drop:.0f} pts lower on long drives than usual "
                    f"({ceil_med:.0f}% vs {ceil_base[0]:.0f}%)",
                )
            elif drop >= 3.0:
                bump(
                    1,
                    f"12V tops out {drop:.0f} pts lower on long drives "
                    f"({ceil_med:.0f}% vs {ceil_base[0]:.0f}%)",
                )

        # 4. Parked drain per day (ignoring parks with HV SoC < 20%)
        drain_base = _robust([p["drain_per_day"] for p in base_p if not p["hv_low"]])
        dr_recent = [
            p["drain_per_day"]
            for p in recent_p
            if p["drain_per_day"] is not None and not p["hv_low"]
        ]
        drain_med = round(statistics.median(dr_recent), 2) if dr_recent else None
        if drain_base and len(dr_recent) >= 2 and drain_med is not None:
            zr = _robust_z(drain_med, drain_base)
            if zr is not None and zr > 3.0 and drain_med > 5.0:
                bump(2, f"parked drain is high: {drain_med:.1f} pts/day vs usual {drain_base[0]:.1f}")
            elif zr is not None and zr > 2.0:
                bump(1, f"parked drain is up: {drain_med:.1f} pts/day vs usual {drain_base[0]:.1f}")

        # 5. Parked recharge frequency (IBS rises >= +1 pt across parked window)
        def _recharge_rate(ps: list[dict[str, Any]]) -> float | None:
            hrs = sum(p["hours"] for p in ps if p["hours"] >= 1.0)
            return round(sum(1 for p in ps if p["recharged"]) / (hrs / 24.0), 2) if hrs >= 24.0 else None

        rb = _recharge_rate(base_p)
        rr = _recharge_rate(recent_p)
        if rb is not None and rr is not None and rr >= max(0.5, 2.0 * rb):
            bump(1, f"car is recharging the 12V more often while parked ({rr:.2f}/day vs {rb:.2f}/day)")

        # 6. Drive start level trend
        start_base = _robust([d["v_start"] for d in base_d])
        st_recent = [d["v_start"] for d in recent_d]
        start_med = round(statistics.median(st_recent), 1) if st_recent else None
        if start_base and len(st_recent) >= 3 and start_med is not None and (start_base[0] - start_med) >= 8.0:
            bump(1, f"drives are starting lower than usual ({start_med:.0f}% vs {start_base[0]:.0f}%)")

        # 7. Parked collapses (< 20% SoC or >= 50 pt drop)
        ref_collapse_s = max(eff_now, drives[-1]["end_s"])
        collapses_30d = sum(1 for p in parks if p["collapsed"] and p["end_s"] >= ref_collapse_s - 30 * 86400.0)
        collapses_90d = sum(1 for p in parks if p["collapsed"] and p["end_s"] >= ref_collapse_s - 90 * 86400.0)
        if collapses_30d >= 1:
            bump(2, f"{collapses_30d} parked 12V collapse(s) in the last 30 days (<20% or ≥50 pt drop)")
        elif collapses_90d >= 1:
            bump(1, f"{collapses_90d} parked 12V collapse(s) in the last 90 days")

        # 8. IBS recalibration jump note
        jumps_7d = sum(d["jumps"] for d in recent_d)
        if jumps_7d > 0:
            notes.append(
                f"note: {jumps_7d} sudden 12V SoC jump(s) in the last week (likely IBS recalibration; excluded from non-recovery checks)"
            )

        # 9. IBS sensor error/invalid flags from recent drives
        recent_err = any(d["sensor_error"] for d in recent_d)
        recent_inv = any(d["sensor_invalid"] for d in recent_d)
        last_st = live_b12_st
        if last_st is None:
            last_st = next((d["sensor_state"] for d in reversed(drives) if d["sensor_state"] is not None), None)

        ibs_metrics.update(
            {
                "span_days": round(span_days, 1),
                "provisional": provisional,
                "acceptance_7d_pts_10m": acc_med,
                "acceptance_baseline_pts_10m": round(acc_base[0], 2) if acc_base else None,
                "ceiling_7d_pct": ceil_med,
                "ceiling_baseline_pct": round(ceil_base[0], 1) if ceil_base else None,
                "parked_drain_7d_pct_day": drain_med,
                "parked_drain_baseline_pct_day": round(drain_base[0], 2) if drain_base else None,
                "parked_recharges_7d_per_day": rr,
                "parked_recharges_baseline_per_day": rb,
                "start_soc_7d_pct": start_med,
                "start_soc_baseline_pct": round(start_base[0], 1) if start_base else None,
                "non_recovery_drives_7d": len(bad_drives),
                "collapses_30d": collapses_30d,
                "collapses_90d": collapses_90d,
                "jumps_7d": jumps_7d,
                "sensor_error": bool((live_b12_err and live_b12_err > 0) or recent_err),
                "sensor_invalid": bool((live_b12_inv and live_b12_inv > 0) or recent_inv),
                "sensor_state": last_st,
            }
        )

    # Live or recent IBS sensor quality flags
    if live_b12_err is not None and live_b12_err > 0:
        bump(2, f"IBS 12V battery sensor error flag active (error={live_b12_err})")
    elif ibs_metrics["sensor_error"]:
        bump(1, "IBS 12V battery sensor reported an error flag during recent drives")
    if live_b12_inv is not None and live_b12_inv > 0:
        bump(1, f"IBS 12V battery sensor reports invalid reading (invalid={live_b12_inv})")
    elif ibs_metrics["sensor_invalid"]:
        bump(1, "IBS 12V battery sensor reported invalid readings during recent drives")

    # Layer in BVM02 24/7 voltage findings when available
    for sev, why in bvm.get("findings", []):
        bump(sev, why)

    has_any_data = bool(drives or bvm["available"] or live_soc_12v is not None)
    if not has_any_data:
        verdict = "No data"
        all_reasons = ["no 12V drive history or BLE battery voltage samples yet"]
    else:
        verdict = ["Normal", "Watch", "Check battery"][level]
        all_reasons = list(reasons)
        if level == 0 and not all_reasons:
            all_reasons.append("nothing outside this car's normal range")
        all_reasons.extend(notes)

    ibs_fault = bool(ibs_metrics["sensor_error"] or ibs_metrics["sensor_invalid"])

    # Recent drive & park EWMA trends for optional sparklines / tables
    acc_ewma = _ewma([d["acceptance"] for d in drives])
    drain_ewma = _ewma([p["drain_per_day"] for p in parks if not p["hv_low"]])

    # Strip internal findings tuple list before returning JSON
    bvm_out = {k: v for k, v in bvm.items() if k != "findings"}

    return {
        "verdict": verdict,
        "severity": level,  # 0=Normal, 1=Watch, 2=Check battery
        "alert": level >= 1,
        "ibs_fault": ibs_fault,
        "provisional": provisional,
        "battery_type": chem,
        "reasons": all_reasons,
        "ibs": ibs_metrics,
        "bvm02_available": bvm_out["available"],
        "bvm02": bvm_out,
        "trends": {
            "acceptance_ewma_latest": acc_ewma[-1] if acc_ewma else None,
            "parked_drain_ewma_latest": drain_ewma[-1] if drain_ewma else None,
        },
        "attribution": "IBS degradation heuristics adapted from zpoon/gen5w-BatteryWatchdog (MIT)",
    }
