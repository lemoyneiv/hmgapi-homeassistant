"""Local telemetry archive store, disk-bounded retention pruner, and trip parser for Gen5W."""

from __future__ import annotations

import io
import json
import math
import tarfile
import time
from pathlib import Path
from typing import Any

from .battery_12v import B12_FEATURE_VERSION, MIN_VALID_EPOCH_MS, extract_archive_12v_features

KM_TO_MI = 0.621371192
DEFAULT_MAX_SESSIONS = 400
DEFAULT_MAX_TOTAL_BYTES = 256 * 1024 * 1024  # 256 MB per vehicle cap
MAX_BVM02_SAMPLES = 65_000  # ~90 days @ 2-minute resolution
BVM02_RETENTION_MS = 90 * 86_400_000
SPD_EFF_FEATURE_VERSION = 2
STEADY_CRUISE_MAX_ACCEL_KMH_S = 2.4  # ~1.5 mph/s: filters out hard on-ramp accel & exit-ramp regen

_SPD_TEMP_EDGES_C: tuple[tuple[float | None, float | None], ...] = (
    (None, -6.67),
    (-6.67, 0.0),
    (0.0, 7.22),
    (7.22, 15.56),
    (15.56, 23.89),
    (23.89, None),
)
_SPD_MPH_EDGES: tuple[tuple[float | None, float | None], ...] = (
    (None, 25.0),
    (25.0, 40.0),
    (40.0, 55.0),
    (55.0, 65.0),
    (65.0, None),
)


def _edge_bucket(val: float, edges: tuple[tuple[float | None, float | None], ...]) -> int:
    for i, (lo, hi) in enumerate(edges):
        if (lo is None or val >= lo) and (hi is None or val < hi):
            return i
    return len(edges) - 1


def extract_speed_band_efficiency(
    series: list[dict[str, Any]],
    avg_outside_temp_c: float | None,
    energy_used_kwh: float,
) -> dict[str, Any]:
    """Slice 1 Hz driving telemetry into (temp_idx, speed_idx) distance & net-energy buckets."""
    if not series:
        return {"v": SPD_EFF_FEATURE_VERSION, "b": []}

    by_sec: dict[int, dict[str, Any]] = {}
    for pt in series:
        ts = int(pt.get("t") or 0)
        if ts < MIN_VALID_EPOCH_MS:
            continue
        sk = ts // 1000
        row = by_sec.setdefault(sk, {"t": sk * 1000})
        for k in ("spd", "kw", "out_c", "ac_w", "htr_w", "aux_w"):
            if k in pt and pt[k] is not None:
                row[k] = pt[k]

    ordered = [by_sec[k] for k in sorted(by_sec.keys())]
    if len(ordered) < 5:
        return {"v": SPD_EFF_FEATURE_VERSION, "b": []}

    last_out = avg_outside_temp_c
    last_hvac_kw = 0.0
    last_aux_kw = 0.0
    buckets: dict[tuple[int, int], list[float]] = {}
    raw_total_kwh = 0.0

    for i in range(1, len(ordered)):
        prev = ordered[i - 1]
        cur = ordered[i]
        if cur.get("out_c") is not None and -39.5 < float(cur["out_c"]) <= 70.0:
            last_out = float(cur["out_c"])
        if cur.get("ac_w") is not None or cur.get("htr_w") is not None:
            last_hvac_kw = (float(cur.get("ac_w") or 0.0) + float(cur.get("htr_w") or 0.0)) / 1000.0
        if cur.get("aux_w") is not None:
            last_aux_kw = float(cur.get("aux_w") or 0.0) / 1000.0

        dt = (cur["t"] - prev["t"]) / 1000.0
        if dt <= 0.0 or dt > 5.0:
            continue

        drv_kw = cur.get("kw")
        if drv_kw is None:
            continue
        tot_kw = float(drv_kw) + last_hvac_kw + last_aux_kw
        e_kwh = tot_kw * (dt / 3600.0)
        raw_total_kwh += e_kwh

        spd_kmh = cur.get("spd")
        prev_spd_kmh = prev.get("spd")
        if spd_kmh is None or prev_spd_kmh is None or float(spd_kmh) < 5.0 or last_out is None:
            continue
        # Steady-cruise filter: skip hard acceleration bursts & regen braking so ramp kinetic energy
        # doesn't distort high-speed (too low) or mid-speed (too high) cells.
        accel_kmh_s = abs(float(spd_kmh) - float(prev_spd_kmh)) / dt
        if accel_kmh_s > STEADY_CRUISE_MAX_ACCEL_KMH_S:
            continue
        spd_mph = ((float(spd_kmh) + float(prev_spd_kmh)) / 2.0) * KM_TO_MI
        dist_mi = spd_mph * (dt / 3600.0)
        ti = _edge_bucket(last_out, _SPD_TEMP_EDGES_C)
        si = _edge_bucket(spd_mph, _SPD_MPH_EDGES)
        acc = buckets.setdefault((ti, si), [0.0, 0.0, 0.0])
        acc[0] += dist_mi
        acc[1] += e_kwh
        acc[2] += dt

    if not buckets:
        return {"v": SPD_EFF_FEATURE_VERSION, "b": []}

    cal = 1.0
    if energy_used_kwh > 0.05 and raw_total_kwh > 0.05:
        cal = max(0.65, min(1.50, energy_used_kwh / raw_total_kwh))

    compact = [
        [ti, si, round(v[0], 3), round(v[1] * cal, 4), int(round(v[2]))]
        for (ti, si), v in sorted(buckets.items())
        if v[0] >= 0.01
    ]
    return {"v": SPD_EFF_FEATURE_VERSION, "b": compact}


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def _is_gps_teleport(p1: dict[str, float], p2: dict[str, float]) -> bool:
    """Return True if p1 -> p2 is an impossible GPS jump (e.g. cold-boot OEM default HQ coordinate)."""
    dist_km = _haversine_km(p1["lat"], p1["lon"], p2["lat"], p2["lon"])
    if dist_km > 50.0:
        return True
    t1 = float(p1.get("t") or 0)
    t2 = float(p2.get("t") or 0)
    if t1 > 0 and t2 > t1:
        dt_sec = (t2 - t1) / 1000.0
        if dt_sec <= 30.0 and dist_km > 5.0:
            return True
    return False


def _clean_gps_track(points: list[dict[str, float]]) -> list[dict[str, float]]:
    """Filter cold-boot OEM default HQ jumps (e.g. Fountain Valley CA) and isolated teleports."""
    if len(points) < 2:
        return points

    cleaned = list(points)
    # Trim up to 5 leading cold-boot outlier fixes that teleport to the next fix
    trimmed = 0
    while len(cleaned) >= 2 and trimmed < 5:
        if _is_gps_teleport(cleaned[0], cleaned[1]):
            cleaned.pop(0)
            trimmed += 1
        else:
            break

    # Remove isolated single-point glitches mid-track that teleport away from both neighbors
    if len(cleaned) >= 3:
        filtered: list[dict[str, float]] = [cleaned[0]]
        for i in range(1, len(cleaned) - 1):
            prev_p = filtered[-1]
            cur_p = cleaned[i]
            next_p = cleaned[i + 1]
            if (
                _is_gps_teleport(prev_p, cur_p)
                and _is_gps_teleport(cur_p, next_p)
                and not _is_gps_teleport(prev_p, next_p)
            ):
                continue
            filtered.append(cur_p)
        filtered.append(cleaned[-1])
        cleaned = filtered

    # Trim trailing single-point teleport glitch if present
    if len(cleaned) >= 2 and _is_gps_teleport(cleaned[-2], cleaned[-1]):
        cleaned.pop()

    return cleaned


class Gen5wTelemetryStore:
    """Stores raw .tar.gz archives under /config/gen5w_data/<vehicle_id>/ with bounded disk retention."""

    def __init__(
        self,
        base_dir: Path,
        vehicle_id: str,
        *,
        max_sessions: int = DEFAULT_MAX_SESSIONS,
        max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
        defer_io: bool = False,
    ) -> None:
        self.vehicle_dir = base_dir / vehicle_id
        self.archives_dir = self.vehicle_dir / "archives"
        self.index_path = self.vehicle_dir / "index.json"
        self.bvm02_path = self.vehicle_dir / "bvm02_history.json"
        self.max_sessions = max(1, int(max_sessions))
        self.max_total_bytes = max(1024, int(max_total_bytes))
        self._index: list[dict[str, Any]] = []
        self._bvm02_meta: dict[str, Any] = {}
        self._bvm02_samples: list[dict[str, Any]] = []
        if not defer_io:
            self.load_from_disk_sync()

    def load_from_disk_sync(self) -> None:
        """Initialize directories and load index + BVM02 history off the asyncio event loop."""
        self.archives_dir.mkdir(parents=True, exist_ok=True)
        self._index = self._load_index()
        self._load_bvm02()
        self._prune_retention_and_orphans()

    def _load_index(self) -> list[dict[str, Any]]:
        if not self.index_path.is_file():
            return []
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, list) else []
        except Exception:
            return []

    def _save_index(self) -> None:
        self.vehicle_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.index_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._index, indent=2), encoding="utf-8")
        tmp.replace(self.index_path)

    def _load_bvm02(self) -> None:
        if not self.bvm02_path.is_file():
            self._bvm02_meta = {}
            self._bvm02_samples = []
            return
        try:
            raw = json.loads(self.bvm02_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._bvm02_meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
                s = raw.get("samples")
                self._bvm02_samples = s if isinstance(s, list) else []
            else:
                self._bvm02_meta = {}
                self._bvm02_samples = []
        except Exception:
            self._bvm02_meta = {}
            self._bvm02_samples = []

    def _save_bvm02(self) -> None:
        self.vehicle_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.bvm02_path.with_suffix(".tmp")
        payload = {"schema": "gen5w-bvm02-v1", "meta": self._bvm02_meta, "samples": self._bvm02_samples}
        tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        tmp.replace(self.bvm02_path)

    def _prune_retention_and_orphans(self) -> None:
        """Evict oldest sessions exceeding count or byte limits and delete their .tar.gz files from disk."""
        changed = False
        while len(self._index) > self.max_sessions:
            evicted = self._index.pop(0)
            self._unlink_record_archive(evicted)
            changed = True

        total_bytes = sum(int(r.get("archive_bytes") or 0) for r in self._index)
        while len(self._index) > 1 and total_bytes > self.max_total_bytes:
            evicted = self._index.pop(0)
            total_bytes -= int(evicted.get("archive_bytes") or 0)
            self._unlink_record_archive(evicted)
            changed = True

        # Sweep any unreferenced .tar.gz files and empty YYYY-MM-DD folders
        referenced_rel = {str(r.get("rel_path") or "") for r in self._index if r.get("rel_path")}
        if self.archives_dir.is_dir():
            for day_dir in list(self.archives_dir.iterdir()):
                if not day_dir.is_dir():
                    continue
                for arc in list(day_dir.glob("*.tar.gz")):
                    rel = f"{day_dir.name}/{arc.name}"
                    if rel not in referenced_rel:
                        try:
                            arc.unlink()
                        except OSError:
                            pass
                try:
                    if not any(day_dir.iterdir()):
                        day_dir.rmdir()
                except OSError:
                    pass

        if changed:
            self._save_index()

    def _unlink_record_archive(self, record: dict[str, Any]) -> None:
        rel = str(record.get("rel_path") or "")
        if not rel:
            return
        target = self.archives_dir / rel
        try:
            if target.is_file():
                target.unlink()
            parent = target.parent
            if parent != self.archives_dir and parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
        except OSError:
            pass

    def ingest_archive(self, filename: str, kind: str, tar_gz_bytes: bytes) -> dict[str, Any]:
        """Persist a telemetry .tar.gz archive, enforce disk retention, and parse summary & statistics."""
        safe_name = "".join(c for c in filename if c.isalnum() or c in "._-") or f"gen5w-{int(time.time())}.tar.gz"
        if not safe_name.endswith(".tar.gz"):
            safe_name += ".tar.gz"

        day_folder = time.strftime("%Y-%m-%d", time.gmtime())
        if "__" in safe_name:
            prefix = safe_name.split("__", 1)[0]
            if len(prefix) == 10 and prefix[4] == "-" and prefix[7] == "-":
                day_folder = prefix

        day_dir = self.archives_dir / day_folder
        day_dir.mkdir(parents=True, exist_ok=True)
        target_path = day_dir / safe_name
        target_path.write_bytes(tar_gz_bytes)

        parsed = parse_telemetry_archive(tar_gz_bytes)
        seg_id = parsed["summary"].get("segmentId") or safe_name.replace(".tar.gz", "")
        raw_kind = parsed["summary"].get("kind") or kind or "telemetry"
        eff_kind = (
            "charge"
            if raw_kind == "park" and parsed.get("is_charge_session")
            else raw_kind
        )

        record: dict[str, Any] = {
            "id": seg_id,
            "filename": safe_name,
            "rel_path": f"{day_folder}/{safe_name}",
            "archive_bytes": len(tar_gz_bytes),
            "kind": eff_kind,
            "ingested_at": int(time.time()),
            "started_ms": parsed["started_ms"],
            "ended_ms": parsed["ended_ms"],
            "duration_sec": parsed["duration_sec"],
            "distance_km": parsed["distance_km"],
            "distance_mi": round(parsed["distance_km"] * KM_TO_MI, 2),
            "max_speed_kmh": parsed["max_speed_kmh"],
            "hv_soc_start": parsed["hv_soc_start"],
            "hv_soc_end": parsed["hv_soc_end"],
            "energy_used_kwh": parsed["energy_used_kwh"],
            "energy_added_kwh": parsed["energy_added_kwh"],
            "max_charge_kw": parsed["max_charge_kw"],
            "mi_per_kwh": parsed["mi_per_kwh"],
            "min_12v_soc": parsed["min_12v_soc"],
            "b12": parsed["b12"],
            "spd_eff": parsed["spd_eff"],
            "pack_temp_min_c": parsed["pack_temp_min_c"],
            "avg_outside_temp_c": parsed["avg_outside_temp_c"],
            "gps_points": len(parsed["gps_track"]),
            "crash_count": len(parsed["crashes"]),
            "logcat_lines": parsed["logcat_line_count"],
        }

        self._index = [r for r in self._index if r.get("filename") != safe_name]
        self._index.append(record)
        self._index.sort(key=lambda r: (r.get("started_ms") or 0, r.get("ingested_at") or 0))
        self._prune_retention_and_orphans()
        self._save_index()

        return {
            "record": record,
            "stat_samples": parsed["stat_samples"],
            "last_gps": parsed["gps_track"][-1] if parsed["gps_track"] else None,
        }

    def ensure_12v_features_backfilled_sync(self) -> int:
        """Lazily backfill compact 12V IBS features from pre-existing drive .tar.gz archives once."""
        updated = 0
        for rec in self._index:
            if rec.get("kind") != "drive":
                continue
            b12 = rec.get("b12")
            if isinstance(b12, dict) and b12.get("b12_v") == B12_FEATURE_VERSION:
                continue
            rel = str(rec.get("rel_path") or "")
            if not rel:
                rec["b12"] = {"b12_v": B12_FEATURE_VERSION, "samples_1m": []}
                updated += 1
                continue
            path = self.archives_dir / rel
            if not path.is_file():
                rec["b12"] = {"b12_v": B12_FEATURE_VERSION, "samples_1m": []}
                updated += 1
                continue
            try:
                parsed = parse_telemetry_archive(path.read_bytes(), include_full_logs=False)
                rec["b12"] = parsed["b12"]
                rec["spd_eff"] = parsed["spd_eff"]
            except Exception:
                rec["b12"] = {"b12_v": B12_FEATURE_VERSION, "samples_1m": []}
            updated += 1
        if updated > 0:
            self._save_index()
        return updated

    def ensure_speed_efficiency_backfilled_sync(self) -> int:
        """Lazily backfill 1 Hz per-speed-band efficiency summaries from existing drive archives once."""
        updated = 0
        for rec in self._index:
            if rec.get("kind") != "drive":
                continue
            se = rec.get("spd_eff")
            if isinstance(se, dict) and se.get("v") == SPD_EFF_FEATURE_VERSION:
                continue
            rel = str(rec.get("rel_path") or "")
            path = (self.archives_dir / rel) if rel else None
            if path is None or not path.is_file():
                rec["spd_eff"] = {"v": SPD_EFF_FEATURE_VERSION, "b": []}
                updated += 1
                continue
            try:
                parsed = parse_telemetry_archive(path.read_bytes(), include_full_logs=False)
                rec["spd_eff"] = parsed["spd_eff"]
            except Exception:
                rec["spd_eff"] = {"v": SPD_EFF_FEATURE_VERSION, "b": []}
            updated += 1
        if updated > 0:
            self._save_index()
        return updated

    def ingest_bvm02_history(
        self,
        samples: list[dict[str, Any]],
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Deduplicate, merge, bound (90d / 65k samples), and persist BVM02 24/7 voltage samples."""
        by_minute: dict[int, dict[str, Any]] = {}
        for row in self._bvm02_samples:
            t_ms = int(row.get("t") or 0)
            if t_ms >= MIN_VALID_EPOCH_MS:
                by_minute[t_ms // 60_000] = row

        added = 0
        changed = False
        stat_samples: list[dict[str, Any]] = []
        for raw in samples or []:
            if not isinstance(raw, dict):
                continue
            try:
                t_ms = int(raw.get("t") or 0)
            except (TypeError, ValueError):
                continue
            if t_ms < MIN_VALID_EPOCH_MS:
                continue
            v_raw = raw.get("v")
            cv_raw = raw.get("cv")
            v: float | None = None
            if isinstance(v_raw, (int, float)) and not isinstance(v_raw, bool):
                v = round(float(v_raw), 2)
            elif isinstance(cv_raw, (int, float)) and not isinstance(cv_raw, bool) and cv_raw > 0:
                v = round(float(cv_raw) / 100.0, 2)
            if v is None or v < 6.0 or v > 36.0:
                continue

            entry: dict[str, Any] = {"t": t_ms, "v": v}
            eng = raw.get("eng")
            if eng is True or (isinstance(eng, (int, float)) and int(eng) != 0):
                entry["eng"] = 1
            temp_c = raw.get("temp_c")
            if isinstance(temp_c, (int, float)) and not isinstance(temp_c, bool):
                entry["temp_c"] = int(round(float(temp_c)))

            mk = t_ms // 60_000
            prev = by_minute.get(mk)
            if prev is None:
                by_minute[mk] = entry
                added += 1
                changed = True
                stat_row: dict[str, Any] = {"timestamp_ms": t_ms, "bvm02_voltage_v": v}
                if "temp_c" in entry:
                    stat_row["bvm02_temp_c"] = entry["temp_c"]
                stat_samples.append(stat_row)
            elif "temp_c" in entry and "temp_c" not in prev:
                prev["temp_c"] = entry["temp_c"]
                changed = True
                stat_samples.append({"timestamp_ms": t_ms, "bvm02_temp_c": entry["temp_c"]})

        if isinstance(meta, dict) and meta:
            merged_meta = dict(self._bvm02_meta)
            for k in (
                "mac",
                "name",
                "protocol",
                "protocol_label",
                "fw_version",
                "hw_version",
                "volts",
                "centivolts",
                "soc_pct",
                "status",
                "has_temp",
                "temp_c",
                "is_24v",
                "reading_at_ms",
                "synced_at_ms",
                "history_samples_total",
            ):
                if k in meta and meta[k] is not None:
                    merged_meta[k] = meta[k]
            merged_meta["updated_at"] = int(time.time())
            if merged_meta != self._bvm02_meta:
                self._bvm02_meta = merged_meta
                changed = True

        if changed:
            merged = sorted(by_minute.values(), key=lambda r: int(r["t"]))
            if merged:
                cutoff_ms = max(int(time.time() * 1000), int(merged[-1]["t"])) - BVM02_RETENTION_MS
                merged = [r for r in merged if int(r["t"]) >= cutoff_ms]
            if len(merged) > MAX_BVM02_SAMPLES:
                merged = merged[-MAX_BVM02_SAMPLES:]
            self._bvm02_samples = merged
            self._save_bvm02()

        return {
            "added": added,
            "total": len(self._bvm02_samples),
            "stat_samples": stat_samples,
        }

    def get_bvm02_samples(self, since_ms: int = 0) -> list[dict[str, Any]]:
        if since_ms <= 0:
            return list(self._bvm02_samples)
        return [s for s in self._bvm02_samples if int(s.get("t") or 0) >= since_ms]

    def get_bvm02_meta(self) -> dict[str, Any]:
        return dict(self._bvm02_meta)

    def shift_bvm02_history(
        self,
        before_ms: int,
        offset_ms: int,
        *,
        reason: str = "manual",
        mark_utc_realigned: bool = False,
        hits_before: int | None = None,
        hits_after: int | None = None,
    ) -> dict[str, Any]:
        """Shift stored BVM02 samples strictly older than before_ms by offset_ms, deduplicate, and persist.

        Samples at or after before_ms stay untouched and win on minute-bucket collisions so already-UTC
        readings are never overwritten by shifted legacy flash rows.
        """
        if not self._bvm02_samples or offset_ms == 0 or before_ms < MIN_VALID_EPOCH_MS:
            return {"shifted": 0, "total": len(self._bvm02_samples), "stat_samples": []}

        by_minute: dict[int, dict[str, Any]] = {}
        shifted = 0
        stat_samples: list[dict[str, Any]] = []

        # First insert shifted legacy rows, then overlay untouched (>= before_ms) rows so true-UTC wins collisions.
        unshifted_rows: list[dict[str, Any]] = []
        for row in self._bvm02_samples:
            t_ms = int(row.get("t") or 0)
            if t_ms < MIN_VALID_EPOCH_MS:
                continue
            if t_ms < before_ms:
                new_t = t_ms + offset_ms
                if new_t < MIN_VALID_EPOCH_MS:
                    continue
                new_row = dict(row)
                new_row["t"] = new_t
                by_minute[new_t // 60_000] = new_row
                shifted += 1
                stat_row: dict[str, Any] = {"timestamp_ms": new_t, "bvm02_voltage_v": new_row["v"]}
                if "temp_c" in new_row:
                    stat_row["bvm02_temp_c"] = new_row["temp_c"]
                stat_samples.append(stat_row)
            else:
                unshifted_rows.append(row)

        if shifted == 0:
            return {"shifted": 0, "total": len(self._bvm02_samples), "stat_samples": []}

        for row in unshifted_rows:
            t_ms = int(row.get("t") or 0)
            by_minute[t_ms // 60_000] = row

        merged = sorted(by_minute.values(), key=lambda r: int(r["t"]))
        if merged:
            cutoff_ms = max(int(time.time() * 1000), int(merged[-1]["t"])) - BVM02_RETENTION_MS
            merged = [r for r in merged if int(r["t"]) >= cutoff_ms]
        if len(merged) > MAX_BVM02_SAMPLES:
            merged = merged[-MAX_BVM02_SAMPLES:]
        self._bvm02_samples = merged

        meta = dict(self._bvm02_meta)
        info: dict[str, Any] = {
            "before_ms": int(before_ms),
            "offset_hours": round(offset_ms / 3_600_000.0, 2),
            "shifted": shifted,
            "reason": reason,
            "at": int(time.time()),
        }
        if hits_before is not None and hits_after is not None:
            info["hits_before"] = int(hits_before)
            info["hits_after"] = int(hits_after)
        if mark_utc_realigned:
            meta["utc_gap_realigned"] = info
        meta["last_clock_shift"] = info
        meta["updated_at"] = int(time.time())
        self._bvm02_meta = meta
        self._save_bvm02()

        return {
            "shifted": shifted,
            "total": len(self._bvm02_samples),
            "stat_samples": stat_samples,
        }

    def list_sessions(self, kind: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        items = self._index
        if kind:
            items = [r for r in items if r.get("kind") == kind]
        return list(reversed(items[-limit:]))

    def latest_drive(self) -> dict[str, Any] | None:
        drives = [r for r in self._index if r.get("kind") == "drive" and (r.get("distance_km") or 0) >= 0]
        return drives[-1] if drives else None

    def latest_charge(self) -> dict[str, Any] | None:
        charges = [r for r in self._index if r.get("kind") == "charge"]
        return charges[-1] if charges else None

    def list_archive_paths_sync(self) -> list[Path]:
        paths: list[Path] = []
        for rec in self._index:
            rel = rec.get("rel_path")
            if rel:
                p = self.archives_dir / rel
                if p.is_file():
                    paths.append(p)
        return paths

    def get_session_archive_path(self, session_id_or_filename: str) -> tuple[Path, str] | None:
        """Return (archive_path, filename) for a recorded session, or None if missing."""
        match = None
        for rec in reversed(self._index):
            if rec.get("id") == session_id_or_filename or rec.get("filename") == session_id_or_filename:
                match = rec
                break
        if not match:
            return None
        path = self.archives_dir / str(match.get("rel_path", ""))
        if not path.is_file():
            return None
        return path, str(match.get("filename") or path.name)

    def get_session_detail(self, session_id_or_filename: str) -> dict[str, Any] | None:
        match = None
        for rec in reversed(self._index):
            if rec.get("id") == session_id_or_filename or rec.get("filename") == session_id_or_filename:
                match = rec
                break
        if not match:
            return None
        path = self.archives_dir / str(match.get("rel_path", ""))
        if not path.is_file():
            return None
        detail = parse_telemetry_archive(path.read_bytes(), include_full_logs=True)
        detail["record"] = match
        return detail


def parse_telemetry_archive(tar_gz_bytes: bytes, include_full_logs: bool = False) -> dict[str, Any]:
    """Extract summary, 1 Hz / 5 s series, GPS route, statistics points, logcat, and crashes."""
    summary: dict[str, Any] = {}
    summary_md = ""
    driving_rows: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    logcat_text = ""
    wifi_log_text = ""
    crashes: dict[str, str] = {}

    with tarfile.open(fileobj=io.BytesIO(tar_gz_bytes), mode="r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            f = tf.extractfile(member)
            if f is None:
                continue
            text = f.read().decode("utf-8", errors="replace")
            name = member.name
            if name == "summary.json":
                try:
                    summary = json.loads(text)
                except ValueError:
                    summary = {}
            elif name == "summary.md":
                summary_md = text
            elif name == "driving.ndjson":
                for line in text.splitlines():
                    s = line.strip()
                    if s:
                        try:
                            driving_rows.append(json.loads(s))
                        except ValueError:
                            pass
            elif name == "events.ndjson":
                for line in text.splitlines():
                    s = line.strip()
                    if s:
                        try:
                            events.append(json.loads(s))
                        except ValueError:
                            pass
            elif name == "system-logcat.txt":
                logcat_text = text
            elif name == "wifi-session.log":
                wifi_log_text = text
            elif name.startswith("crashes/"):
                crashes[name.split("/", 1)[-1]] = text

    speeds: list[float] = []
    socs: list[float] = []
    kwhs: list[float] = []
    odos: list[float] = []
    soc12s: list[int] = []
    pack_temps: list[float] = []
    outside_temps: list[float] = []
    charge_kws: list[float] = []
    gps_track: list[dict[str, float]] = []
    series: list[dict[str, Any]] = []
    stat_samples: list[dict[str, Any]] = []

    min_rtc_ms = 1_577_836_800_000  # 2020-01-01T00:00:00Z
    timestamps: list[int] = [
        int(e["t"])
        for e in events
        if isinstance(e.get("t"), (int, float)) and e["t"] >= min_rtc_ms
    ]

    for row in driving_rows:
        ts = int(row.get("t") or 0)
        if ts >= min_rtc_ms:
            timestamps.append(ts)
        kind = row.get("k") or ("ev" if ("soc" in row or "hvSoc" in row or "lat" in row) else "dyn")

        spd = _num(row, "spd", "speedKmh")
        if spd is not None:
            speeds.append(spd)

        soc = _num(row, "hvSoc", "soc")
        if soc is not None and 0.0 <= soc <= 100.0:
            socs.append(soc)

        kwh = _num(row, "kwhSum", "kwh", "batKwhSum")
        if kwh is not None and kwh > 0:
            kwhs.append(kwh)

        odo = _num(row, "odoKm", "odo", "odometerKm")
        if odo is not None and odo > 0:
            odos.append(odo)

        s12 = _num(row, "soc12v", "s12")
        if s12 is not None and 0 <= s12 <= 100:
            soc12s.append(int(round(s12)))

        pt = _num(row, "hvTMin", "tMin", "hvTempMinC")
        if pt is not None and -50 <= pt <= 80:
            pack_temps.append(pt)

        ot = _num(row, "outC", "outTempC")
        if ot is not None and -39.5 < ot <= 70:
            outside_temps.append(ot)

        ckw = _num(row, "obcKw", "evseKw")
        if ckw is not None and 0.0 < ckw < 400.0:
            charge_kws.append(ckw)

        lat = _num(row, "lat", "gpsLat")
        lon = _num(row, "lon", "gpsLon")
        if lat is not None and lon is not None and (abs(lat) > 0.001 or abs(lon) > 0.001):
            gps_track.append({"t": ts, "lat": lat, "lon": lon, "spd": spd or 0.0})

        point: dict[str, Any] = {"t": ts, "k": kind}
        for src_k, dst_k in (
            ("spd", "spd"),
            ("speedKmh", "spd"),
            ("acc", "acc"),
            ("longAccel", "acc"),
            ("ped", "pdl"),
            ("pdl", "pdl"),
            ("accelPedal", "pdl"),
            ("brk", "brk"),
            ("brakePressure", "brk"),
            ("hvSoc", "soc"),
            ("soc", "soc"),
            ("soc12v", "s12"),
            ("s12", "s12"),
            ("hvTMin", "pack_c"),
            ("tMin", "pack_c"),
            ("hvTempMinC", "pack_c"),
            ("drvKw", "kw"),
            ("dtKw", "kw"),
            ("drivetrainKw", "kw"),
            ("acW", "ac_w"),
            ("htrW", "htr_w"),
            ("auxW", "aux_w"),
            ("obcKw", "chg_kw"),
            ("evseKw", "chg_kw"),
            ("outC", "out_c"),
        ):
            val = _num(row, src_k)
            if val is not None and dst_k not in point:
                point[dst_k] = round(val, 2)
        if len(point) > 2:
            series.append(point)

        if ts >= min_rtc_ms and (soc is not None or s12 is not None or pt is not None or odo is not None):
            stat_samples.append(
                {
                    "timestamp_ms": ts,
                    "hv_soc": soc,
                    "soc_12v": s12,
                    "pack_temp_c": pt,
                    "odometer_km": odo,
                    "energy_kwh": kwh,
                }
            )

    gps_track = _clean_gps_track(gps_track)
    raw_started_ms = int(summary.get("startedWallMs") or 0)
    raw_ended_ms = int(summary.get("endedWallMs") or 0)
    ended_ms = raw_ended_ms if raw_ended_ms >= min_rtc_ms else (max(timestamps) if timestamps else (raw_ended_ms or int(time.time() * 1000)))
    raw_dur_sec = int(summary.get("durationSec") or 0)
    if raw_started_ms >= min_rtc_ms:
        started_ms = raw_started_ms
    elif ended_ms >= min_rtc_ms and raw_dur_sec > 0:
        started_ms = ended_ms - (raw_dur_sec * 1000)
    elif timestamps:
        started_ms = min(timestamps)
    else:
        started_ms = raw_started_ms or ended_ms
    duration_sec = raw_dur_sec or max(0, round((ended_ms - started_ms) / 1000))

    digest = summary.get("driveDigest") if isinstance(summary.get("driveDigest"), dict) else {}
    distance_km = float(summary.get("tripKm") or digest.get("tripKm") or 0.0)
    if distance_km <= 0.0 and len(odos) >= 2 and odos[-1] >= odos[0]:
        distance_km = round(odos[-1] - odos[0], 2)
    if distance_km <= 0.0 and len(gps_track) >= 2:
        dist = 0.0
        for i in range(1, len(gps_track)):
            step = _haversine_km(
                gps_track[i - 1]["lat"],
                gps_track[i - 1]["lon"],
                gps_track[i]["lat"],
                gps_track[i]["lon"],
            )
            if step < 5.0:
                dist += step
        distance_km = round(dist, 2)

    hv_soc_start = socs[0] if socs else _num(summary, "hvSocStart") or _num(digest, "hvSocStart")
    hv_soc_end = socs[-1] if socs else _num(summary, "hvSocEnd") or _num(digest, "hvSocEnd")

    energy_used_kwh = 0.0
    if len(kwhs) >= 2 and kwhs[0] > kwhs[-1]:
        energy_used_kwh = round(kwhs[0] - kwhs[-1], 3)
    elif _num(digest, "energyUsedKwh") is not None and (_num(digest, "energyUsedKwh") or 0.0) > 0.0:
        energy_used_kwh = round(float(digest["energyUsedKwh"]), 3)
    elif hv_soc_start is not None and hv_soc_end is not None and hv_soc_start > hv_soc_end:
        energy_used_kwh = round(((hv_soc_start - hv_soc_end) / 100.0) * 74.0, 3)

    energy_added_kwh = 0.0
    if len(kwhs) >= 2 and kwhs[-1] > kwhs[0]:
        energy_added_kwh = round(kwhs[-1] - kwhs[0], 3)
    elif hv_soc_start is not None and hv_soc_end is not None and hv_soc_end > hv_soc_start:
        energy_added_kwh = round(((hv_soc_end - hv_soc_start) / 100.0) * 77.4, 3)

    max_charge_kw = round(max(charge_kws), 2) if charge_kws else 0.0
    is_charge_session = bool(
        energy_added_kwh >= 0.2
        or (hv_soc_start is not None and hv_soc_end is not None and (hv_soc_end - hv_soc_start) >= 1.0)
        or max_charge_kw >= 0.5
    )

    distance_mi = distance_km * KM_TO_MI
    mi_per_kwh = round(distance_mi / energy_used_kwh, 2) if (energy_used_kwh > 0.05 and distance_mi > 0.1) else None

    result: dict[str, Any] = {
        "summary": summary,
        "summary_md": summary_md,
        "started_ms": started_ms,
        "ended_ms": ended_ms,
        "duration_sec": duration_sec,
        "distance_km": round(distance_km, 2),
        "max_speed_kmh": round(max(speeds), 1) if speeds else float(summary.get("maxSpeedKmh") or digest.get("maxSpeedKmh") or 0.0),
        "hv_soc_start": round(hv_soc_start, 1) if hv_soc_start is not None else None,
        "hv_soc_end": round(hv_soc_end, 1) if hv_soc_end is not None else None,
        "energy_used_kwh": energy_used_kwh,
        "energy_added_kwh": energy_added_kwh,
        "max_charge_kw": max_charge_kw,
        "is_charge_session": is_charge_session,
        "mi_per_kwh": mi_per_kwh,
        "min_12v_soc": min(soc12s) if soc12s else None,
        "b12": extract_archive_12v_features(driving_rows, started_ms, ended_ms),
        "spd_eff": extract_speed_band_efficiency(
            series,
            round(sum(outside_temps) / len(outside_temps), 1) if outside_temps else None,
            energy_used_kwh,
        ),
        "pack_temp_min_c": round(min(pack_temps), 1) if pack_temps else None,
        "avg_outside_temp_c": round(sum(outside_temps) / len(outside_temps), 1) if outside_temps else None,
        "gps_track": gps_track,
        "series": series,
        "stat_samples": stat_samples,
        "crashes": crashes,
        "logcat_line_count": len(logcat_text.splitlines()) if logcat_text else 0,
    }
    if include_full_logs:
        result["events"] = events[-500:]
        result["logcat"] = logcat_text
        result["wifi_log"] = wifi_log_text
    return result


def _num(d: dict[str, Any], *keys: str) -> float | None:
    for k in keys:
        v = d.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and not math.isnan(v):
            return float(v)
    return None
