"""Pure-Python asyncio Wireless ADB (:5555) client & HMG-API mod OTA bootstrapper for Gen5W."""

from __future__ import annotations

import asyncio
import io
import json
import struct
import time
import urllib.request
import zipfile
from typing import Any

from .const import DEFAULT_ADB_PORT, GITHUB_REPO, LEGACY_OPENLINK_MOD_ID, MOD_ID

CMD_SYNC = 0x434E5953
CMD_CNXN = 0x4E584E43
CMD_AUTH = 0x48545541
CMD_OPEN = 0x4E45504F
CMD_OKAY = 0x59414B4F
CMD_CLSE = 0x45534C43
CMD_WRTE = 0x45545257

ADB_VERSION = 0x01000000
KITKAT_SAFE_MAXDATA = 4096

SYNC_SEND = b"SEND"
SYNC_RECV = b"RECV"
SYNC_DATA = b"DATA"
SYNC_DONE = b"DONE"
SYNC_OKAY = b"OKAY"
SYNC_FAIL = b"FAIL"
SYNC_QUIT = b"QUIT"


class Gen5wAdbError(RuntimeError):
    """Raised when a Wireless ADB connection or command fails."""


def _pack_adb_packet(command: int, arg0: int, arg1: int, payload: bytes = b"") -> bytes:
    checksum = sum(payload) & 0xFFFFFFFF
    magic = command ^ 0xFFFFFFFF
    header = struct.pack("<6I", command, arg0, arg1, len(payload), checksum, magic)
    return header + payload


class AsyncGen5wAdbClient:
    """Zero-dependency pure-Python asyncio ADB TCP & SYNC client for Gen5W head units."""

    def __init__(self, host: str, port: int = DEFAULT_ADB_PORT, timeout: float = 15.0) -> None:
        self.host = host.strip()
        self.port = int(port or DEFAULT_ADB_PORT)
        self.timeout = timeout
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._maxdata: int = KITKAT_SAFE_MAXDATA
        self._next_local_id: int = 1
        self.banner: str = ""

    async def __aenter__(self) -> AsyncGen5wAdbClient:
        await self.connect()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def connect(self) -> str:
        if not self.host:
            raise Gen5wAdbError("Car IP address is empty")
        connect_timeout = min(self.timeout, 8.0)
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port),
                timeout=connect_timeout,
            )
        except asyncio.TimeoutError as err:
            raise Gen5wAdbError(
                f"Unable to connect to {self.host}:{self.port}: timed out after {connect_timeout:.0f}s"
            ) from err
        except Exception as err:
            detail = str(err) or type(err).__name__
            raise Gen5wAdbError(f"Unable to connect to {self.host}:{self.port}: {detail}") from err

        await self._send(CMD_CNXN, ADB_VERSION, KITKAT_SAFE_MAXDATA, b"host::gen5w-ha\x00")
        cmd, _arg0, maxdata, data = await self._recv_packet()
        if cmd == CMD_AUTH:
            await self.close()
            raise Gen5wAdbError(
                "Target adbd requested RSA AUTH; Gen5W head units use unauthenticated Home Wi-Fi adbd"
            )
        if cmd != CMD_CNXN:
            await self.close()
            raise Gen5wAdbError(f"Unexpected ADB handshake response: 0x{cmd:08X}")
        if maxdata and maxdata > 256:
            self._maxdata = min(int(maxdata), KITKAT_SAFE_MAXDATA)
        self.banner = data.decode("utf-8", errors="replace").rstrip("\x00")
        return self.banner

    async def close(self) -> None:
        writer = self._writer
        self._writer = None
        self._reader = None
        if writer is not None:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def shell(self, command: str, timeout: float | None = None) -> str:
        raw = await self._run_stream(f"shell:{command}\x00".encode("utf-8"), timeout=timeout)
        return raw.decode("utf-8", errors="replace")

    async def push_bytes(
        self,
        remote_path: str,
        content: bytes,
        mode: int = 0o644,
        mtime: int | None = None,
    ) -> None:
        """Push raw bytes to remote_path using the ADB SYNC subprotocol."""
        local_id, remote_id = await self._open_stream(b"sync:\x00")
        try:
            spec = f"{remote_path},{0o100000 | (mode & 0o777)}".encode("utf-8")
            sync_buf = bytearray()
            sync_buf.extend(struct.pack("<4sI", SYNC_SEND, len(spec)))
            sync_buf.extend(spec)

            chunk_limit = min(2048, self._maxdata - 16)
            offset = 0
            while offset < len(content):
                piece = content[offset : offset + chunk_limit]
                sync_buf.extend(struct.pack("<4sI", SYNC_DATA, len(piece)))
                sync_buf.extend(piece)
                offset += len(piece)
                while len(sync_buf) >= self._maxdata:
                    await self._write_stream_chunk(local_id, remote_id, bytes(sync_buf[: self._maxdata]))
                    del sync_buf[: self._maxdata]

            ts = int(time.time()) if mtime is None else int(mtime)
            sync_buf.extend(struct.pack("<4sI", SYNC_DONE, ts))
            while sync_buf:
                part = bytes(sync_buf[: self._maxdata])
                del sync_buf[: self._maxdata]
                await self._write_stream_chunk(local_id, remote_id, part)

            resp = await self._read_sync_reply(local_id, remote_id)
            if resp.startswith(SYNC_FAIL):
                msg_len = struct.unpack("<I", resp[4:8])[0] if len(resp) >= 8 else 0
                detail = resp[8 : 8 + msg_len].decode("utf-8", errors="replace")
                raise Gen5wAdbError(f"ADB push failed for {remote_path}: {detail}")
            if not resp.startswith(SYNC_OKAY):
                raise Gen5wAdbError(f"Unexpected ADB SYNC reply for {remote_path}: {resp[:16]!r}")

            await self._write_stream_chunk(local_id, remote_id, struct.pack("<4sI", SYNC_QUIT, 0))
        finally:
            await self._send(CMD_CLSE, local_id, remote_id)

    async def pull_bytes(self, remote_path: str) -> bytes:
        """Pull a file from the head unit via the ADB SYNC RECV subprotocol."""
        local_id, remote_id = await self._open_stream(b"sync:\x00")
        try:
            path_bytes = remote_path.encode("utf-8")
            req = struct.pack("<4sI", SYNC_RECV, len(path_bytes)) + path_bytes
            await self._write_stream_chunk(local_id, remote_id, req)

            buf = bytearray()
            out = bytearray()
            while True:
                while len(buf) < 8:
                    chunk = await self._read_stream_chunk(local_id, remote_id)
                    if chunk is None:
                        raise Gen5wAdbError(f"EOF while pulling {remote_path}")
                    buf.extend(chunk)
                tag = bytes(buf[:4])
                length = struct.unpack("<I", buf[4:8])[0]
                if tag == SYNC_DONE:
                    break
                while len(buf) < 8 + length:
                    chunk = await self._read_stream_chunk(local_id, remote_id)
                    if chunk is None:
                        raise Gen5wAdbError(f"Truncated SYNC DATA pulling {remote_path}")
                    buf.extend(chunk)
                payload = bytes(buf[8 : 8 + length])
                del buf[: 8 + length]
                if tag == SYNC_FAIL:
                    raise Gen5wAdbError(
                        f"ADB pull failed for {remote_path}: {payload.decode('utf-8', errors='replace')}"
                    )
                if tag != SYNC_DATA:
                    raise Gen5wAdbError(f"Unexpected SYNC tag {tag!r} pulling {remote_path}")
                out.extend(payload)

            await self._write_stream_chunk(local_id, remote_id, struct.pack("<4sI", SYNC_QUIT, 0))
            return bytes(out)
        finally:
            await self._send(CMD_CLSE, local_id, remote_id)

    async def _run_stream(self, destination: bytes, timeout: float | None = None) -> bytes:
        eff_timeout = timeout or self.timeout
        local_id, remote_id = await asyncio.wait_for(self._open_stream(destination), timeout=eff_timeout)
        collected = bytearray()
        while True:
            cmd, arg0, arg1, data = await asyncio.wait_for(self._recv_packet(), timeout=eff_timeout)
            if cmd == CMD_WRTE and arg1 == local_id:
                collected.extend(data)
                await self._send(CMD_OKAY, local_id, remote_id)
            elif cmd == CMD_CLSE and (arg1 == local_id or arg1 == 0):
                await self._send(CMD_CLSE, local_id, remote_id)
                break
        return bytes(collected)

    async def _open_stream(self, destination: bytes) -> tuple[int, int]:
        local_id = self._next_local_id
        self._next_local_id += 1
        await self._send(CMD_OPEN, local_id, 0, destination)
        while True:
            cmd, arg0, arg1, _data = await self._recv_packet()
            if cmd == CMD_OKAY and arg1 == local_id:
                return local_id, arg0
            if cmd == CMD_CLSE and arg1 == local_id:
                raise Gen5wAdbError(f"Remote adbd rejected stream {destination!r}")

    async def _write_stream_chunk(self, local_id: int, remote_id: int, data: bytes) -> None:
        await self._send(CMD_WRTE, local_id, remote_id, data)
        while True:
            cmd, _arg0, arg1, _payload = await self._recv_packet()
            if cmd == CMD_OKAY and arg1 == local_id:
                return
            if cmd == CMD_CLSE and arg1 == local_id:
                raise Gen5wAdbError("ADB stream closed during write")

    async def _read_sync_reply(self, local_id: int, remote_id: int) -> bytes:
        buf = bytearray()
        while len(buf) < 8:
            chunk = await self._read_stream_chunk(local_id, remote_id)
            if chunk is None:
                break
            buf.extend(chunk)
        return bytes(buf)

    async def _read_stream_chunk(self, local_id: int, remote_id: int) -> bytes | None:
        while True:
            cmd, _arg0, arg1, data = await self._recv_packet()
            if cmd == CMD_WRTE and arg1 == local_id:
                await self._send(CMD_OKAY, local_id, remote_id)
                return data
            if cmd == CMD_CLSE and (arg1 == local_id or arg1 == 0):
                return None

    async def _send(self, command: int, arg0: int, arg1: int, payload: bytes = b"") -> None:
        if self._writer is None:
            raise Gen5wAdbError("ADB socket not connected")
        self._writer.write(_pack_adb_packet(command, arg0, arg1, payload))
        await self._writer.drain()

    async def _recv_packet(self) -> tuple[int, int, int, bytes]:
        if self._reader is None:
            raise Gen5wAdbError("ADB socket not connected")
        hdr = await asyncio.wait_for(self._reader.readexactly(24), timeout=self.timeout)
        cmd, arg0, arg1, data_len, _chk, _magic = struct.unpack("<6I", hdr)
        payload = b""
        if data_len > 0:
            if data_len > 16 * 1024 * 1024:
                raise Gen5wAdbError(f"Oversized ADB packet: {data_len}")
            payload = await asyncio.wait_for(self._reader.readexactly(data_len), timeout=self.timeout)
        return cmd, arg0, arg1, payload


async def bootstrap_vehicle_over_adb(
    host: str,
    port: int,
    config_payload: dict[str, Any],
    mod_zip_bytes: bytes | None = None,
    disable_openlink: bool = True,
) -> dict[str, Any]:
    """Wirelessly install/update hmgapi-homeassistant, write scoped config.json, and disable OpenLink."""
    steps: list[str] = []
    config_bytes = json.dumps(config_payload, indent=2).encode("utf-8")

    async with AsyncGen5wAdbClient(host, port, timeout=45.0) as adb:
        ver_out = (await adb.shell("H=/data/hmgapi/bin/hmgapid; [ -x \"$H\" ] || H=hmgapid; \"$H\" version")).strip()
        steps.append(f"Connected to head unit ({ver_out or adb.banner})")

        if mod_zip_bytes:
            remote_zip = f"/data/local/tmp/{MOD_ID}-bootstrap.zip"
            await adb.push_bytes(remote_zip, mod_zip_bytes, mode=0o644)
            install_cmd = (
                "H=/data/hmgapi/bin/hmgapid; [ -x \"$H\" ] || H=hmgapid; "
                f"\"$H\" engine install {remote_zip} && "
                f"rm -f {remote_zip}"
            )
            inst_out = (await adb.shell(install_cmd, timeout=60.0)).strip()
            steps.append(f"Mod install: {inst_out or 'OK'}")

        if disable_openlink:
            dis_cmd = (
                "H=/data/hmgapi/bin/hmgapid; [ -x \"$H\" ] || H=hmgapid; "
                f"\"$H\" disable {LEGACY_OPENLINK_MOD_ID} 2>/dev/null || true"
            )
            await adb.shell(dis_cmd, timeout=20.0)
            steps.append(f"Disabled {LEGACY_OPENLINK_MOD_ID}")

        await adb.push_bytes("/data/local/tmp/gen5w-ha-config.json", config_bytes, mode=0o600)
        vault_cmd = (
            "H=/data/hmgapi/bin/hmgapid; [ -x \"$H\" ] || H=hmgapid; "
            f"\"$H\" sh 'mkdir -p /data/hmgapi/mods-data/{MOD_ID} && "
            f"chmod 700 /data/hmgapi/mods-data/{MOD_ID} && "
            f"cp /data/local/tmp/gen5w-ha-config.json /data/hmgapi/mods-data/{MOD_ID}/config.json && "
            f"chmod 600 /data/hmgapi/mods-data/{MOD_ID}/config.json && "
            "rm -f /data/local/tmp/gen5w-ha-config.json'"
        )
        await adb.shell(vault_cmd, timeout=20.0)
        steps.append("Provisioned scoped Home Assistant config vault")

        apply_cmd = (
            "H=/data/hmgapi/bin/hmgapid; [ -x \"$H\" ] || H=hmgapid; "
            "\"$H\" engine apply && \"$H\" engine apps && "
            f"(\"$H\" service-restart {MOD_ID} daemon 2>/dev/null || \"$H\" service-start {MOD_ID} daemon 2>/dev/null || true) && "
            "(/system/bin/am startservice --user 0 -n dev.lemoyne.homeassistant/.HaService 2>/dev/null || true)"
        )
        apply_out = (await adb.shell(apply_cmd, timeout=60.0)).strip()
        steps.append(f"Engine apply & service restart: {apply_out.splitlines()[-1] if apply_out else 'OK'}")

    return {"ok": True, "steps": steps}


def detect_mod_package_format(filename: str, zip_bytes: bytes) -> dict[str, str]:
    """Auto-detect whether an uploaded .zip is a NEMESIS package or an HMG-API mod archive."""
    pkg_id = ""
    pkg_name = ""
    pkg_version = ""
    fmt = ""

    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            names = zf.namelist()
            lower_map = {n.lower(): n for n in names}
            if "nemesis.data" in lower_map:
                fmt = "nemesis"
                raw = zf.read(lower_map["nemesis.data"]).decode("utf-8", errors="replace")
                for line in raw.splitlines():
                    s = line.strip()
                    if not s or s.startswith("#") or s.startswith("[") or "=" not in s:
                        continue
                    k, v = s.split("=", 1)
                    k = k.strip().lower()
                    v = v.strip().strip('"').strip("'")
                    if k == "id" and not pkg_id:
                        pkg_id = v
                    elif k == "name" and not pkg_name:
                        pkg_name = v
                    elif k == "package-version" and not pkg_version:
                        pkg_version = v
            elif "mod.json" in lower_map:
                fmt = "hmgapi"
                try:
                    meta = json.loads(zf.read(lower_map["mod.json"]).decode("utf-8", errors="replace"))
                    if isinstance(meta, dict):
                        pkg_id = str(meta.get("id") or "")
                        pkg_name = str(meta.get("name") or "")
                        pkg_version = str(meta.get("version") or "")
                except ValueError:
                    pass
    except zipfile.BadZipFile:
        pass

    if not fmt:
        fmt = "nemesis" if "nemesis" in (filename or "").lower() else "hmgapi"

    return {
        "format": fmt,
        "id": pkg_id,
        "name": pkg_name,
        "version": pkg_version,
    }


async def install_mod_zip_over_adb(
    host: str,
    port: int,
    filename: str,
    zip_bytes: bytes,
) -> dict[str, Any]:
    """Push any signed HMG-API mod .zip or NEMESIS package .zip over Wireless ADB and apply live."""
    safe_name = "".join(c for c in filename if c.isalnum() or c in "._-") or "mod-update.zip"
    remote_zip = f"/data/local/tmp/{safe_name}"
    meta = detect_mod_package_format(safe_name, zip_bytes)
    pkg_format = meta["format"]
    is_hmgapi_core = meta["id"] == "hmgapi"
    is_self_mod = (
        MOD_ID in safe_name
        or safe_name == "mod-update.zip"
        or meta["id"] in (MOD_ID, f"hmgapi.{MOD_ID}")
    )
    restart_tail = (
        f" && (H=/system/bin/hmgapid; [ -x \"$H\" ] || H=/data/hmgapi/bin/hmgapid; [ -x \"$H\" ] || H=hmgapid; "
        f"\"$H\" service-restart {MOD_ID} daemon 2>/dev/null || true)"
        " && (/system/bin/am startservice --user 0 -n dev.lemoyne.homeassistant/.HaService 2>/dev/null || true)"
        if is_self_mod
        else ""
    )

    shell_timeout = 180.0 if is_hmgapi_core else 90.0
    async with AsyncGen5wAdbClient(host, port, timeout=shell_timeout) as adb:
        await adb.push_bytes(remote_zip, zip_bytes, mode=0o644)
        if pkg_format == "nemesis":
            env_prefix = "HMGAPI_WITH_NEMESIS=1 " if is_hmgapi_core else ""
            inner = (
                "N=/system/xbin/nemesis; [ -x \"$N\" ] || N=nemesis; "
                f"OUT=$({env_prefix}\"$N\" install {remote_zip} 2>&1); rc=$?; "
                "case \"$OUT\" in "
                "*\"already installed\"*|*\"pass --update\"*) "
                "echo \"$OUT\"; "
                f"{env_prefix}\"$N\" install --update {remote_zip} 2>&1; rc=$? ;; "
                "*) echo \"$OUT\" ;; "
                "esac; "
                f"rm -f {remote_zip}; "
                f"[ $rc -eq 0 ]{restart_tail}; exit $rc"
            )
            inner_sq = inner.replace("'", "'\"'\"'")
            cmd = (
                "H=/system/bin/hmgapid; [ -x \"$H\" ] || H=/data/hmgapi/bin/hmgapid; "
                f"if [ -x \"$H\" ]; then \"$H\" sh '{inner_sq}'; else {inner}; fi"
            )
        else:
            cmd = (
                "H=/system/bin/hmgapid; [ -x \"$H\" ] || H=/data/hmgapi/bin/hmgapid; [ -x \"$H\" ] || H=hmgapid; "
                f"\"$H\" engine install {remote_zip}; rc=$?; rm -f {remote_zip}; "
                f"[ $rc -eq 0 ] && \"$H\" engine apply && \"$H\" engine apps{restart_tail}; exit $rc"
            )
        out = (await adb.shell(cmd, timeout=shell_timeout)).strip()
    return {
        "ok": True,
        "filename": safe_name,
        "package_format": pkg_format,
        "package_id": meta["id"],
        "package_name": meta["name"],
        "package_version": meta["version"],
        "reboot_recommended": is_hmgapi_core,
        "output": out,
    }


async def pull_car_report_over_adb(host: str, port: int) -> dict[str, Any]:
    """Generate and retrieve an HMG-API Car Report over Wireless ADB."""
    async with AsyncGen5wAdbClient(host, port, timeout=45.0) as adb:
        out = await adb.shell(
            "H=/data/hmgapi/bin/hmgapid; [ -x \"$H\" ] || H=hmgapid; "
            "\"$H\" engine report >/dev/null 2>&1 || true; "
            "ls -1t /data/hmgapi/public/reports/car-report-*.json 2>/dev/null | head -1",
            timeout=45.0,
        )
        latest = out.strip().splitlines()[-1].strip() if out.strip() else ""
        if not latest.startswith("/data/hmgapi/public/reports/"):
            raise Gen5wAdbError("No HMG-API car report generated on head unit")
        raw = await adb.pull_bytes(latest)
        return {
            "ok": True,
            "filename": latest.rsplit("/", 1)[-1],
            "report": json.loads(raw.decode("utf-8", errors="replace")),
        }


async def pull_live_logcat_over_adb(host: str, port: int, lines: int = 400) -> str:
    """Pull recent system logcat lines directly over Wireless ADB."""
    capped = max(50, min(3000, int(lines)))
    async with AsyncGen5wAdbClient(host, port, timeout=20.0) as adb:
        return await adb.shell(f"/system/bin/logcat -d -v time -t {capped}", timeout=20.0)


async def pull_diagnostic_logs_over_adb(
    host: str,
    port: int,
    *,
    max_file_bytes: int = 1_500_000,
) -> dict[str, bytes]:
    """Pull live HMG-API, mod, NEMESIS, and logcat diagnostic files sequentially over one ADB connection."""
    commands: list[tuple[str, str]] = [
        ("hmgapi_wifi.log", "nemesis root -c 'cat /data/hmgapi/logs/hmgapi/wifi.log 2>/dev/null'"),
        ("hmgapi_vehicle.log", "nemesis root -c 'cat /data/hmgapi/logs/hmgapi/vehicle.log 2>/dev/null'"),
        ("hmgapi_log.log", "nemesis root -c 'cat /data/hmgapi/logs/hmgapi/log.log 2>/dev/null'"),
        ("eq_engine_boot.log", "nemesis root -c 'cat /data/hmgapi/logs/eq-engine/boot.log 2>/dev/null'"),
        ("comfort_welcome.log", "nemesis root -c 'cat /data/hmgapi/logs/hmgapi-comfort/welcome.log 2>/dev/null'"),
        ("services.status", "nemesis root -c 'cat /data/hmgapi/state/services.status 2>/dev/null'"),
        ("keepawake.json", "nemesis root -c 'cat /data/hmgapi/public/keepawake.json 2>/dev/null'"),
        ("openlink-keepawake.json", "nemesis root -c 'cat /data/hmgapi/public/openlink-keepawake.json 2>/dev/null'"),
        (
            "live_events.ndjson",
            f"nemesis root -c 'cat /data/hmgapi/mods-data/{MOD_ID}/telemetry/telemetry-live/events.ndjson 2>/dev/null'",
        ),
        ("manager_update.log", "nemesis root -c 'cat /data/nemesis/logs/manager/update.log 2>/dev/null'"),
        ("manager_network.log", "nemesis root -c 'cat /data/nemesis/logs/manager/network.log 2>/dev/null'"),
        ("nemesis.log", "nemesis root -c 'cat /data/nemesis/nemesis.log 2>/dev/null'"),
        ("nemesis_info.txt", "nemesis version; nemesis pkg-list"),
        ("ps.txt", "ps"),
        ("logcat_main.txt", "/system/bin/logcat -d -v threadtime -t 3000"),
    ]
    out: dict[str, bytes] = {}
    async with AsyncGen5wAdbClient(host, port, timeout=20.0) as adb:
        for name, cmd in commands:
            try:
                text = await adb.shell(cmd, timeout=20.0)
                if not text or not text.strip():
                    continue
                raw = text.encode("utf-8", errors="replace")
                if len(raw) > max_file_bytes:
                    raw = b"... [truncated to tail] ...\n" + raw[-max_file_bytes:]
                out[name] = raw
            except Exception:
                continue
    return out


def fetch_latest_github_release_sync(repo: str = GITHUB_REPO) -> dict[str, Any] | None:
    """Fetch latest GitHub Release metadata & signed .hmgapi.zip asset URL (runs in executor)."""
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "gen5w-homeassistant/0.1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        tag = str(data.get("tag_name") or "").lstrip("v")
        asset_url = ""
        for asset in data.get("assets") or []:
            name = str(asset.get("name") or "")
            if name.endswith(".hmgapi.zip") or (
                name.startswith(f"{MOD_ID}-v")
                and name.endswith(".zip")
                and "usb" not in name
                and "nemesis" not in name
            ):
                asset_url = str(asset.get("browser_download_url") or "")
                break
        return {
            "version": tag,
            "html_url": str(data.get("html_url") or ""),
            "asset_url": asset_url,
            "body": str(data.get("body") or ""),
        }
    except Exception:
        return None


def download_url_bytes_sync(url: str) -> bytes:
    """Download a signed mod .zip asset in a background executor thread."""
    req = urllib.request.Request(url, headers={"User-Agent": "gen5w-homeassistant/0.1.0"})
    with urllib.request.urlopen(req, timeout=25) as resp:
        return resp.read()
