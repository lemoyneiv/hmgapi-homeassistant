"""Package and upload Gen5W diagnostic bundles directly to a GitHub repository via the Contents API."""

from __future__ import annotations

import base64
import io
import json
import re
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .const import VERSION
from .scrub import scrub_json_obj, scrub_tar_gz_bytes, scrub_text

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_GITHUB_API_BASE = "https://api.github.com"
_USER_AGENT = f"gen5w-homeassistant/{VERSION}"


class Gen5wGithubUploadError(RuntimeError):
    """Raised when packaging or uploading a diagnostic bundle to GitHub fails."""


def normalize_repo(repo: str) -> str:
    """Accept 'owner/repo' or a full GitHub URL and return 'owner/repo'."""
    s = (repo or "").strip()
    for prefix in ("https://github.com/", "http://github.com/", "github.com/"):
        if s.lower().startswith(prefix):
            s = s[len(prefix) :]
            break
    s = s.strip("/")
    if s.endswith(".git"):
        s = s[:-4]
    parts = [p for p in s.split("/") if p]
    if len(parts) >= 2:
        s = f"{parts[0]}/{parts[1]}"
    if not _REPO_RE.match(s):
        raise Gen5wGithubUploadError(
            f"Invalid GitHub repository '{repo}'. Expected 'owner/repo' (e.g. lemoyneiv/openlink-logs)."
        )
    return s


def normalize_prefix(prefix: str) -> str:
    cleaned = "/".join(p for p in (prefix or "").strip().split("/") if p and p not in (".", ".."))
    return cleaned or "probes"


def select_archives_for_upload(
    store: Any,
    scope: str = "24h",
    session_id: str | None = None,
    now_ts: float | None = None,
) -> tuple[list[dict[str, Any]], list[Path]]:
    """Select matching session records and on-disk archive paths from Gen5wTelemetryStore."""
    eff_now = time.time() if now_ts is None else float(now_ts)
    all_records: list[dict[str, Any]] = list(reversed(store.list_sessions(limit=500)))
    if not all_records:
        return [], []

    chosen_records: list[dict[str, Any]] = []
    if scope == "selected" and session_id:
        for rec in reversed(all_records):
            if rec.get("id") == session_id or rec.get("filename") == session_id:
                chosen_records = [rec]
                break
    elif scope == "latest_10":
        chosen_records = all_records[-10:]
    elif scope == "latest_25":
        chosen_records = all_records[-25:]
    else:
        # Default: last 24 hours (by ingested_at or ended_ms), falling back to latest 5 sessions
        cutoff = eff_now - 24 * 3600
        chosen_records = [
            rec
            for rec in all_records
            if float(rec.get("ingested_at") or 0) >= cutoff
            or (float(rec.get("ended_ms") or 0) / 1000.0) >= cutoff
        ]
        if not chosen_records:
            chosen_records = all_records[-5:]

    final_records: list[dict[str, Any]] = []
    final_paths: list[Path] = []
    for rec in chosen_records:
        rel = str(rec.get("rel_path") or "")
        if not rel:
            continue
        p = store.archives_dir / rel
        if p.is_file():
            final_records.append(rec)
            final_paths.append(p)
    return final_records, final_paths


def render_diagnostic_readme(
    vehicle_id: str,
    vehicle_name: str,
    bundle_filename: str,
    sessions: list[dict[str, Any]],
    live_state: dict[str, Any] | None,
    *,
    note: str = "",
    adb_files: list[str] | None = None,
    adb_status: str = "",
    scrub_pii: bool = False,
    now_ts: float | None = None,
) -> str:
    """Render a concise Markdown summary for GitHub browsing alongside the .tar.gz bundle."""
    eff_now = time.time() if now_ts is None else float(now_ts)
    dt_utc = datetime.fromtimestamp(eff_now, tz=timezone.utc)
    state = scrub_json_obj(live_state) if (scrub_pii and live_state is not None) else (live_state or {})
    veh = state.get("vehicle") if isinstance(state.get("vehicle"), dict) else {}
    net = state.get("network") if isinstance(state.get("network"), dict) else {}
    mods = (
        state.get("installed_mods", {}).get("mods", {})
        if isinstance(state.get("installed_mods"), dict)
        else {}
    )

    lines: list[str] = [
        f"# {vehicle_name} (`{vehicle_id}`) Diagnostic Bundle",
        "",
        f"- **Uploaded:** `{dt_utc.strftime('%Y-%m-%d %H:%M:%S UTC')}`",
        f"- **Bundle Archive:** [`{bundle_filename}`](./{bundle_filename})",
        f"- **Integration / Mod Version:** `gen5w` `{VERSION}` / car mod `{state.get('mod_version') or 'unknown'}`",
        f"- **PII/GPS Scrubbed:** `{'yes' if scrub_pii else 'no'}`",
    ]
    if adb_status:
        lines.append(f"- **Live Head-Unit ADB Logs:** {adb_status}")

    clean_note = (note or "").strip()
    if clean_note:
        if scrub_pii:
            clean_note = scrub_text(clean_note)
        lines.extend(["", "## Driver Note", "", clean_note])

    if veh:
        lines.extend(
            [
                "",
                "## Latest Vehicle Snapshot",
                "",
                f"- **Power Mode:** `{veh.get('power_mode', 'unknown')}` | **Parked:** `{veh.get('parked')}` | **PwrKeep Held:** `{veh.get('pwrkeep_held')}`",
                f"- **HV Battery:** `{veh.get('hv_soc')}%` (`{veh.get('hv_energy_kwh')} kWh`, SOH `{veh.get('hv_soh')}%`, min temp `{veh.get('hv_pack_temp_min_c')} °C`)",
                f"- **12V Aux:** `{veh.get('soc_12v')}%` (LDC charging: `{veh.get('ldc_12v_charging')}`, saver: `{veh.get('saver_12v')}`)",
                f"- **EVSE:** plugged `{veh.get('plugged_in')}`, charging `{veh.get('charging')}`, AC `{veh.get('ac_charge_kw')} kW`",
                f"- **Wi-Fi:** `{net.get('wifi_ip') or 'offline'}` (`{net.get('wifi_rssi')} dBm`, ADB active: `{net.get('adb_active')}`)",
            ]
        )

    if isinstance(mods, dict) and mods:
        enabled_mods = [
            f"`{name}@{info.get('version', '?')}`"
            for name, info in sorted(mods.items())
            if isinstance(info, dict) and info.get("enabled")
        ]
        disabled_mods = [
            f"`{name}@{info.get('version', '?')}`"
            for name, info in sorted(mods.items())
            if isinstance(info, dict) and not info.get("enabled")
        ]
        lines.extend(["", "## Installed Mods", ""])
        if enabled_mods:
            lines.append("- **Enabled:** " + ", ".join(enabled_mods))
        if disabled_mods:
            lines.append("- **Disabled:** " + ", ".join(disabled_mods))

    lines.extend(["", f"## Included Telemetry Sessions ({len(sessions)})", ""])
    if sessions:
        lines.append("| Kind | Started (UTC) | Duration | Dist (km) | HV SoC | 12V Min | Crashes | Archive |")
        lines.append("|------|---------------|----------|-----------|--------|---------|---------|---------|")
        for s in sessions:
            started_ms = s.get("started_ms") or (int(s.get("ingested_at") or 0) * 1000)
            started_str = (
                datetime.fromtimestamp(started_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                if started_ms
                else "—"
            )
            dur = f"{int(s.get('duration_sec') or 0)}s"
            dist = f"{float(s.get('distance_km') or 0):.2f}"
            soc = (
                f"{s.get('hv_soc_start')}%→{s.get('hv_soc_end')}%"
                if s.get("hv_soc_start") is not None
                else "—"
            )
            s12 = f"{s.get('min_12v_soc')}%" if s.get("min_12v_soc") is not None else "—"
            crashes = str(int(s.get("crash_count") or 0))
            fname = str(s.get("filename") or s.get("id") or "")
            lines.append(f"| `{s.get('kind', '?')}` | `{started_str}` | {dur} | {dist} | {soc} | {s12} | {crashes} | `{fname}` |")
    else:
        lines.append("_No HA-stored telemetry archives matched this scope._")

    if adb_files:
        lines.extend(["", f"## Included Live Head-Unit ADB Logs (`headunit-logs/`, {len(adb_files)} files)", ""])
        lines.append(", ".join(f"`{name}`" for name in sorted(adb_files)))

    lines.append("")
    return "\n".join(lines)


def build_github_diagnostic_bundle(
    vehicle_id: str,
    vehicle_name: str,
    bundle_filename: str,
    sessions: list[dict[str, Any]],
    archive_paths: list[Path],
    live_state: dict[str, Any] | None = None,
    *,
    note: str = "",
    adb_logs: dict[str, bytes] | None = None,
    adb_status: str = "",
    scrub_pii: bool = False,
    now_ts: float | None = None,
) -> tuple[bytes, str]:
    """Build a single .tar.gz bundle (plus Markdown README) ready for GitHub upload."""
    eff_now = time.time() if now_ts is None else float(now_ts)
    mtime = int(eff_now)
    adb_map = adb_logs or {}

    readme_md = render_diagnostic_readme(
        vehicle_id=vehicle_id,
        vehicle_name=vehicle_name,
        bundle_filename=bundle_filename,
        sessions=sessions,
        live_state=live_state,
        note=note,
        adb_files=list(adb_map.keys()),
        adb_status=adb_status,
        scrub_pii=scrub_pii,
        now_ts=eff_now,
    )

    dst_buf = io.BytesIO()
    with tarfile.open(fileobj=dst_buf, mode="w:gz") as bundle:
        def _add_bytes(arcname: str, payload: bytes) -> None:
            info = tarfile.TarInfo(name=arcname)
            info.size = len(payload)
            info.mtime = mtime
            info.mode = 0o644
            bundle.addfile(info, io.BytesIO(payload))

        _add_bytes("README.md", readme_md.encode("utf-8"))

        if live_state is not None:
            state_obj = scrub_json_obj(live_state) if scrub_pii else live_state
            _add_bytes("latest_state.json", json.dumps(state_obj, indent=2).encode("utf-8"))

        for path in archive_paths:
            if not path.is_file():
                continue
            try:
                raw = path.read_bytes()
                inner = scrub_tar_gz_bytes(raw) if scrub_pii else raw
            except Exception:
                continue
            _add_bytes(f"archives/{path.name}", inner)

        for name, raw_bytes in sorted(adb_map.items()):
            safe = "".join(c for c in name if c.isalnum() or c in "._-") or "log.txt"
            if scrub_pii:
                payload = scrub_text(raw_bytes.decode("utf-8", errors="replace")).encode("utf-8")
            else:
                payload = raw_bytes
            _add_bytes(f"headunit-logs/{safe}", payload)

    return dst_buf.getvalue(), readme_md


def _github_request_json(
    method: str,
    url: str,
    token: str,
    body: dict[str, Any] | None = None,
    timeout: float = 30.0,
) -> tuple[int, dict[str, Any]]:
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": _USER_AGENT,
    }
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {"message": raw[:300]}
        return err.code, parsed
    except Exception as err:
        raise Gen5wGithubUploadError(f"GitHub API request failed: {err}") from err


def upload_file_to_github_sync(
    repo: str,
    branch: str,
    repo_path: str,
    content_bytes: bytes,
    token: str,
    commit_message: str,
    *,
    allow_update: bool = True,
) -> dict[str, Any]:
    """Create or update a single file in a GitHub repository via the Contents API."""
    norm_repo = normalize_repo(repo)
    norm_branch = (branch or "main").strip() or "main"
    clean_path = "/".join(p for p in repo_path.strip("/").split("/") if p)
    quoted_path = urllib.parse.quote(clean_path, safe="/")
    base_url = f"{_GITHUB_API_BASE}/repos/{norm_repo}/contents/{quoted_path}"

    existing_sha: str | None = None
    if allow_update:
        get_url = f"{base_url}?ref={urllib.parse.quote(norm_branch, safe='')}"
        status, payload = _github_request_json("GET", get_url, token, timeout=15.0)
        if status == 200 and isinstance(payload, dict) and payload.get("sha"):
            existing_sha = str(payload["sha"])
        elif status in (401, 403):
            msg = payload.get("message") or "Authentication failed"
            raise Gen5wGithubUploadError(
                f"GitHub authentication error ({status}): {msg}. Verify your PAT has 'Contents: Read and write' on {norm_repo}."
            )
        elif status not in (404,):
            msg = payload.get("message") or f"HTTP {status}"
            raise Gen5wGithubUploadError(f"GitHub pre-check failed ({status}) for {clean_path}: {msg}")

    put_body: dict[str, Any] = {
        "message": commit_message,
        "content": base64.b64encode(content_bytes).decode("ascii"),
        "branch": norm_branch,
    }
    if existing_sha:
        put_body["sha"] = existing_sha

    status, payload = _github_request_json("PUT", base_url, token, body=put_body, timeout=45.0)
    if status not in (200, 201):
        msg = payload.get("message") or f"HTTP {status}"
        raise Gen5wGithubUploadError(f"GitHub upload failed ({status}) for {clean_path}: {msg}")

    content_meta = payload.get("content") if isinstance(payload.get("content"), dict) else {}
    commit_meta = payload.get("commit") if isinstance(payload.get("commit"), dict) else {}
    return {
        "path": clean_path,
        "html_url": str(
            content_meta.get("html_url")
            or f"https://github.com/{norm_repo}/blob/{norm_branch}/{clean_path}"
        ),
        "commit_sha": str(commit_meta.get("sha") or "")[:12],
    }


def upload_diagnostic_bundle_to_github_sync(
    *,
    repo: str,
    branch: str,
    prefix: str,
    token: str,
    vehicle_id: str,
    vehicle_name: str,
    sessions: list[dict[str, Any]],
    archive_paths: list[Path],
    live_state: dict[str, Any] | None = None,
    note: str = "",
    adb_logs: dict[str, bytes] | None = None,
    adb_status: str = "",
    scrub_pii: bool = False,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Package and upload a dated .tar.gz bundle + browsable README.md to GitHub."""
    if not (token or "").strip():
        raise Gen5wGithubUploadError(
            "GitHub Personal Access Token is not configured. Open Settings -> Devices & Services -> Gen5W -> Configure."
        )
    norm_repo = normalize_repo(repo)
    norm_branch = (branch or "main").strip() or "main"
    norm_prefix = normalize_prefix(prefix)
    eff_now = time.time() if now_ts is None else float(now_ts)
    dt_local = datetime.fromtimestamp(eff_now)
    day_str = dt_local.strftime("%Y-%m-%d")
    stamp_str = dt_local.strftime("%Y%m%d-%H%M%S")
    safe_vid = "".join(c for c in vehicle_id if c.isalnum() or c in "._-") or "gen5w"

    bundle_filename = f"gen5w-bundle-{stamp_str}.tar.gz"
    bundle_bytes, readme_md = build_github_diagnostic_bundle(
        vehicle_id=safe_vid,
        vehicle_name=vehicle_name,
        bundle_filename=bundle_filename,
        sessions=sessions,
        archive_paths=archive_paths,
        live_state=live_state,
        note=note,
        adb_logs=adb_logs,
        adb_status=adb_status,
        scrub_pii=scrub_pii,
        now_ts=eff_now,
    )

    if len(bundle_bytes) > 24 * 1024 * 1024:
        raise Gen5wGithubUploadError(
            f"Packaged bundle is {len(bundle_bytes) / (1024 * 1024):.1f} MB, exceeding GitHub's 24 MB Contents API limit. Choose a narrower scope."
        )

    folder_rel = f"{norm_prefix}/{day_str}/{safe_vid}"
    bundle_path = f"{folder_rel}/{bundle_filename}"
    readme_path = f"{folder_rel}/README.md"
    note_suffix = f" — {note.strip()[:60]}" if (note or "").strip() else ""

    bundle_res = upload_file_to_github_sync(
        norm_repo,
        norm_branch,
        bundle_path,
        bundle_bytes,
        token.strip(),
        f"Upload Gen5W diagnostic bundle ({safe_vid} {stamp_str}){note_suffix}",
        allow_update=False,
    )
    readme_res = upload_file_to_github_sync(
        norm_repo,
        norm_branch,
        readme_path,
        readme_md.encode("utf-8"),
        token.strip(),
        f"Update Gen5W diagnostic README ({safe_vid} {stamp_str}){note_suffix}",
        allow_update=True,
    )

    folder_url = f"https://github.com/{norm_repo}/tree/{norm_branch}/{folder_rel}"
    return {
        "ok": True,
        "repo": norm_repo,
        "branch": norm_branch,
        "folder_path": folder_rel,
        "folder_url": folder_url,
        "bundle_path": bundle_res["path"],
        "bundle_url": bundle_res["html_url"],
        "readme_url": readme_res["html_url"],
        "commit_sha": readme_res["commit_sha"] or bundle_res["commit_sha"],
        "bundle_bytes": len(bundle_bytes),
        "archive_count": len(archive_paths),
        "adb_file_count": len(adb_logs or {}),
        "adb_status": adb_status,
        "scrub_pii": scrub_pii,
    }
