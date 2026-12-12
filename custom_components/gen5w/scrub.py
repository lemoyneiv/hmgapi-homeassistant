"""PII, GPS, MAC, SSID, and IP scrubber for safe external diagnostic bundle exports."""

from __future__ import annotations

import io
import json
import re
import tarfile
import time
from pathlib import Path
from typing import Any

_MAC_RE = re.compile(r"\b(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}\b")
_IPV4_RE = re.compile(
    r"\b(?!127\.0\.0\.1\b)(?!0\.0\.0\.0\b)"
    r"(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b"
)
_VIN_RE = re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b")
_SSID_KV_RE = re.compile(r'(?i)(\bssid\s*[=:]\s*)(?:"[^"]*"|\'[^\']*\'|[^\s,;]+)')
_TOKEN_RE = re.compile(r"\bgha1_[A-Za-z0-9_-]{12,}\b")
_FLOAT_COORD_KV_RE = re.compile(
    r'(?i)("(?:gps_?lat|gps_?lon|lat|lon|latitude|longitude)"\s*:\s*)(-?\d+\.\d+)'
)

_DROP_LOCATION_KEYS = {
    "lat",
    "lon",
    "gpsLat",
    "gpsLon",
    "gps_lat",
    "gps_lon",
    "latitude",
    "longitude",
}


def scrub_text(text: str) -> str:
    """Scrub MAC addresses, LAN/WAN IPs, SSIDs, VINs, tokens, and coordinate literals from text."""
    if not text:
        return ""
    out = _TOKEN_RE.sub("[REDACTED_TOKEN]", text)
    out = _MAC_RE.sub("XX:XX:XX:XX:XX:XX", out)
    out = _SSID_KV_RE.sub(r'\1"[REDACTED_SSID]"', out)
    out = _FLOAT_COORD_KV_RE.sub(r"\g<1>0.0", out)
    out = _IPV4_RE.sub("x.x.x.x", out)
    out = _VIN_RE.sub("[REDACTED_VIN]", out)
    return out


def scrub_json_obj(value: Any) -> Any:
    """Recursively scrub location keys and sensitive string literals in parsed JSON structures."""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            if k in _DROP_LOCATION_KEYS:
                continue
            if k.lower() in {"scoped_token", "token", "ssid", "bssid", "unlock_pin"}:
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = scrub_json_obj(v)
        return cleaned
    if isinstance(value, list):
        return [scrub_json_obj(item) for item in value]
    if isinstance(value, str):
        return scrub_text(value)
    return value


def scrub_ndjson(raw: str) -> str:
    """Scrub line-delimited JSON while stripping GPS fields and preserving valid JSON syntax."""
    out_lines: list[str] = []
    for line in raw.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            parsed = json.loads(s)
            out_lines.append(json.dumps(scrub_json_obj(parsed), separators=(",", ":")))
        except ValueError:
            out_lines.append(scrub_text(s))
    return "\n".join(out_lines) + ("\n" if out_lines else "")


def scrub_tar_gz_bytes(archive_bytes: bytes) -> bytes:
    """Re-pack a telemetry .tar.gz archive with all GPS coordinates, IPs, MACs, and SSIDs scrubbed."""
    src_buf = io.BytesIO(archive_bytes)
    dst_buf = io.BytesIO()
    now_ts = int(time.time())

    with tarfile.open(fileobj=src_buf, mode="r:gz") as src_tf, tarfile.open(
        fileobj=dst_buf, mode="w:gz"
    ) as dst_tf:
        for member in src_tf.getmembers():
            if not member.isfile():
                continue
            extracted = src_tf.extractfile(member)
            if extracted is None:
                continue
            raw_bytes = extracted.read()
            text = raw_bytes.decode("utf-8", errors="replace")
            name_lower = member.name.lower()
            if name_lower.endswith(".json"):
                try:
                    scrubbed_str = json.dumps(scrub_json_obj(json.loads(text)), indent=2)
                except ValueError:
                    scrubbed_str = scrub_text(text)
            elif name_lower.endswith(".ndjson"):
                scrubbed_str = scrub_ndjson(text)
            else:
                scrubbed_str = scrub_text(text)

            payload = scrubbed_str.encode("utf-8")
            info = tarfile.TarInfo(name=member.name)
            info.size = len(payload)
            info.mtime = member.mtime or now_ts
            info.mode = 0o644
            dst_tf.addfile(info, io.BytesIO(payload))

    return dst_buf.getvalue()


def build_scrubbed_diagnostic_bundle(
    archive_paths: list[Path],
    live_state: dict[str, Any] | None = None,
    max_archives: int = 10,
) -> bytes:
    """Build a single shareable, PII-free diagnostic .tar.gz containing recent sessions & live state."""
    dst_buf = io.BytesIO()
    now_ts = int(time.time())

    with tarfile.open(fileobj=dst_buf, mode="w:gz") as bundle:
        if live_state is not None:
            safe_state = json.dumps(scrub_json_obj(live_state), indent=2).encode("utf-8")
            st_info = tarfile.TarInfo(name="live-state-scrubbed.json")
            st_info.size = len(safe_state)
            st_info.mtime = now_ts
            st_info.mode = 0o644
            bundle.addfile(st_info, io.BytesIO(safe_state))

        selected = sorted(archive_paths, key=lambda p: p.name)[-max_archives:]
        for path in selected:
            if not path.is_file():
                continue
            try:
                scrubbed_inner = scrub_tar_gz_bytes(path.read_bytes())
            except Exception:
                continue
            info = tarfile.TarInfo(name=f"archives/{path.name}")
            info.size = len(scrubbed_inner)
            info.mtime = now_ts
            info.mode = 0o644
            bundle.addfile(info, io.BytesIO(scrubbed_inner))

    return dst_buf.getvalue()
