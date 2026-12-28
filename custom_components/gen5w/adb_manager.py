"""Pure-Python asyncio Wireless ADB (:5555) client & HMG-API mod OTA manager for Gen5W."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import json
import posixpath
import re
import secrets
import shlex
import socket
import struct
import time
import urllib.parse
import urllib.request
import zipfile
from typing import Any

from .const import (
    DEFAULT_ADB_PORT,
    GITHUB_REPO,
    LEGACY_OPENLINK_MOD_ID,
    MAX_MOD_UPLOAD_BYTES,
    MOD_ID,
    VERSION,
)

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

RC_SENTINEL = "__GEN5W_RC__="
USER_AGENT = f"gen5w-homeassistant/{VERSION}"

_HMGAPID_LOCATE = 'H=/system/bin/hmgapid; [ -x "$H" ] || H=/data/hmgapi/bin/hmgapid; [ -x "$H" ] || H=hmgapid'
_JOURNAL_PATH = "/data/hmgapi/state/journal.json"
_STATE_JSON_PATH = "/data/hmgapi/public/state.json"

_VALID_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_VALID_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_RC_LINE_RE = re.compile(r"__GEN5W_RC__=(-?\d+)\s*$")
_MD5_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_MOD_APP_WARN_RE = re.compile(r"^\s*apps:\s*WARNING:.*$", re.IGNORECASE)

# Stock HMG-API mknemesismod.sh preinstall.sh active lines (ignoring comments/whitespace).
_STOCK_PREINSTALL_LINES = (
    'if [ ! -x "${ROOT:-}/system/bin/hmgapid" ] || [ ! -f "${ROOT:-}/data/hmgapi/uninstall.sh" ]; then',
    'echo "HMG-API isn\'t installed on this unit: install HMG-API first, then this mod"',
    "exit 1",
    "fi",
    '[ -f mod/id ] && { [ -f mod/package.zip ] || [ -f registered ]; } || { echo "not a HMG-API mod package (no mod/package.zip)"; exit 1; }',
    "exit 0",
)

# Stock HMG-API mknemesismod.sh postinstall.sh active lines (SDK 1.x and 2.0 variants).
_STOCK_POSTINSTALL_HEAD = (
    "umask 077",
    "H=${ROOT:-}/system/bin/hmgapid",
    "ID=$(cat mod/id)",
    'if [ "$HMGAPI_NEMESIS_SYNC" = 1 ]; then echo "listed by HMG-API: nothing to install"; exit 0; fi',
    "if [ ! -f mod/package.zip ]; then",
    'if [ -d "${ROOT:-}/data/hmgapi/mods/$ID" ]; then echo "$ID is installed in HMG-API: listed"; exit 0; fi',
    'echo "this package only lists the HMG-API mod $ID, and it isn\'t installed: install the mod in HMG-API, or its own NEMESIS package"',
    "exit 1",
    "fi",
    'say() { echo "HMG-API mod $ID: $1"; }',
    "toast() {",
    '[ "$(getprop sys.boot_completed)" = 1 ] || return 0',
    'am broadcast -a com.hkmc.intent.action.TOAST -e com.hkmc.intent.extra.TOAST_MESSAGE "$1" --ez com.hkmc.intent.extra.TOAST_POPUPSHOWING true >/dev/null 2>&1',
    "}",
    '[ -x "$H" ] || { say "HMG-API isn\'t installed on this unit: install HMG-API first"; exit 1; }',
    '"$H" ping >/dev/null 2>&1 || "$H" daemon >/dev/null 2>&1',
    "any=",
    'for d in ${HMGAPI_USB_DIRS:-/storage/usb0 /storage/usb1 /storage/usb2}; do [ -f "$d/HMGAPI/ANY-CAR" ] && any=--any-car; done',
    "new=yes",
    '[ -d "${ROOT:-}/data/hmgapi/mods/$ID" ] && new=no',
    'if ! "$H" engine install "$PWD/mod/package.zip" $any --from-nemesis; then',
    'say "HMG-API didn\'t install it (see above): nothing changed. Uninstall this package in NEMESIS Manager."',
    'toast "HMG-API didn\'t install $ID: see NEMESIS\'s log"',
    "exit 1",
    "fi",
)
_STOCK_POSTINSTALL_TAIL = (
    "if [ $new = yes ]; then",
    '"$H" engine remove "$ID" --from-nemesis >/dev/null 2>&1',
    'say "HMG-API couldn\'t apply it (see above), so it\'s not installed: nothing changed. Uninstall this package in NEMESIS Manager."',
    "else",
    'say "the update is in HMG-API, but it couldn\'t apply it (see above): the HMG-API app shows the problem; Apply changes there once it\'s fixed."',
    "fi",
    'toast "HMG-API couldn\'t apply $ID: see the HMG-API app"',
    "exit 1",
    "fi",
    'echo "$r"',
    "case $r in",
    '*"restart the head unit"*) say "installed: restart the head unit to use it"; toast "$ID installed: restart the head unit" ;;',
    '*) say "installed"; toast "$ID installed" ;;',
    "esac",
    "exit 0",
)
_STOCK_POSTINSTALL_VARIANTS = frozenset(
    {
        _STOCK_POSTINSTALL_HEAD
        + (
            'if ! r=$("$H" engine apply 2>&1); then',
            'echo "$r"',
        )
        + _STOCK_POSTINSTALL_TAIL,
        _STOCK_POSTINSTALL_HEAD
        + (
            'if ! r=$("$H" engine apply --gear-unknown-ok 2>&1); then',
            'echo "$r"',
            'case $r in *"the car isn\'t in P"*) toast "HMG-API: shift to P, then install $ID again in NEMESIS Manager" ;; esac',
        )
        + _STOCK_POSTINSTALL_TAIL,
    }
)

_SUITE_CORE_STAMP_PATH = "/data/hmgapi/.suite-core-stamp"
_SUITE_LEGACY_UUID = "28ad71e0-07c0-8e61-8bf3-380cc71f9280"
_SUITE_V2_UUID = "5aa22839-7070-8177-9660-14941b7463c5"
_SUITE_VER_RE = re.compile(r'^\s*SUITE_VER="([^"]+)"', re.MULTILINE)

# Services that should trigger a reboot instead of a live restart (e.g. mediaserver bind mount).
_REBOOT_ONLY_SERVICES = {("eq-engine", "boot")}

# Allowlisted screenshot directories searched & served over Wireless ADB.
_SCREENSHOT_USB_BASES = (
    "/storage/usb0",
    "/storage/usb1",
    "/storage/usb2",
    "/mnt/media_rw/usb0",
    "/mnt/media_rw/usb1",
    "/mnt/usb0",
    "/mnt/usb1",
    "/storage/ext_sd",
)
SCREENSHOT_ROOTS: tuple[str, ...] = (
    "/dev/synesthesia-screenshots",
    *(f"{base}/SynesthesiaScreenshots" for base in _SCREENSHOT_USB_BASES),
    *(f"{base}/DashcamFootage" for base in _SCREENSHOT_USB_BASES),
)

ALLOWED_ENGINE_ACTIONS: dict[str, list[str]] = {
    "status": ["engine", "status"],
    "apply": ["engine", "apply", "--gear-unknown-ok"],
    "plan": ["engine", "plan"],
    "keep": ["engine", "keep"],
    "recover": ["engine", "recover"],
    "safe_status": ["engine", "safe"],
    "safe_on": ["engine", "safe", "on"],
    "safe_off": ["engine", "safe", "off"],
}


class Gen5wAdbError(RuntimeError):
    """Raised when a Wireless ADB connection or command fails."""


def _validate_id(value: str, label: str = "identifier") -> str:
    cleaned = str(value or "").strip()
    if not _VALID_ID_RE.match(cleaned) or cleaned in (".", ".."):
        raise Gen5wAdbError(f"Invalid {label}: {value!r}")
    return cleaned


def _wrap_root_sh(inner: str) -> str:
    """Wrap a POSIX shell snippet to run as full root via hmgapid (preferred) or non-SUID NEMESIS copy.

    Stores the payload once in a shell variable so long commands stay well under
    Android 4.4.2 KitKat adbd's 4096-byte CMD_OPEN MAX_PAYLOAD limit.
    """
    quoted = shlex.quote(inner)
    return (
        f"{_HMGAPID_LOCATE}; __c={quoted}; "
        'if [ -x "$H" ]; then "$H" sh "$__c"; '
        'elif [ -x /system/xbin/nemesis ]; then '
        'cp /system/xbin/nemesis /data/local/tmp/nemesis-d 2>/dev/null && '
        'chmod 755 /data/local/tmp/nemesis-d 2>/dev/null && '
        '/data/local/tmp/nemesis-d root -c "$__c"; '
        'else sh -c "$__c"; fi'
    )


def parse_shell_rc(raw: str) -> tuple[int | None, str]:
    """Strip the trailing __GEN5W_RC__=<n> sentinel from ADB shell output and return (rc, cleaned_text)."""
    normalized = (raw or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    # Walk past trailing blank lines to find the sentinel.
    idx = len(lines) - 1
    while idx >= 0 and not lines[idx].strip():
        idx -= 1
    if idx >= 0:
        m = _RC_LINE_RE.search(lines[idx])
        if m:
            rc = int(m.group(1))
            prefix = lines[idx][: m.start()]
            kept = lines[:idx]
            if prefix:
                kept.append(prefix)
            return rc, "\n".join(kept).strip()
    return None, normalized.strip()


def extract_mod_app_warnings(output: str) -> list[str]:
    """Return any ModApps WARNING lines (which HMG-API prints while still exiting 0)."""
    warnings: list[str] = []
    for line in (output or "").splitlines():
        if _MOD_APP_WARN_RE.match(line):
            warnings.append(line.strip())
    return warnings


def parse_version_tuple(version: str) -> tuple[tuple[int, ...], int, tuple[tuple[int, Any], ...]]:
    """Parse a semver-like version string into a comparable tuple (pre-releases sort below finals)."""
    raw = str(version or "").strip()
    if raw.startswith(("v", "V")):
        raw = raw[1:]
    # Strip trailing parenthetical build label (e.g. "2.0.0-alpha.8 (abc1234)") and +build metadata.
    raw = raw.split(" ", 1)[0].split("+", 1)[0]
    if not raw:
        return ((0,), 0, ())
    if "-" in raw:
        core_str, pre_str = raw.split("-", 1)
        is_release = 0
    else:
        core_str, pre_str = raw, ""
        is_release = 1

    core_parts: list[int] = []
    for part in core_str.split("."):
        m = re.match(r"^(\d+)", part)
        if m:
            core_parts.append(int(m.group(1)))
    if not core_parts:
        core_parts = [0]

    pre_parts: list[tuple[int, Any]] = []
    if pre_str:
        for tok in re.split(r"[.-]", pre_str):
            if not tok:
                continue
            if tok.isdigit():
                pre_parts.append((0, int(tok)))
            else:
                pre_parts.append((1, tok.lower()))
    return (tuple(core_parts), is_release, tuple(pre_parts))


def compare_versions(a: str, b: str) -> int:
    """Compare version strings a and b, returning -1 (a < b), 0 (a == b), or 1 (a > b)."""
    ac, ar, ap = parse_version_tuple(a)
    bc, br, bp = parse_version_tuple(b)
    max_len = max(len(ac), len(bc))
    ac_pad = ac + (0,) * (max_len - len(ac))
    bc_pad = bc + (0,) * (max_len - len(bc))
    ta = (ac_pad, ar, ap)
    tb = (bc_pad, br, bp)
    if ta < tb:
        return -1
    if ta > tb:
        return 1
    return 0


def version_is_newer(latest: str, installed: str) -> bool:
    """Return True strictly when latest is a newer semantic version than installed."""
    if not str(latest or "").strip() or not str(installed or "").strip():
        return False
    return compare_versions(latest, installed) > 0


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

        get_extra_info = getattr(self._writer, "get_extra_info", None)
        sock = get_extra_info("socket") if callable(get_extra_info) else None
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass

        try:
            await self._send(CMD_CNXN, ADB_VERSION, KITKAT_SAFE_MAXDATA, b"host::gen5w-ha\x00")
            cmd, _arg0, maxdata, data = await asyncio.wait_for(self._recv_packet(), timeout=connect_timeout)
        except (asyncio.TimeoutError, TimeoutError) as err:
            await self.close()
            raise Gen5wAdbError(
                f"ADB handshake timed out for {self.host}:{self.port} after {connect_timeout:.0f}s"
            ) from err
        except Exception as err:
            await self.close()
            detail = str(err) or type(err).__name__
            raise Gen5wAdbError(f"ADB handshake failed for {self.host}:{self.port}: {detail}") from err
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

    async def shell_checked(self, command: str, timeout: float | None = None) -> tuple[int, str]:
        """Run a shell command in a subshell and recover its exit code via sentinel (classic ADB v1 drops it).

        Uses shell-builtin echo instead of printf because Android 4.4.2 KitKat mksh/toolbox has no printf.
        """
        wrapped = f"({command}\n); __r=$?; echo; echo {RC_SENTINEL}$__r"
        raw = await self.shell(wrapped, timeout=timeout)
        rc, cleaned = parse_shell_rc(raw)
        if rc is None:
            return -1, cleaned
        return rc, cleaned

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

            # Keep ADB transport packets strictly <= KITKAT_SAFE_MAXDATA (4096) while minimizing DATA headers.
            chunk_limit = max(256, self._maxdata - 8)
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

    async def push_and_verify(
        self,
        remote_path: str,
        content: bytes,
        mode: int = 0o644,
    ) -> None:
        """Push bytes and verify size + MD5 digest on the head unit (compatible with KitKat toolbox md5)."""
        await self.push_bytes(remote_path, content, mode=mode)
        expected_size = len(content)
        expected_md5 = hashlib.md5(content).hexdigest()
        qp = shlex.quote(remote_path)
        check_cmd = (
            f"P={qp}; "
            'if [ ! -f "$P" ]; then echo "MISSING"; else '
            'set -- $(ls -l "$P" 2>/dev/null); SZ=""; '
            'case "$5" in *-*) case "$4" in \'\'|*[!0-9]*) ;; *) SZ=$4 ;; esac ;; '
            '*) case "$5" in \'\'|*[!0-9]*) ;; *) SZ=$5 ;; esac ;; esac; '
            'MD=$(set -- $(md5 "$P" 2>/dev/null); echo "$1"); '
            '[ -n "$MD" ] || MD=$(set -- $(md5sum "$P" 2>/dev/null); echo "$1"); '
            'echo "SIZE=$SZ MD5=$MD"; fi'
        )
        raw = (await self.shell(check_cmd, timeout=30.0)).replace("\r", "").strip()
        if "MISSING" in raw:
            raise Gen5wAdbError(f"ADB transfer verification failed: {remote_path} missing after push")
        m_sz = re.search(r"SIZE=(\d+)", raw)
        m_md = re.search(r"MD5=([0-9a-fA-F]{32})", raw)
        if m_sz and int(m_sz.group(1)) != expected_size:
            await self.shell(f"rm -f {qp}", timeout=10.0)
            raise Gen5wAdbError(
                f"ADB transfer size mismatch for {remote_path}: got {m_sz.group(1)}, expected {expected_size}"
            )
        if m_md and m_md.group(1).lower() != expected_md5.lower():
            await self.shell(f"rm -f {qp}", timeout=10.0)
            raise Gen5wAdbError(
                f"ADB transfer MD5 mismatch for {remote_path}: got {m_md.group(1).lower()}, expected {expected_md5}"
            )
        if not m_sz and not m_md:
            await self.shell(f"rm -f {qp}", timeout=10.0)
            raise Gen5wAdbError(f"ADB transfer verification returned unreadable output: {raw[:120]}")

    async def pull_bytes(
        self,
        remote_path: str,
        timeout: float | None = None,
        *,
        idle_timeout: float | None = None,
    ) -> bytes:
        """Pull a file from the head unit via the ADB SYNC RECV subprotocol."""
        eff_timeout = float(timeout or self.timeout)
        idle_cap = min(eff_timeout, float(idle_timeout) if idle_timeout is not None else 20.0)
        deadline = time.monotonic() + eff_timeout

        def _next_wait() -> float:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise asyncio.TimeoutError()
            return min(idle_cap, rem)

        local_id: int | None = None
        remote_id: int | None = None
        saved_timeout = self.timeout
        try:
            self.timeout = max(saved_timeout, idle_cap)
            local_id, remote_id = await asyncio.wait_for(self._open_stream(b"sync:\x00"), timeout=_next_wait())
            path_bytes = remote_path.encode("utf-8")
            req = struct.pack("<4sI", SYNC_RECV, len(path_bytes)) + path_bytes
            await asyncio.wait_for(self._write_stream_chunk(local_id, remote_id, req), timeout=_next_wait())

            buf = bytearray()
            out = bytearray()
            while True:
                while len(buf) < 8:
                    chunk = await asyncio.wait_for(self._read_stream_chunk(local_id, remote_id), timeout=_next_wait())
                    if chunk is None:
                        raise Gen5wAdbError(f"EOF while pulling {remote_path}")
                    buf.extend(chunk)
                tag = bytes(buf[:4])
                length = struct.unpack("<I", buf[4:8])[0]
                if tag == SYNC_DONE:
                    break
                while len(buf) < 8 + length:
                    chunk = await asyncio.wait_for(self._read_stream_chunk(local_id, remote_id), timeout=_next_wait())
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

            await asyncio.wait_for(
                self._write_stream_chunk(local_id, remote_id, struct.pack("<4sI", SYNC_QUIT, 0)),
                timeout=min(5.0, max(0.5, deadline - time.monotonic())),
            )
            return bytes(out)
        except Exception:
            await self.close()
            raise
        finally:
            self.timeout = saved_timeout
            if local_id is not None and remote_id is not None and self._writer is not None:
                try:
                    await self._send(CMD_CLSE, local_id, remote_id)
                except Exception:
                    pass

    async def _run_stream(self, destination: bytes, timeout: float | None = None) -> bytes:
        eff_timeout = float(timeout or self.timeout)
        deadline = time.monotonic() + eff_timeout
        saved_timeout = self.timeout
        try:
            self.timeout = max(saved_timeout, eff_timeout)
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise asyncio.TimeoutError()
            local_id, remote_id = await asyncio.wait_for(self._open_stream(destination), timeout=rem)
            collected = bytearray()
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise asyncio.TimeoutError()
                cmd, arg0, arg1, data = await asyncio.wait_for(self._recv_packet(), timeout=rem)
                if cmd == CMD_WRTE and arg1 == local_id:
                    collected.extend(data)
                    await self._send(CMD_OKAY, local_id, remote_id)
                elif cmd == CMD_CLSE and (arg1 == local_id or arg1 == 0):
                    await self._send(CMD_CLSE, local_id, remote_id)
                    break
            return bytes(collected)
        except Exception:
            await self.close()
            raise
        finally:
            self.timeout = saved_timeout

    async def _open_stream(self, destination: bytes) -> tuple[int, int]:
        if len(destination) > self._maxdata:
            raise Gen5wAdbError(
                f"ADB command payload ({len(destination)} bytes) exceeds max packet size ({self._maxdata} bytes)"
            )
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


async def _run_checked(adb: Any, command: str, timeout: float = 90.0) -> tuple[int, str]:
    """Invoke adb.shell_checked when available, or fall back to sentinel-wrapped adb.shell."""
    if hasattr(adb, "shell_checked"):
        return await adb.shell_checked(command, timeout=timeout)
    wrapped = f"({command}\n); __r=$?; echo; echo {RC_SENTINEL}$__r"
    raw = await adb.shell(wrapped, timeout=timeout)
    rc, cleaned = parse_shell_rc(raw)
    return (-1 if rc is None else rc), cleaned


async def _push_verified(adb: Any, remote_path: str, content: bytes, mode: int = 0o644) -> None:
    if hasattr(adb, "push_and_verify"):
        await adb.push_and_verify(remote_path, content, mode=mode)
    else:
        await adb.push_bytes(remote_path, content, mode=mode)


def _safe_filename(filename: str, fallback: str = "mod-update.zip") -> str:
    base = posixpath.basename(str(filename or "").replace("\\", "/"))
    safe = "".join(c for c in base if c.isalnum() or c in "._-").lstrip(".")
    return safe or fallback


def _parse_nemesis_data(raw: str) -> dict[str, dict[str, str]]:
    """Parse section-scoped key=value pairs from NEMESIS.data without letting [app.0]/[service.0] clobber [nemesis]."""
    sections: dict[str, dict[str, str]] = {"": {}}
    cur = ""
    for line in (raw or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith(";"):
            continue
        if s.startswith("[") and s.endswith("]"):
            cur = s[1:-1].strip().lower()
            sections.setdefault(cur, {})
            continue
        if "=" not in s:
            continue
        k, v = s.split("=", 1)
        k = k.strip().lower()
        v = v.strip().strip('"').strip("'")
        if k and k not in sections[cur]:
            sections[cur][k] = v
    return sections


def _is_stock_nemesis_mod_preinstall(text: str | None) -> bool:
    """Return True if a NEMESIS mod wrapper's preinstall.sh is absent or identical to stock mknemesismod.sh."""
    if not text:
        return True
    active = []
    for line in text.replace("\r", "").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        active.append(s)
    return tuple(active) == _STOCK_PREINSTALL_LINES


def _is_stock_nemesis_mod_postinstall(text: str | None) -> bool:
    """Return True if a NEMESIS mod wrapper's postinstall.sh is absent or matches stock mknemesismod.sh (SDK 1.x/2.0)."""
    if not text:
        return True
    active = []
    for line in text.replace("\r", "").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.endswith("# the engine runs through it"):
            s = s[: -len("# the engine runs through it")].rstrip()
        active.append(s)
    return tuple(active) in _STOCK_POSTINSTALL_VARIANTS


def _parse_stamp_map(raw: str) -> dict[str, str]:
    """Parse whitespace-delimited '<key> <value>' lines from CORE_STAMP or MOD_STAMPS."""
    out: dict[str, str] = {}
    for line in (raw or "").replace("\r", "").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = s.split(None, 1)
        if len(parts) == 2 and parts[0] and parts[1].strip():
            out[parts[0]] = parts[1].strip()
    return out


def _inspect_hmgapi_mod_zip(zf: zipfile.ZipFile, lower_map: dict[str, str]) -> dict[str, Any]:
    """Extract mod.json, META-HMGAPI signing metadata, services, and reboot indicators from an HMG-API mod zip."""
    meta: dict[str, Any] = {}
    if "mod.json" in lower_map:
        try:
            parsed = json.loads(zf.read(lower_map["mod.json"]).decode("utf-8", errors="replace"))
            if isinstance(parsed, dict):
                meta = parsed
        except ValueError:
            meta = {}

    mod_id = str(meta.get("id") or "").strip()
    mod_name = str(meta.get("name") or "").strip()
    mod_version = str(meta.get("version") or "").strip()

    author_uuid = ""
    if "meta-hmgapi/manifest.json" in lower_map:
        try:
            sig_manifest = json.loads(zf.read(lower_map["meta-hmgapi/manifest.json"]).decode("utf-8", errors="replace"))
            if isinstance(sig_manifest, dict):
                author_uuid = str(sig_manifest.get("uuid") or "").strip()
        except ValueError:
            pass
    signed = "meta-hmgapi/signature" in lower_map and bool(author_uuid)

    restart_services: list[str] = []
    reboot_reasons: list[str] = []

    raw_services = meta.get("services") if isinstance(meta.get("services"), list) else []
    for svc in raw_services:
        if not isinstance(svc, dict):
            continue
        sname = str(svc.get("name") or "").strip()
        if not sname or not _VALID_ID_RE.match(sname):
            continue
        start_mode = str(svc.get("start") or "").strip().lower()
        if start_mode == "manual":
            continue
        if (mod_id, sname) in _REBOOT_ONLY_SERVICES:
            reboot_reasons.append(f"{mod_id}/{sname} service binds at boot")
            continue
        if svc.get("restart", True) is not False:
            if sname not in restart_services:
                restart_services.append(sname)

    hooks = meta.get("hooks")
    has_hooks = bool(hooks) and (not isinstance(hooks, (list, dict)) or len(hooks) > 0)
    if has_hooks or any(n.startswith("hooks/") for n in lower_map):
        reboot_reasons.append("contains runtime hooks")
    if "patches.json" in lower_map or any(n.startswith("patches/") for n in lower_map):
        reboot_reasons.append("contains /system patches")
    if meta.get("live") is False and not reboot_reasons:
        reboot_reasons.append("mod declares live=false")

    apps: list[str] = []
    for app in (meta.get("apps") if isinstance(meta.get("apps"), list) else []):
        if isinstance(app, dict) and app.get("package"):
            apps.append(str(app["package"]))

    return {
        "id": mod_id,
        "name": mod_name,
        "version": mod_version,
        "author_uuid": author_uuid,
        "signed": signed,
        "has_hooks": has_hooks,
        "apps": apps,
        "restart_services": restart_services,
        "reboot_reasons": reboot_reasons,
        "reboot_recommended": bool(reboot_reasons),
    }


def _invalid_package(filename: str, size_bytes: int, error: str, *, fmt: str = "invalid") -> dict[str, Any]:
    return {
        "valid": False,
        "error": error,
        "format": fmt,
        "filename": filename,
        "payload_filename": _safe_filename(filename),
        "id": "",
        "name": "",
        "version": "",
        "nemesis_version": "",
        "author_uuid": "",
        "signed": False,
        "is_hmgapi_core": False,
        "has_custom_preinstall": False,
        "has_custom_postinstall": False,
        "unwrapped_from": [],
        "restart_services": [],
        "reboot_recommended": False,
        "reboot_reasons": [],
        "apps": [],
        "warnings": [],
        "size_bytes": size_bytes,
        "sha256": "",
        "payload_bytes": b"",
    }


def inspect_mod_package(
    filename: str,
    zip_bytes: bytes,
    *,
    _depth: int = 0,
    _unwrapped_from: list[str] | None = None,
) -> dict[str, Any]:
    """Validate, inspect, and auto-unwrap an HMG-API mod zip, NEMESIS package, or single-package USB wrapper.

    Rejects corrupt zips, multi-package bundles, SDK zips, and unknown archives before touching ADB.
    Always preserves the outer uploaded filename in 'filename' while placing the unwrapped name in 'payload_filename'.
    """
    res = _inspect_mod_package_impl(filename, zip_bytes, _depth=_depth, _unwrapped_from=_unwrapped_from)
    if _depth == 0:
        res["filename"] = filename
    return res


def _inspect_mod_package_impl(
    filename: str,
    zip_bytes: bytes,
    *,
    _depth: int = 0,
    _unwrapped_from: list[str] | None = None,
) -> dict[str, Any]:
    chain = list(_unwrapped_from or [])
    if not zip_bytes:
        return _invalid_package(filename, 0, "Uploaded file is empty")
    if _depth > 3:
        return _invalid_package(filename, len(zip_bytes), "Archive is nested too deeply to unwrap safely")

    try:
        zf_ctx = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except (zipfile.BadZipFile, OSError, ValueError):
        return _invalid_package(filename, len(zip_bytes), "Not a valid .zip archive (corrupt or incomplete)")

    with zf_ctx as zf:
        names = [n for n in zf.namelist() if n and not n.endswith("/")]
        lower_map = {n.lower(): n for n in names}

        # 1. Direct HMG-API mod archive (root mod.json).
        if "mod.json" in lower_map:
            info = _inspect_hmgapi_mod_zip(zf, lower_map)
            if not info["id"]:
                return _invalid_package(filename, len(zip_bytes), "mod.json is missing required 'id' field")
            warnings: list[str] = []
            if not info["signed"]:
                warnings.append("Package is missing META-HMGAPI signature or author UUID")
            sha = hashlib.sha256(zip_bytes).hexdigest()
            return {
                "valid": True,
                "error": "",
                "format": "hmgapi",
                "filename": filename,
                "payload_filename": _safe_filename(filename if filename.lower().endswith(".zip") else f"{info['id']}.hmgapi.zip"),
                "id": info["id"],
                "name": info["name"],
                "version": info["version"],
                "nemesis_version": "",
                "author_uuid": info["author_uuid"],
                "signed": info["signed"],
                "is_hmgapi_core": False,
                "has_custom_preinstall": False,
                "has_custom_postinstall": False,
                "unwrapped_from": chain,
                "restart_services": info["restart_services"],
                "reboot_recommended": info["reboot_recommended"],
                "reboot_reasons": info["reboot_reasons"],
                "apps": info["apps"],
                "warnings": warnings,
                "size_bytes": len(zip_bytes),
                "sha256": sha,
                "payload_bytes": zip_bytes,
            }

        # 2. NEMESIS descriptor at root (NEMESIS.data).
        if "nemesis.data" in lower_map:
            raw_nd = zf.read(lower_map["nemesis.data"]).decode("utf-8", errors="replace")
            sections = _parse_nemesis_data(raw_nd)
            nem = sections.get("nemesis") or sections.get("") or {}
            nem_type = nem.get("type", "").lower()
            nem_path = nem.get("path", "").lstrip("/")

            # 2a. Single-package NEMESIS USB wrapper (type=install, path=packages/<pkg>.zip).
            # For universal dual-mode USB zips (e.g. fitcamx, comfort) that also carry a single
            # HMGAPI/updates/*.zip, prefer the direct HMG-API mod archive over Wireless ADB.
            if nem_type == "install" and nem_path:
                update_zips = [
                    n for n in names if n.lower().startswith("hmgapi/updates/") and n.lower().endswith(".zip")
                ]
                if len(update_zips) == 1:
                    inner_bytes = zf.read(update_zips[0])
                    inner_name = posixpath.basename(update_zips[0])
                    preferred = inspect_mod_package(
                        inner_name,
                        inner_bytes,
                        _depth=_depth + 1,
                        _unwrapped_from=chain + ["universal-usb"],
                    )
                    if preferred.get("valid"):
                        return preferred
                target = lower_map.get(nem_path.lower())
                if not target:
                    return _invalid_package(
                        filename,
                        len(zip_bytes),
                        f"NEMESIS USB wrapper references missing package '{nem_path}'",
                    )
                inner_bytes = zf.read(target)
                inner_name = posixpath.basename(target)
                return inspect_mod_package(
                    inner_name,
                    inner_bytes,
                    _depth=_depth + 1,
                    _unwrapped_from=chain + ["nemesis-usb"],
                )

            # 2b. Multi-package NEMESIS list (e.g. hmgapi-*-nemesis.zip or suite store) -> reject cleanly.
            if nem_type == "list":
                listed = [
                    posixpath.basename(sec.get("path") or sec.get("name") or k)
                    for k, sec in sections.items()
                    if k.startswith("package.")
                ]
                preview = ", ".join(listed[:5]) + ("..." if len(listed) > 5 else "")
                return _invalid_package(
                    filename,
                    len(zip_bytes),
                    f"Multi-package NEMESIS list archive ({preview or 'multiple packages'}). "
                    "Upload an individual .hmgapi.zip or *-nemesis-package.zip instead.",
                    fmt="nemesis-list",
                )

            # 2c. USB execute script bundle: accept stamped gen5w-suite zips for incremental ADB deploy;
            # reject generic/unstamped execute bundles cleanly.
            if nem_type == "execute":
                update_zips = sorted(
                    (n for n in names if n.lower().startswith("hmgapi/updates/") and n.lower().endswith(".zip")),
                    key=lambda p: posixpath.basename(p).lower(),
                )
                is_stamped_suite = (
                    "nemesis.sh" in lower_map
                    and "hmgapi/core_stamp" in lower_map
                    and "hmgapi/mod_stamps" in lower_map
                    and "packages/hmgapi.zip" in lower_map
                    and bool(update_zips)
                )
                if is_stamped_suite:
                    nem_sh = zf.read(lower_map["nemesis.sh"]).decode("utf-8", errors="replace")
                    m_sv = _SUITE_VER_RE.search(nem_sh)
                    suite_ver = m_sv.group(1).strip() if m_sv else ""
                    core_stamp_raw = zf.read(lower_map["hmgapi/core_stamp"]).decode("utf-8", errors="replace")
                    mod_stamp_raw = zf.read(lower_map["hmgapi/mod_stamps"]).decode("utf-8", errors="replace")
                    core_stamp = _parse_stamp_map(core_stamp_raw)
                    mod_stamps = _parse_stamp_map(mod_stamp_raw)

                    core_info = inspect_mod_package(
                        "hmgapi.zip", zf.read(lower_map["packages/hmgapi.zip"]), _depth=_depth + 1
                    )
                    core_ver = str(core_info.get("version") or core_stamp.get("version") or "").strip()

                    suite_mods: list[dict[str, Any]] = []
                    suite_warnings: list[str] = []
                    for entry_name in update_zips:
                        m_bytes = zf.read(entry_name)
                        m_info = inspect_mod_package(posixpath.basename(entry_name), m_bytes, _depth=_depth + 1)
                        if not m_info.get("valid") or m_info.get("format") != "hmgapi":
                            suite_warnings.append(
                                f"Skipped non-mod entry {posixpath.basename(entry_name)}: {m_info.get('error') or 'invalid'}"
                            )
                            continue
                        manifest_md5 = ""
                        try:
                            with zipfile.ZipFile(io.BytesIO(m_bytes)) as mzf:
                                for mn in mzf.namelist():
                                    if mn.lower() == "meta-hmgapi/manifest.json":
                                        manifest_md5 = hashlib.md5(mzf.read(mn)).hexdigest()
                                        break
                        except (zipfile.BadZipFile, OSError):
                            pass
                        mid = m_info["id"]
                        suite_mods.append(
                            {
                                "entry": entry_name,
                                "id": mid,
                                "name": m_info["name"] or mid,
                                "version": m_info["version"],
                                "author_uuid": m_info["author_uuid"],
                                "signed": bool(m_info["signed"]),
                                "stamp_md5": mod_stamps.get(mid, "") or manifest_md5,
                                "reboot_recommended": bool(m_info["reboot_recommended"]),
                                "restart_services": list(m_info["restart_services"]),
                            }
                        )
                    if suite_mods:
                        return {
                            "valid": True,
                            "error": "",
                            "format": "gen5w-suite",
                            "filename": filename,
                            "payload_filename": _safe_filename(filename),
                            "id": "gen5w-suite",
                            "name": "Gen5W Suite",
                            "version": suite_ver or core_ver,
                            "suite_version": suite_ver,
                            "core_version": core_ver,
                            "suite_mods": suite_mods,
                            "nemesis_version": "",
                            "author_uuid": "",
                            "signed": all(m["signed"] for m in suite_mods),
                            "is_hmgapi_core": False,
                            "has_custom_preinstall": False,
                            "has_custom_postinstall": False,
                            "unwrapped_from": chain,
                            "restart_services": [],
                            "reboot_recommended": False,
                            "reboot_reasons": [],
                            "apps": [],
                            "warnings": suite_warnings,
                            "size_bytes": len(zip_bytes),
                            "sha256": hashlib.sha256(zip_bytes).hexdigest(),
                            "payload_bytes": zip_bytes,
                        }
                return _invalid_package(
                    filename,
                    len(zip_bytes),
                    "USB installer script bundle (type=execute) without Gen5W Suite stamp files. "
                    "Upload individual .hmgapi.zip, *-nemesis-package.zip, or a stamped gen5w-suite-*-usb.zip instead.",
                    fmt="nemesis-execute",
                )

            pkg_id = nem.get("id", "").strip()
            pkg_name = nem.get("name", "").strip()
            pkg_ver = nem.get("package-version", "").strip()
            if not pkg_id:
                return _invalid_package(filename, len(zip_bytes), "NEMESIS.data is missing 'id' field")

            # 2d. HMG-API core NEMESIS package (id=hmgapi).
            if pkg_id == "hmgapi":
                core_ver = pkg_ver
                if "payload/version" in lower_map:
                    v_txt = zf.read(lower_map["payload/version"]).decode("utf-8", errors="replace").strip()
                    if v_txt:
                        b_txt = ""
                        if "payload/build" in lower_map:
                            b_raw = zf.read(lower_map["payload/build"]).decode("utf-8", errors="replace").strip()
                            b_txt = b_raw.split()[0][:10] if b_raw else ""
                        core_ver = f"{v_txt} ({b_txt})" if b_txt else v_txt
                sha = hashlib.sha256(zip_bytes).hexdigest()
                return {
                    "valid": True,
                    "error": "",
                    "format": "nemesis",
                    "filename": filename,
                    "payload_filename": _safe_filename(filename),
                    "id": "hmgapi",
                    "name": pkg_name or "HMG-API",
                    "version": core_ver,
                    "nemesis_version": pkg_ver,
                    "author_uuid": "",
                    "signed": False,
                    "is_hmgapi_core": True,
                    "has_custom_preinstall": False,
                    "has_custom_postinstall": False,
                    "unwrapped_from": chain,
                    "restart_services": [],
                    "reboot_recommended": True,
                    "reboot_reasons": ["HMG-API core runtime update"],
                    "apps": [],
                    "warnings": [],
                    "size_bytes": len(zip_bytes),
                    "sha256": sha,
                    "payload_bytes": zip_bytes,
                }

            # 2e. Standard HMG-API mod wrapped in NEMESIS (hmgapi.<id> + mod/package.zip).
            has_inner_mod = "mod/package.zip" in lower_map
            preinst_text = None
            if "scripts/preinstall.sh" in lower_map:
                preinst_text = zf.read(lower_map["scripts/preinstall.sh"]).decode("utf-8", errors="replace")
            postinst_text = None
            if "scripts/postinstall.sh" in lower_map:
                postinst_text = zf.read(lower_map["scripts/postinstall.sh"]).decode("utf-8", errors="replace")
            custom_preinst = has_inner_mod and not _is_stock_nemesis_mod_preinstall(preinst_text)
            custom_postinst = has_inner_mod and not _is_stock_nemesis_mod_postinstall(postinst_text)

            if has_inner_mod and pkg_id.startswith("hmgapi.") and not custom_preinst and not custom_postinst:
                inner_bytes = zf.read(lower_map["mod/package.zip"])
                mod_slug = pkg_id[len("hmgapi.") :] or "mod"
                return inspect_mod_package(
                    f"{mod_slug}-v{pkg_ver}.hmgapi.zip" if pkg_ver else f"{mod_slug}.hmgapi.zip",
                    inner_bytes,
                    _depth=_depth + 1,
                    _unwrapped_from=chain + ["nemesis-wrapper"],
                )

            # 2f. Standalone NEMESIS package OR HMG-API wrapper with custom preinstall/postinstall script.
            author_uuid = ""
            signed = False
            restart_services: list[str] = []
            reboot_reasons: list[str] = []
            apps: list[str] = []
            warnings = []
            if has_inner_mod:
                inner_info = inspect_mod_package("package.zip", zf.read(lower_map["mod/package.zip"]), _depth=_depth + 1)
                if inner_info.get("valid"):
                    author_uuid = inner_info["author_uuid"]
                    signed = inner_info["signed"]
                    restart_services = inner_info["restart_services"]
                    reboot_reasons = inner_info["reboot_reasons"]
                    apps = inner_info["apps"]
                    custom_scripts = []
                    if custom_preinst:
                        custom_scripts.append("preinstall.sh")
                    if custom_postinst:
                        custom_scripts.append("postinstall.sh")
                    if custom_scripts:
                        warnings.append(
                            f"Includes custom {' and '.join(custom_scripts)} migration script; installing via NEMESIS to preserve it"
                        )

            sha = hashlib.sha256(zip_bytes).hexdigest()
            return {
                "valid": True,
                "error": "",
                "format": "nemesis",
                "filename": filename,
                "payload_filename": _safe_filename(filename),
                "id": pkg_id,
                "name": pkg_name or pkg_id,
                "version": pkg_ver,
                "nemesis_version": pkg_ver,
                "author_uuid": author_uuid,
                "signed": signed,
                "is_hmgapi_core": False,
                "has_custom_preinstall": custom_preinst,
                "has_custom_postinstall": custom_postinst,
                "unwrapped_from": chain,
                "restart_services": restart_services,
                "reboot_recommended": bool(reboot_reasons),
                "reboot_reasons": reboot_reasons,
                "apps": apps,
                "warnings": warnings,
                "size_bytes": len(zip_bytes),
                "sha256": sha,
                "payload_bytes": zip_bytes,
            }

        # 3. HMG-API core ADB/USB folder archive (contains payload/install.sh + payload/VERSION).
        # Checked before HMGAPI/updates/*.zip because hmgapi-*-usb.zip also bundles example mods (e.g. aa-dpi).
        payload_versions = [n for n in names if n.lower().endswith("/payload/version") or n.lower() == "payload/version"]
        if payload_versions:
            prefix = payload_versions[0][: -len("VERSION")]
            if f"{prefix.lower()}install.sh" in lower_map:
                v_txt = zf.read(payload_versions[0]).decode("utf-8", errors="replace").strip() or "<ver>"
                return _invalid_package(
                    filename,
                    len(zip_bytes),
                    f"HMG-API core folder archive ({v_txt}, {len(names)} files). "
                    f"Upload hmgapi-{v_txt}-nemesis-package.zip instead, or run hmgapi-adb.sh from a computer.",
                    fmt="hmgapi-core-folder",
                )

        # 4. HMG-API USB update wrapper (HMGAPI/updates/*.zip).
        update_zips = [n for n in names if n.lower().startswith("hmgapi/updates/") and n.lower().endswith(".zip")]
        if len(update_zips) == 1:
            inner_bytes = zf.read(update_zips[0])
            inner_name = posixpath.basename(update_zips[0])
            return inspect_mod_package(
                inner_name,
                inner_bytes,
                _depth=_depth + 1,
                _unwrapped_from=chain + ["hmgapi-usb"],
            )
        if len(update_zips) > 1:
            listed = ", ".join(posixpath.basename(u) for u in sorted(update_zips)[:6])
            suffix = "..." if len(update_zips) > 6 else ""
            return _invalid_package(
                filename,
                len(zip_bytes),
                f"Multi-mod HMGAPI/updates archive ({listed}{suffix}). "
                "Select the individual .hmgapi.zip files directly (multi-select is supported).",
                fmt="hmgapi-usb-multi",
            )

        # 5. Unrecognized zip (e.g. hmgapi-mod-sdk-*.zip).
        return _invalid_package(
            filename,
            len(zip_bytes),
            "Unrecognized .zip archive (expected mod.json, NEMESIS.data, or a single HMGAPI/updates/*.zip).",
        )


def detect_mod_package_format(filename: str, zip_bytes: bytes) -> dict[str, Any]:
    """Return JSON-serializable inspection metadata for an uploaded mod/NEMESIS .zip (without payload_bytes)."""
    info = inspect_mod_package(filename, zip_bytes)
    info.pop("payload_bytes", None)
    return info


def annotate_package_with_installed(meta: dict[str, Any], installed_mods: dict[str, Any] | None) -> dict[str, Any]:
    """Compare inspected package metadata against state['installed_mods'] and attach version diff flags."""
    enriched = dict(meta)
    mods_map = (installed_mods or {}).get("mods") if isinstance(installed_mods, dict) else {}
    if not isinstance(mods_map, dict):
        mods_map = {}

    pkg_id = str(meta.get("id") or "")
    lookup_id = pkg_id[len("hmgapi.") :] if pkg_id.startswith("hmgapi.") else pkg_id
    if meta.get("format") == "gen5w-suite":
        enriched["installed_version"] = ""
        enriched["version_relation"] = "incremental"
        enriched["mod_id"] = lookup_id or "gen5w-suite"
        return enriched

    cur_ver = ""
    if meta.get("is_hmgapi_core"):
        cur_ver = str((installed_mods or {}).get("hmgapi_version") or "").strip()
    elif lookup_id and isinstance(mods_map.get(lookup_id), dict):
        cur_ver = str(mods_map[lookup_id].get("version") or "").strip()

    inc_ver = str(meta.get("version") or "").strip()
    if not cur_ver:
        relation = "new"
    elif not inc_ver:
        relation = "unknown"
    else:
        cmp_val = compare_versions(inc_ver, cur_ver)
        relation = "upgrade" if cmp_val > 0 else ("downgrade" if cmp_val < 0 else "same")

    enriched["installed_version"] = cur_ver
    enriched["version_relation"] = relation
    enriched["mod_id"] = lookup_id or pkg_id
    return enriched


async def _check_journal_pending(adb: Any) -> bool:
    out = (await adb.shell(f'[ -f "{_JOURNAL_PATH}" ] && echo PENDING || echo OK', timeout=15.0)).strip()
    return "PENDING" in out.splitlines()[-1:] if out else False


async def _restart_mod_services(adb: Any, restart_pairs: list[tuple[str, str]], has_self_mod: bool) -> list[str]:
    restarted: list[str] = []
    seen: set[tuple[str, str]] = set()
    for mod_id, svc_name in restart_pairs:
        key = (mod_id, svc_name)
        if key in seen or (mod_id, svc_name) in _REBOOT_ONLY_SERVICES:
            continue
        if not _VALID_ID_RE.match(mod_id) or not _VALID_ID_RE.match(svc_name):
            continue
        seen.add(key)
        cmd = f'{_HMGAPID_LOCATE}; "$H" service-restart {shlex.quote(mod_id)} {shlex.quote(svc_name)} 2>&1'
        rc, _ = await _run_checked(adb, cmd, timeout=30.0)
        if rc == 0:
            restarted.append(f"{mod_id}/{svc_name}")
    if has_self_mod:
        await _run_checked(
            adb,
            "/system/bin/am startservice --user 0 -n dev.lemoyne.homeassistant/.HaService 2>&1 || true",
            timeout=15.0,
        )
    return restarted


async def _install_single_nemesis_on_adb(
    adb: Any,
    info: dict[str, Any],
    *,
    force: bool,
    restart_services: bool,
) -> dict[str, Any]:
    safe_name = info["payload_filename"]
    remote_zip = f"/data/local/tmp/{safe_name}"
    is_core = bool(info["is_hmgapi_core"])
    await _push_verified(adb, remote_zip, info["payload_bytes"], mode=0o644)

    env_parts: list[str] = []
    if is_core:
        env_parts.extend(["HMGAPI_SOURCE=adb", "HMGAPI_WITH_NEMESIS=1"])
        if force:
            env_parts.append("HMGAPI_FORCE=1")
    env_prefix = (" ".join(env_parts) + " ") if env_parts else ""
    qr = shlex.quote(remote_zip)
    inner = (
        'N=/system/xbin/nemesis; [ -x "$N" ] || N=nemesis; '
        f'OUT=$({env_prefix}"$N" install {qr} 2>&1); rc=$?; '
        'case "$OUT" in '
        '*"already installed"*|*"pass --update"*|*"same version"*|*"downgrade"*) '
        'echo "$OUT"; '
        f'{env_prefix}"$N" install --update --force --accept-risk {qr} 2>&1; rc=$? ;; '
        '*) echo "$OUT" ;; '
        "esac; "
        f"rm -f {qr}; "
        "exit $rc"
    )
    cmd = _wrap_root_sh(inner)
    timeout = 240.0 if is_core else 120.0
    rc, out = await _run_checked(adb, cmd, timeout=timeout)

    warnings = list(info.get("warnings") or [])
    warnings.extend(extract_mod_app_warnings(out))
    reboot_recommended = bool(info.get("reboot_recommended")) or ("restart the head unit" in out.lower())
    reboot_reasons = list(info.get("reboot_reasons") or [])
    if "restart the head unit" in out.lower() and not reboot_reasons:
        reboot_reasons.append("HMG-API engine requested a restart")

    restarted: list[str] = []
    if rc == 0 and restart_services and info.get("restart_services"):
        mod_slug = info["id"][len("hmgapi.") :] if info["id"].startswith("hmgapi.") else info["id"]
        pairs = [(mod_slug, s) for s in info["restart_services"]]
        restarted = await _restart_mod_services(adb, pairs, has_self_mod=(mod_slug == MOD_ID))

    ok = rc == 0
    error = ""
    if not ok:
        if rc == -1:
            error = "ADB shell ended without returning an exit status (possible disconnect or timeout)"
        elif out:
            last_lines = [ln.strip() for ln in out.splitlines() if ln.strip()][-2:]
            error = f"NEMESIS install exited {rc}: " + " | ".join(last_lines)
        else:
            error = f"NEMESIS install exited {rc}"

    return {
        "ok": ok,
        "exit_code": rc,
        "stage": "install" if not ok else "done",
        "error": error,
        "filename": info["filename"],
        "package_format": "nemesis",
        "package_id": info["id"],
        "package_name": info["name"],
        "package_version": info["version"],
        "is_hmgapi_core": is_core,
        "author_uuid": info["author_uuid"],
        "signed": info["signed"],
        "unwrapped_from": info["unwrapped_from"],
        "restarted_services": restarted,
        "reboot_recommended": reboot_recommended,
        "reboot_reasons": reboot_reasons,
        "warnings": warnings,
        "output": out,
    }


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

    payload_bytes = mod_zip_bytes
    if mod_zip_bytes:
        info = inspect_mod_package(f"{MOD_ID}-bootstrap.zip", mod_zip_bytes)
        if info["valid"] and info["format"] == "hmgapi":
            payload_bytes = info["payload_bytes"]
        elif not info["valid"] and not mod_zip_bytes.startswith(b"PK\x03\x04"):
            return {"ok": False, "error": info["error"], "steps": steps}

    async with AsyncGen5wAdbClient(host, port, timeout=45.0) as adb:
        ver_out = (await adb.shell(f'{_HMGAPID_LOCATE}; "$H" version')).replace("\r", "").strip()
        steps.append(f"Connected to head unit ({ver_out or adb.banner})")

        if payload_bytes:
            remote_zip = f"/data/local/tmp/{MOD_ID}-bootstrap.zip"
            await adb.push_bytes(remote_zip, payload_bytes, mode=0o644)
            install_cmd = (
                f"{_HMGAPID_LOCATE}; "
                f'"$H" engine install {shlex.quote(remote_zip)} 2>&1; rc=$?; '
                f"rm -f {shlex.quote(remote_zip)}; exit $rc"
            )
            rc, inst_out = await _run_checked(adb, install_cmd, timeout=90.0)
            steps.append(f"Mod install (rc={rc}): {inst_out or 'OK'}")
            if rc != 0:
                return {"ok": False, "error": f"Mod install failed (rc={rc}): {inst_out[:240]}", "steps": steps}

        if disable_openlink:
            dis_cmd = f'{_HMGAPID_LOCATE}; "$H" disable {LEGACY_OPENLINK_MOD_ID} 2>/dev/null || true'
            await adb.shell(dis_cmd, timeout=20.0)
            steps.append(f"Disabled {LEGACY_OPENLINK_MOD_ID}")

        await adb.push_bytes("/data/local/tmp/gen5w-ha-config.json", config_bytes, mode=0o600)
        vault_cmd = (
            f"{_HMGAPID_LOCATE}; "
            f'"$H" sh \'mkdir -p /data/hmgapi/mods-data/{MOD_ID} && '
            f"chmod 700 /data/hmgapi/mods-data/{MOD_ID} && "
            f"cp /data/local/tmp/gen5w-ha-config.json /data/hmgapi/mods-data/{MOD_ID}/config.json && "
            f"chmod 600 /data/hmgapi/mods-data/{MOD_ID}/config.json && "
            "rm -f /data/local/tmp/gen5w-ha-config.json'"
        )
        v_rc, v_out = await _run_checked(adb, vault_cmd, timeout=20.0)
        if v_rc != 0:
            steps.append(f"Config vault failed (rc={v_rc}): {v_out}")
            return {"ok": False, "error": f"Config vault provisioning failed (rc={v_rc})", "steps": steps}
        steps.append("Provisioned scoped Home Assistant config vault")

        apply_cmd = (
            f"{_HMGAPID_LOCATE}; "
            '"$H" engine apply --gear-unknown-ok 2>&1; rc=$?; '
            '[ $rc -eq 0 ] && { "$H" engine apps 2>&1; rc=$?; }; '
            f'[ $rc -eq 0 ] && (("$H" service-restart {MOD_ID} daemon 2>/dev/null || "$H" service-start {MOD_ID} daemon 2>/dev/null || true) && '
            "(/system/bin/am startservice --user 0 -n dev.lemoyne.homeassistant/.HaService 2>/dev/null || true)); "
            "exit $rc"
        )
        a_rc, apply_out = await _run_checked(adb, apply_cmd, timeout=90.0)
        tail = apply_out.splitlines()[-1] if apply_out else "OK"
        steps.append(f"Engine apply & service restart (rc={a_rc}): {tail}")
        if a_rc != 0:
            return {"ok": False, "error": f"Engine apply failed (rc={a_rc}): {apply_out[:240]}", "steps": steps}

    return {"ok": True, "steps": steps}


def _parse_suite_probe(raw: str) -> dict[str, Any]:
    """Parse structured output of _probe_suite_state_on_adb."""
    section = ""
    stamp_lines: list[str] = []
    installed_ver = ""
    flags: dict[str, str] = {}
    bins: dict[str, str] = {}
    mods: dict[str, tuple[str, bool]] = {}

    for line in (raw or "").replace("\r", "").splitlines():
        s = line.strip()
        if s in ("===STAMP===", "===INSTALLED===", "===FLAGS===", "===BINS===", "===MODS===", "===END==="):
            section = s
            continue
        if not s:
            continue
        if section == "===STAMP===":
            stamp_lines.append(s)
        elif section == "===INSTALLED===":
            if s.startswith("version "):
                installed_ver = s[len("version ") :].strip()
        elif section == "===FLAGS===":
            if "=" in s:
                k, v = s.split("=", 1)
                flags[k.strip()] = v.strip()
        elif section == "===BINS===":
            parts = s.split()
            if len(parts) >= 2 and _MD5_RE.match(parts[1]):
                bins[parts[0]] = parts[1].lower()
        elif section == "===MODS===":
            parts = s.split()
            if len(parts) >= 3 and _MD5_RE.match(parts[1]):
                mods[parts[0]] = (parts[1].lower(), parts[2] == "1")

    return {
        "stamp_text": "\n".join(stamp_lines),
        "installed_version": installed_ver,
        "has_nem_core": flags.get("HAS_NEM_CORE") == "1",
        "pending_apk": flags.get("PENDING_APK") == "1",
        "journal": flags.get("JOURNAL") == "1",
        "bins": bins,
        "mods": mods,
    }


def _core_matches_stamp(probe: dict[str, Any], incoming_stamp_raw: str) -> bool:
    """Return True when on-unit core stamp, installed.txt version, and binary MD5s match incoming CORE_STAMP."""
    want_lines = [ln.strip() for ln in (incoming_stamp_raw or "").replace("\r", "").splitlines() if ln.strip()]
    want_text = "\n".join(want_lines)
    if not want_text or not probe.get("stamp_text"):
        return False
    if probe["stamp_text"] != want_text:
        return False
    if not probe.get("has_nem_core") or probe.get("pending_apk"):
        return False
    stamp_map = _parse_stamp_map(want_text)
    want_ver = stamp_map.get("version", "")
    if not want_ver or probe.get("installed_version") != want_ver:
        return False
    bins = probe.get("bins") or {}
    for key in ("hmgapid", "lpatch", "libhmgapi_hook.so", "hmgapi-hook.jar", "HmgApi.apk"):
        if key in stamp_map and bins.get(key) != stamp_map[key].lower():
            return False
    if "app_process" in stamp_map:
        want_ap = stamp_map["app_process"].lower()
        if bins.get("app_process") != want_ap and bins.get("app_process.real") != want_ap:
            return False
    return True


async def _probe_suite_state_on_adb(adb: Any) -> dict[str, Any]:
    """Query on-unit CORE_STAMP, installed.txt, core binary MD5s, journal flag, and mod manifest MD5s."""
    inner = (
        'sum_f() { [ -f "$1" ] || return; '
        'm=$(set -- $(md5 "$1" 2>/dev/null); echo "$1"); '
        '[ -n "$m" ] || m=$(set -- $(md5sum "$1" 2>/dev/null); echo "$1"); '
        'echo "$m"; }; '
        'echo "===STAMP==="; '
        f"cat {_SUITE_CORE_STAMP_PATH} 2>/dev/null || true; "
        'echo "===INSTALLED==="; '
        'if [ -f /data/hmgapi/installed.txt ]; then '
        'while read -r _k _v; do [ "$_k" = "version" ] && { echo "$_k $_v"; break; }; done < /data/hmgapi/installed.txt; '
        'fi; '
        'echo "===FLAGS==="; '
        '[ -f /data/nemesis/apps/hmgapi/NEMESIS.data ] && echo "HAS_NEM_CORE=1" || echo "HAS_NEM_CORE=0"; '
        '[ -f /data/hmgapi/public/HmgApi.apk ] && echo "PENDING_APK=1" || echo "PENDING_APK=0"; '
        f'[ -f "{_JOURNAL_PATH}" ] && echo "JOURNAL=1" || echo "JOURNAL=0"; '
        'echo "===BINS==="; '
        'echo "hmgapid $(sum_f /system/bin/hmgapid)"; '
        'echo "lpatch $(sum_f /system/bin/lpatch)"; '
        'echo "app_process $(sum_f /system/bin/app_process)"; '
        'echo "app_process.real $(sum_f /system/bin/app_process.real)"; '
        'echo "libhmgapi_hook.so $(sum_f /system/lib/libhmgapi_hook.so)"; '
        'echo "hmgapi-hook.jar $(sum_f /system/framework/hmgapi-hook.jar)"; '
        'echo "HmgApi.apk $(sum_f /data/hmgapi/HmgApi.apk)"; '
        'echo "===MODS==="; '
        "for d in /data/hmgapi/mods/*; do "
        '[ -d "$d" ] || continue; '
        "id=${d##*/}; "
        '[ -f "$d/mod.json" ] && [ -f "$d/META-HMGAPI/manifest.json" ] || continue; '
        'ms=$(sum_f "$d/META-HMGAPI/manifest.json"); '
        'off=0; [ -f "$d/.disabled" ] && off=1; '
        'echo "$id $ms $off"; '
        "done; "
        'echo "===END==="'
    )
    _rc, out = await _run_checked(adb, _wrap_root_sh(inner), timeout=45.0)
    return _parse_suite_probe(out)


async def _install_suite_on_adb(
    adb: Any,
    info: dict[str, Any],
    *,
    force: bool = False,
    restart_services: bool = True,
) -> dict[str, Any]:
    """Incrementally deploy a stamped gen5w-suite USB zip over an open ADB connection."""
    suite_filename = info["filename"]
    suite_ver = str(info.get("suite_version") or info.get("version") or "")
    results: list[dict[str, Any]] = []
    all_warnings: list[str] = list(info.get("warnings") or [])
    reboot_reasons: list[str] = []
    restarted_services: list[str] = []
    pending_restarts: list[tuple[str, str]] = []
    has_self_mod = False
    apply_output = ""
    stage_error = ""
    stage_name = "done"
    exit_code = 0

    with zipfile.ZipFile(io.BytesIO(info["payload_bytes"])) as zf:
        lower_map = {n.lower(): n for n in zf.namelist() if n and not n.endswith("/")}
        core_stamp_raw = zf.read(lower_map["hmgapi/core_stamp"]).decode("utf-8", errors="replace")
        core_bytes = zf.read(lower_map["packages/hmgapi.zip"])
        core_info = inspect_mod_package("hmgapi.zip", core_bytes)
        core_info["filename"] = suite_filename

        mod_entries: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for sm in info.get("suite_mods") or []:
            entry_name = sm["entry"]
            m_bytes = zf.read(entry_name)
            m_info = inspect_mod_package(posixpath.basename(entry_name), m_bytes)
            m_info["filename"] = suite_filename
            mod_entries.append((sm, m_info))

    probe = await _probe_suite_state_on_adb(adb)

    # 1. Core update (skip when CORE_STAMP + installed.txt + key binary MD5s match and not force).
    core_updated = False
    if not force and _core_matches_stamp(probe, core_stamp_raw):
        results.append(
            {
                "ok": True,
                "skipped": True,
                "exit_code": 0,
                "stage": "skipped",
                "error": "",
                "filename": suite_filename,
                "suite_entry": "packages/hmgapi.zip",
                "package_format": "nemesis",
                "package_id": "hmgapi",
                "package_name": core_info.get("name") or "HMG-API",
                "package_version": core_info.get("version") or info.get("core_version") or "",
                "is_hmgapi_core": True,
                "author_uuid": "",
                "signed": False,
                "unwrapped_from": ["gen5w-suite"],
                "restarted_services": [],
                "reboot_recommended": False,
                "reboot_reasons": [],
                "warnings": [],
                "output": "Already up to date (skipped)",
            }
        )
    else:
        core_info["unwrapped_from"] = ["gen5w-suite"]
        core_res = await _install_single_nemesis_on_adb(adb, core_info, force=force, restart_services=restart_services)
        core_res["skipped"] = False
        core_res["suite_entry"] = "packages/hmgapi.zip"
        results.append(core_res)
        all_warnings.extend(core_res["warnings"])
        reboot_reasons.extend(core_res["reboot_reasons"])
        restarted_services.extend(core_res["restarted_services"])
        if not core_res["ok"]:
            return {
                "ok": False,
                "exit_code": core_res["exit_code"],
                "stage": "install",
                "error": core_res["error"],
                "filename": suite_filename,
                "package_format": "gen5w-suite",
                "package_id": "gen5w-suite",
                "package_version": suite_ver,
                "results": results,
                "installed_count": 0,
                "skipped_count": 0,
                "apply_output": "",
                "warnings": list(dict.fromkeys(all_warnings)),
                "reboot_recommended": bool(reboot_reasons),
                "reboot_reasons": list(dict.fromkeys(reboot_reasons)),
                "restarted_services": list(dict.fromkeys(restarted_services)),
            }
        core_updated = True
        stamp_body = core_stamp_raw.replace("\r", "").rstrip("\n")
        if stamp_body:
            write_stamp = (
                f"mkdir -p /data/hmgapi && cat <<'__GEN5W_STAMP__' > {_SUITE_CORE_STAMP_PATH}\n"
                f"{stamp_body}\n"
                "__GEN5W_STAMP__\n"
                f"chmod 600 {_SUITE_CORE_STAMP_PATH}"
            )
            await _run_checked(adb, _wrap_root_sh(write_stamp), timeout=20.0)

    # 2. Partition suite mods into unchanged (skipped) vs changed (to install).
    on_car_mods: dict[str, tuple[str, bool]] = probe.get("mods") or {}
    to_install: list[tuple[dict[str, Any], dict[str, Any], bool]] = []
    for sm, m_info in mod_entries:
        mid = m_info["id"]
        cur = on_car_mods.get(mid)
        was_off = bool(cur and cur[1])
        want_md5 = str(sm.get("stamp_md5") or "").lower()
        if not force and cur is not None and want_md5 and cur[0] == want_md5:
            results.append(
                {
                    "ok": True,
                    "skipped": True,
                    "exit_code": 0,
                    "stage": "skipped",
                    "error": "",
                    "filename": suite_filename,
                    "suite_entry": sm["entry"],
                    "package_format": "hmgapi",
                    "package_id": mid,
                    "package_name": m_info["name"],
                    "package_version": m_info["version"],
                    "is_hmgapi_core": False,
                    "author_uuid": m_info["author_uuid"],
                    "signed": m_info["signed"],
                    "unwrapped_from": ["gen5w-suite"],
                    "restarted_services": [],
                    "reboot_recommended": False,
                    "reboot_reasons": [],
                    "warnings": [],
                    "output": "Already up to date (skipped)",
                }
            )
        else:
            to_install.append((sm, m_info, was_off))

    # 3. Pre-flight check for pending apply journal before installing changed mods.
    if to_install:
        journal_pending = await _check_journal_pending(adb) if core_updated else bool(probe.get("journal"))
        if journal_pending:
            err = (
                "An earlier HMG-API apply is unfinished or waiting in trial mode "
                f"({_JOURNAL_PATH} exists). Run Engine Keep or Engine Recover first."
            )
            for sm, m_info, _was_off in to_install:
                results.append(
                    {
                        "ok": False,
                        "skipped": False,
                        "exit_code": 1,
                        "stage": "preflight",
                        "error": err,
                        "filename": suite_filename,
                        "suite_entry": sm["entry"],
                        "package_format": "hmgapi",
                        "package_id": m_info["id"],
                        "package_name": m_info["name"],
                        "package_version": m_info["version"],
                        "is_hmgapi_core": False,
                        "author_uuid": m_info["author_uuid"],
                        "signed": m_info["signed"],
                        "unwrapped_from": ["gen5w-suite"],
                        "restarted_services": [],
                        "reboot_recommended": False,
                        "reboot_reasons": [],
                        "warnings": list(m_info["warnings"]),
                        "output": err,
                    }
                )
            skipped_cnt = sum(1 for r in results if r.get("skipped"))
            installed_cnt = sum(1 for r in results if r.get("ok") and not r.get("skipped"))
            return {
                "ok": False,
                "exit_code": 1,
                "stage": "preflight",
                "error": err,
                "filename": suite_filename,
                "package_format": "gen5w-suite",
                "package_id": "gen5w-suite",
                "package_version": suite_ver,
                "results": results,
                "installed_count": installed_cnt,
                "skipped_count": skipped_cnt,
                "apply_output": "",
                "warnings": list(dict.fromkeys(all_warnings)),
                "reboot_recommended": bool(reboot_reasons),
                "reboot_reasons": list(dict.fromkeys(reboot_reasons)),
                "restarted_services": list(dict.fromkeys(restarted_services)),
            }

    # 4. Push & install changed mods (preserving .disabled and handling lemoyneiv legacy->v2 author key transition).
    installed_any_mod = False
    for sm, m_info, was_off in to_install:
        mid = m_info["id"]
        safe_name = m_info["payload_filename"]
        remote_zip = f"/data/local/tmp/{safe_name}"
        qr = shlex.quote(remote_zip)
        qmid = shlex.quote(mid)
        await _push_verified(adb, remote_zip, m_info["payload_bytes"], mode=0o644)

        cmd = f'{_HMGAPID_LOCATE}; "$H" engine install {qr} --force --any-car 2>&1; rc=$?; exit $rc'
        rc, out = await _run_checked(adb, cmd, timeout=120.0)
        if rc != 0 and mid in on_car_mods and "signed by a different author" in out and (
            (_SUITE_LEGACY_UUID in out and _SUITE_V2_UUID in out)
        ):
            mig_cmd = (
                f'{_HMGAPID_LOCATE}; "$H" engine remove {qmid} --from-nemesis >/dev/null 2>&1 || true; '
                f'"$H" engine install {qr} --force --any-car 2>&1; rc=$?; exit $rc'
            )
            rc, mig_out = await _run_checked(adb, mig_cmd, timeout=120.0)
            out = f"Migrated {mid} author key (preserving settings)\n{mig_out}".strip()
        await _run_checked(adb, f"rm -f {qr}", timeout=15.0)

        if rc == 0 and was_off:
            await _run_checked(
                adb,
                _wrap_root_sh(f": > /data/hmgapi/mods/{qmid}/.disabled"),
                timeout=15.0,
            )

        w = list(m_info["warnings"]) + extract_mod_app_warnings(out)
        all_warnings.extend(w)
        ok = rc == 0
        err = ""
        if not ok:
            if rc == -1:
                err = "ADB shell ended without returning an exit status"
            elif out:
                tail = " | ".join(ln.strip() for ln in out.splitlines() if ln.strip())[-240:]
                err = f"engine install exited {rc}: {tail}"
            else:
                err = f"engine install exited {rc}"
            if not stage_error:
                stage_error = f"{mid}: {err}"
                stage_name = "install"
                exit_code = rc
        else:
            installed_any_mod = True
            if not was_off:
                reboot_reasons.extend(m_info["reboot_reasons"])
                for svc in m_info["restart_services"]:
                    pending_restarts.append((mid, svc))
                if mid == MOD_ID:
                    has_self_mod = True

        results.append(
            {
                "ok": ok,
                "skipped": False,
                "exit_code": rc,
                "stage": "done" if ok else "install",
                "error": err,
                "filename": suite_filename,
                "suite_entry": sm["entry"],
                "package_format": "hmgapi",
                "package_id": mid,
                "package_name": m_info["name"],
                "package_version": m_info["version"],
                "is_hmgapi_core": False,
                "author_uuid": m_info["author_uuid"],
                "signed": m_info["signed"],
                "unwrapped_from": ["gen5w-suite"],
                "restarted_services": [],
                "reboot_recommended": bool(m_info["reboot_reasons"]) and not was_off,
                "reboot_reasons": list(m_info["reboot_reasons"]) if not was_off else [],
                "warnings": w,
                "output": f"{out}\n(preserved disabled state)".strip() if (ok and was_off) else out,
            }
        )

    # 5. Single shared engine apply + engine apps + service restarts for updated mods.
    if installed_any_mod:
        apply_flags = " --force" if force else ""
        apply_cmd = (
            f"{_HMGAPID_LOCATE}; "
            f'"$H" engine apply --gear-unknown-ok{apply_flags} 2>&1; rc=$?; '
            '[ $rc -eq 0 ] && { "$H" engine apps 2>&1; rc=$?; }; '
            "exit $rc"
        )
        a_rc, apply_output = await _run_checked(adb, apply_cmd, timeout=180.0)
        all_warnings.extend(extract_mod_app_warnings(apply_output))
        if "restart the head unit" in apply_output.lower():
            reboot_reasons.append("HMG-API engine requested a restart")
        if a_rc != 0:
            tail = " | ".join(ln.strip() for ln in apply_output.splitlines() if ln.strip())[-240:]
            a_err = f"engine apply/apps exited {a_rc}: {tail}" if tail else f"engine apply/apps exited {a_rc}"
            if a_rc == 75:
                a_err = f"Refused: vehicle is not in Park (exit 75). {tail}"
            stage_error = f"{stage_error}; {a_err}" if stage_error else a_err
            stage_name = "apply"
            exit_code = a_rc
        elif restart_services and (pending_restarts or has_self_mod):
            done_restarts = await _restart_mod_services(adb, pending_restarts, has_self_mod=has_self_mod)
            restarted_services.extend(done_restarts)
            for r in results:
                if r["ok"] and not r.get("skipped") and r["package_format"] == "hmgapi":
                    prefix = f"{r['package_id']}/"
                    r["restarted_services"] = [s for s in done_restarts if s.startswith(prefix)]

    dedup_reasons = list(dict.fromkeys(reboot_reasons))
    all_ok = all(r["ok"] for r in results) and not stage_error
    skipped_cnt = sum(1 for r in results if r.get("skipped"))
    installed_cnt = sum(1 for r in results if r.get("ok") and not r.get("skipped"))
    return {
        "ok": all_ok,
        "exit_code": 0 if all_ok else (exit_code or 1),
        "stage": "done" if all_ok else stage_name,
        "error": "" if all_ok else stage_error,
        "filename": suite_filename,
        "package_format": "gen5w-suite",
        "package_id": "gen5w-suite",
        "package_version": suite_ver,
        "results": results,
        "installed_count": installed_cnt,
        "skipped_count": skipped_cnt,
        "apply_output": apply_output,
        "warnings": list(dict.fromkeys(all_warnings)),
        "reboot_recommended": bool(dedup_reasons),
        "reboot_reasons": dedup_reasons,
        "restarted_services": list(dict.fromkeys(restarted_services)),
    }


async def install_suite_zip_over_adb(
    host: str,
    port: int,
    filename: str,
    zip_bytes: bytes,
    *,
    force: bool = False,
    restart_services: bool = True,
) -> dict[str, Any]:
    """Incrementally deploy a stamped gen5w-suite-*-usb.zip over Wireless ADB."""
    info = inspect_mod_package(filename, zip_bytes)
    if not info.get("valid") or info.get("format") != "gen5w-suite":
        return {
            "ok": False,
            "exit_code": 2,
            "stage": "inspect",
            "error": info.get("error") or "Not a valid stamped gen5w-suite .zip archive",
            "filename": filename,
            "package_format": info.get("format", "invalid"),
            "results": [],
            "installed_count": 0,
            "skipped_count": 0,
            "warnings": [],
            "reboot_recommended": False,
            "reboot_reasons": [],
            "restarted_services": [],
        }
    conn_timeout = max(240.0, min(300.0, len(zip_bytes) / (64 * 1024) + 120.0))
    async with AsyncGen5wAdbClient(host, port, timeout=conn_timeout) as adb:
        return await _install_suite_on_adb(adb, info, force=force, restart_services=restart_services)


async def install_mod_zip_over_adb(
    host: str,
    port: int,
    filename: str,
    zip_bytes: bytes,
    *,
    force: bool = False,
    any_car: bool = False,
    restart_services: bool = True,
) -> dict[str, Any]:
    """Validate, unwrap, push (verified), and install a single HMG-API mod, NEMESIS, or gen5w-suite package."""
    batch = await install_mod_zips_batch_over_adb(
        host,
        port,
        [(filename, zip_bytes)],
        force=force,
        any_car=any_car,
        restart_services=restart_services,
    )
    if batch.get("package_format") == "gen5w-suite":
        return batch
    results = batch.get("results") or []
    if results:
        item = dict(results[0])
        if batch.get("apply_output"):
            sep = "\n" if item.get("output") else ""
            item["output"] = f"{item.get('output') or ''}{sep}{batch['apply_output']}"
        if batch.get("restarted_services") and not item.get("restarted_services"):
            item["restarted_services"] = batch["restarted_services"]
        if batch.get("warnings"):
            merged_w = list(dict.fromkeys(list(item.get("warnings") or []) + list(batch["warnings"])))
            item["warnings"] = merged_w
        if batch.get("reboot_recommended"):
            item["reboot_recommended"] = True
            item["reboot_reasons"] = list(
                dict.fromkeys(list(item.get("reboot_reasons") or []) + list(batch.get("reboot_reasons") or []))
            )
        if not batch.get("ok") and item.get("ok"):
            item["ok"] = False
            item["exit_code"] = batch.get("exit_code", -1)
            item["stage"] = batch.get("stage", "apply")
            item["error"] = batch.get("error", "Engine apply failed")
        return item
    return {
        "ok": False,
        "exit_code": batch.get("exit_code", 1),
        "stage": batch.get("stage", "inspect"),
        "error": batch.get("error", "No package installed"),
        "filename": filename,
        "output": "",
        "warnings": [],
        "reboot_recommended": False,
        "reboot_reasons": [],
        "restarted_services": [],
    }


async def install_mod_zips_batch_over_adb(
    host: str,
    port: int,
    items: list[tuple[str, bytes]],
    *,
    force: bool = False,
    any_car: bool = False,
    restart_services: bool = True,
) -> dict[str, Any]:
    """Inspect all zips upfront, then install over a single ADB session with one shared engine apply."""
    if not items:
        return {
            "ok": False,
            "stage": "inspect",
            "error": "No .zip files provided",
            "results": [],
            "warnings": [],
            "reboot_recommended": False,
            "reboot_reasons": [],
            "restarted_services": [],
        }

    inspected: list[dict[str, Any]] = []
    invalid_results: list[dict[str, Any]] = []
    for fname, raw in items:
        info = inspect_mod_package(fname, raw)
        if not info["valid"]:
            invalid_results.append(
                {
                    "ok": False,
                    "exit_code": 2,
                    "stage": "inspect",
                    "error": info["error"],
                    "filename": fname,
                    "package_format": info["format"],
                    "package_id": "",
                    "package_name": "",
                    "package_version": "",
                    "is_hmgapi_core": False,
                    "warnings": [],
                    "reboot_recommended": False,
                    "reboot_reasons": [],
                    "restarted_services": [],
                    "output": "",
                }
            )
        else:
            inspected.append(info)

    if invalid_results:
        return {
            "ok": False,
            "stage": "inspect",
            "exit_code": 2,
            "error": "; ".join(f"{r['filename']}: {r['error']}" for r in invalid_results),
            "results": invalid_results,
            "warnings": [],
            "reboot_recommended": False,
            "reboot_reasons": [],
            "restarted_services": [],
        }

    # Order: Gen5W Suite bundles first (incremental), then HMG-API core, then HMG-API mods, then other NEMESIS pkgs.
    suite_items = [i for i in inspected if i["format"] == "gen5w-suite"]
    core_items = [i for i in inspected if i["is_hmgapi_core"]]
    hmg_items = [i for i in inspected if i["format"] == "hmgapi"]
    nem_items = [i for i in inspected if i["format"] == "nemesis" and not i["is_hmgapi_core"]]

    results: list[dict[str, Any]] = []
    all_warnings: list[str] = []
    reboot_reasons: list[str] = []
    restarted_services: list[str] = []
    pending_restarts: list[tuple[str, str]] = []
    has_self_mod = False
    apply_output = ""
    stage_error = ""
    stage_name = "done"
    exit_code = 0

    max_size = max(len(i["payload_bytes"]) for i in inspected)
    conn_timeout = max(90.0, min(300.0, max_size / (64 * 1024) + 60.0))
    if core_items or suite_items:
        conn_timeout = max(conn_timeout, 240.0)

    if len(inspected) == 1 and len(suite_items) == 1:
        async with AsyncGen5wAdbClient(host, port, timeout=conn_timeout) as adb:
            return await _install_suite_on_adb(
                adb, suite_items[0], force=force, restart_services=restart_services
            )

    async with AsyncGen5wAdbClient(host, port, timeout=conn_timeout) as adb:
        # 0. Incremental Gen5W Suite bundles (if combined with additional packages in one batch).
        for info in suite_items:
            s_res = await _install_suite_on_adb(adb, info, force=force, restart_services=restart_services)
            results.extend(s_res.get("results") or [])
            all_warnings.extend(s_res.get("warnings") or [])
            reboot_reasons.extend(s_res.get("reboot_reasons") or [])
            restarted_services.extend(s_res.get("restarted_services") or [])
            if s_res.get("apply_output"):
                apply_output = f"{apply_output}\n{s_res['apply_output']}".strip()
            if not s_res.get("ok"):
                skipped_cnt = sum(1 for r in results if r.get("skipped"))
                installed_cnt = sum(1 for r in results if r.get("ok") and not r.get("skipped"))
                return {
                    "ok": False,
                    "stage": s_res.get("stage", "install"),
                    "exit_code": s_res.get("exit_code", 1),
                    "error": s_res.get("error", "Suite deploy failed"),
                    "results": results,
                    "installed_count": installed_cnt,
                    "skipped_count": skipped_cnt,
                    "apply_output": apply_output,
                    "warnings": list(dict.fromkeys(all_warnings)),
                    "reboot_recommended": bool(reboot_reasons),
                    "reboot_reasons": list(dict.fromkeys(reboot_reasons)),
                    "restarted_services": list(dict.fromkeys(restarted_services)),
                }

        # 1. HMG-API core updates first.
        for info in core_items:
            res = await _install_single_nemesis_on_adb(adb, info, force=force, restart_services=restart_services)
            results.append(res)
            all_warnings.extend(res["warnings"])
            reboot_reasons.extend(res["reboot_reasons"])
            restarted_services.extend(res["restarted_services"])
            if not res["ok"]:
                return {
                    "ok": False,
                    "stage": "install",
                    "exit_code": res["exit_code"],
                    "error": res["error"],
                    "results": results,
                    "apply_output": "",
                    "warnings": list(dict.fromkeys(all_warnings)),
                    "reboot_recommended": bool(reboot_reasons),
                    "reboot_reasons": list(dict.fromkeys(reboot_reasons)),
                    "restarted_services": list(dict.fromkeys(restarted_services)),
                }

        # 2. Pre-flight check for a pending/trial apply journal before installing HMG-API mods.
        installed_any_hmg = False
        if hmg_items and await _check_journal_pending(adb):
            err = (
                "An earlier HMG-API apply is unfinished or waiting in trial mode "
                f"({_JOURNAL_PATH} exists). Run Engine Keep or Engine Recover first."
            )
            for info in hmg_items:
                results.append(
                    {
                        "ok": False,
                        "exit_code": 1,
                        "stage": "preflight",
                        "error": err,
                        "filename": info["filename"],
                        "package_format": "hmgapi",
                        "package_id": info["id"],
                        "package_name": info["name"],
                        "package_version": info["version"],
                        "is_hmgapi_core": False,
                        "author_uuid": info["author_uuid"],
                        "signed": info["signed"],
                        "unwrapped_from": info["unwrapped_from"],
                        "warnings": list(info["warnings"]),
                        "reboot_recommended": False,
                        "reboot_reasons": [],
                        "restarted_services": [],
                        "output": err,
                    }
                )
            return {
                "ok": False,
                "stage": "preflight",
                "exit_code": 1,
                "error": err,
                "results": results,
                "apply_output": "",
                "warnings": list(dict.fromkeys(all_warnings)),
                "reboot_recommended": bool(reboot_reasons),
                "reboot_reasons": list(dict.fromkeys(reboot_reasons)),
                "restarted_services": list(dict.fromkeys(restarted_services)),
            }

        # 3. Install each HMG-API mod zip via `engine install` (deferring apply/apps until all are staged).
        for info in hmg_items:
            safe_name = info["payload_filename"]
            remote_zip = f"/data/local/tmp/{safe_name}"
            qr = shlex.quote(remote_zip)
            await _push_verified(adb, remote_zip, info["payload_bytes"], mode=0o644)

            flags = ""
            if force:
                flags += " --force"
            if any_car:
                flags += " --any-car"
            cmd = f'{_HMGAPID_LOCATE}; "$H" engine install {qr}{flags} 2>&1; rc=$?; rm -f {qr}; exit $rc'
            rc, out = await _run_checked(adb, cmd, timeout=120.0)
            w = list(info["warnings"]) + extract_mod_app_warnings(out)
            all_warnings.extend(w)
            ok = rc == 0
            err = ""
            if not ok:
                if rc == -1:
                    err = "ADB shell ended without returning an exit status"
                elif out:
                    tail = " | ".join(ln.strip() for ln in out.splitlines() if ln.strip())[-240:]
                    err = f"engine install exited {rc}: {tail}"
                else:
                    err = f"engine install exited {rc}"
                if not stage_error:
                    stage_error = f"{info['id']}: {err}"
                    stage_name = "install"
                    exit_code = rc
            else:
                installed_any_hmg = True
                reboot_reasons.extend(info["reboot_reasons"])
                for svc in info["restart_services"]:
                    pending_restarts.append((info["id"], svc))
                if info["id"] == MOD_ID:
                    has_self_mod = True

            results.append(
                {
                    "ok": ok,
                    "exit_code": rc,
                    "stage": "done" if ok else "install",
                    "error": err,
                    "filename": info["filename"],
                    "package_format": "hmgapi",
                    "package_id": info["id"],
                    "package_name": info["name"],
                    "package_version": info["version"],
                    "is_hmgapi_core": False,
                    "author_uuid": info["author_uuid"],
                    "signed": info["signed"],
                    "unwrapped_from": info["unwrapped_from"],
                    "restarted_services": [],
                    "reboot_recommended": bool(info["reboot_reasons"]),
                    "reboot_reasons": list(info["reboot_reasons"]),
                    "warnings": w,
                    "output": out,
                }
            )

        # 4. Run ONE shared `engine apply --gear-unknown-ok` + `engine apps` for all newly installed HMG-API mods.
        if installed_any_hmg:
            apply_flags = " --force" if force else ""
            apply_cmd = (
                f"{_HMGAPID_LOCATE}; "
                f'"$H" engine apply --gear-unknown-ok{apply_flags} 2>&1; rc=$?; '
                '[ $rc -eq 0 ] && { "$H" engine apps 2>&1; rc=$?; }; '
                "exit $rc"
            )
            a_rc, batch_apply_out = await _run_checked(adb, apply_cmd, timeout=180.0)
            if batch_apply_out:
                apply_output = f"{apply_output}\n{batch_apply_out}".strip() if apply_output else batch_apply_out
            all_warnings.extend(extract_mod_app_warnings(batch_apply_out))
            if "restart the head unit" in batch_apply_out.lower():
                reboot_reasons.append("HMG-API engine requested a restart")
            if a_rc != 0:
                tail = " | ".join(ln.strip() for ln in batch_apply_out.splitlines() if ln.strip())[-240:]
                a_err = f"engine apply/apps exited {a_rc}: {tail}" if tail else f"engine apply/apps exited {a_rc}"
                if a_rc == 75:
                    a_err = f"Refused: vehicle is not in Park (exit 75). {tail}"
                stage_error = f"{stage_error}; {a_err}" if stage_error else a_err
                stage_name = "apply"
                exit_code = a_rc
            elif restart_services and (pending_restarts or has_self_mod):
                done_restarts = await _restart_mod_services(adb, pending_restarts, has_self_mod=has_self_mod)
                restarted_services.extend(done_restarts)
                for r in results:
                    if r["ok"] and not r.get("skipped") and r["package_format"] == "hmgapi":
                        prefix = f"{r['package_id']}/"
                        r["restarted_services"] = [s for s in done_restarts if s.startswith(prefix)]

        # 5. Remaining NEMESIS packages (standalone or custom preinstall.sh wrappers).
        for info in nem_items:
            res = await _install_single_nemesis_on_adb(adb, info, force=force, restart_services=restart_services)
            results.append(res)
            all_warnings.extend(res["warnings"])
            reboot_reasons.extend(res["reboot_reasons"])
            restarted_services.extend(res["restarted_services"])
            if not res["ok"] and not stage_error:
                stage_error = f"{info['id']}: {res['error']}"
                stage_name = "install"
                exit_code = res["exit_code"]

    dedup_reasons = list(dict.fromkeys(reboot_reasons))
    all_ok = all(r["ok"] for r in results) and not stage_error
    skipped_cnt = sum(1 for r in results if r.get("skipped"))
    installed_cnt = sum(1 for r in results if r.get("ok") and not r.get("skipped"))
    return {
        "ok": all_ok,
        "exit_code": 0 if all_ok else (exit_code or 1),
        "stage": "done" if all_ok else stage_name,
        "error": "" if all_ok else stage_error,
        "results": results,
        "installed_count": installed_cnt,
        "skipped_count": skipped_cnt,
        "apply_output": apply_output,
        "warnings": list(dict.fromkeys(all_warnings)),
        "reboot_recommended": bool(dedup_reasons),
        "reboot_reasons": dedup_reasons,
        "restarted_services": list(dict.fromkeys(restarted_services)),
    }


def parse_services_output(raw: str) -> list[dict[str, Any]]:
    """Parse `hmgapid services` / services.status lines (`<mod> <name> <state> <pid> <restarts>`)."""
    out: list[dict[str, Any]] = []
    text = (raw or "").lstrip("\ufeff").replace("\r", "")
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        parts = s.split()
        if len(parts) < 3:
            continue
        mod_id, name, state = parts[0], parts[1], parts[2]
        pid = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0
        restarts = int(parts[4]) if len(parts) >= 5 and parts[4].isdigit() else 0
        out.append({"mod": mod_id, "name": name, "state": state, "pid": pid, "restarts": restarts})
    return out


async def get_live_mods_and_status_over_adb(host: str, port: int) -> dict[str, Any]:
    """Fetch live HMG-API version, engine status, safe mode, journal flag, services, and state.json."""
    async with AsyncGen5wAdbClient(host, port, timeout=30.0) as adb:
        ver = (await adb.shell(f'{_HMGAPID_LOCATE}; "$H" version', timeout=15.0)).replace("\r", "").strip()
        safe_txt = (await adb.shell(f'{_HMGAPID_LOCATE}; "$H" engine safe 2>&1', timeout=20.0)).replace("\r", "").strip()
        eng_status = (
            (await adb.shell(f'{_HMGAPID_LOCATE}; "$H" engine status 2>&1', timeout=30.0)).replace("\r", "").strip()
        )
        journal_pending = await _check_journal_pending(adb)
        svc_raw = await adb.shell(f'{_HMGAPID_LOCATE}; "$H" services 2>/dev/null', timeout=15.0)
        mods_raw = await adb.shell(f'{_HMGAPID_LOCATE}; "$H" mods 2>/dev/null', timeout=15.0)
        state_raw = await adb.shell(f'cat "{_STATE_JSON_PATH}" 2>/dev/null', timeout=15.0)

    mods_enabled: dict[str, bool] = {}
    for line in mods_raw.replace("\r", "").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2:
            mods_enabled[parts[0]] = parts[1].lower() == "enabled"

    installed_mods: dict[str, Any] | None = None
    try:
        parsed = json.loads(state_raw)
        if isinstance(parsed, dict) and isinstance(parsed.get("mods"), dict):
            installed_mods = parsed
    except ValueError:
        installed_mods = None

    safe_mode = "safe mode: on" in safe_txt.lower() or "safe mode on" in eng_status.lower()
    if installed_mods and installed_mods.get("safe") is True:
        safe_mode = True

    clean_ver = ver.removeprefix("hmgapid ").strip() if ver else ""
    if installed_mods is not None and clean_ver and not installed_mods.get("hmgapi_version"):
        installed_mods["hmgapi_version"] = clean_ver

    return {
        "ok": True,
        "hmgapi_version": clean_ver,
        "safe_mode": safe_mode,
        "safe_status": safe_txt,
        "journal_pending": journal_pending,
        "engine_status": eng_status,
        "services": parse_services_output(svc_raw),
        "mods_enabled": mods_enabled,
        "installed_mods": installed_mods,
    }


async def toggle_mod_over_adb(
    host: str,
    port: int,
    mod_id: str,
    enable: bool,
    *,
    apply: bool = True,
) -> dict[str, Any]:
    """Enable or disable a mod via hmgapid and optionally apply changes."""
    mid = _validate_id(mod_id, "mod_id")
    verb = "enable" if enable else "disable"
    cmd = f'{_HMGAPID_LOCATE}; "$H" {verb} {shlex.quote(mid)} 2>&1; rc=$?'
    if apply:
        cmd += '; [ $rc -eq 0 ] && { "$H" engine apply --gear-unknown-ok 2>&1; rc=$?; }'
    cmd += "; exit $rc"
    async with AsyncGen5wAdbClient(host, port, timeout=90.0) as adb:
        rc, out = await _run_checked(adb, cmd, timeout=90.0)
    return {
        "ok": rc == 0,
        "exit_code": rc,
        "mod_id": mid,
        "enabled": bool(enable),
        "reboot_recommended": "restart the head unit" in out.lower() or "next start" in out.lower(),
        "output": out,
        "error": "" if rc == 0 else f"hmgapid {verb} failed (rc={rc})",
    }


async def control_service_over_adb(
    host: str,
    port: int,
    mod_id: str,
    service: str,
    action: str,
) -> dict[str, Any]:
    """Run hmgapid service-start / service-stop / service-restart for a validated mod & service."""
    if action not in ("start", "stop", "restart"):
        raise Gen5wAdbError(f"Unsupported service action: {action!r}")
    mid = _validate_id(mod_id, "mod_id")
    svc = _validate_id(service, "service")
    cmd = f'{_HMGAPID_LOCATE}; "$H" service-{action} {shlex.quote(mid)} {shlex.quote(svc)} 2>&1'
    async with AsyncGen5wAdbClient(host, port, timeout=30.0) as adb:
        rc, out = await _run_checked(adb, cmd, timeout=30.0)
    return {
        "ok": rc == 0,
        "exit_code": rc,
        "mod_id": mid,
        "service": svc,
        "action": action,
        "output": out,
        "error": "" if rc == 0 else f"service-{action} {mid}/{svc} failed (rc={rc})",
    }


async def engine_action_over_adb(host: str, port: int, subcmd: str) -> dict[str, Any]:
    """Run an allowlisted hmgapid engine subcommand."""
    argv = ALLOWED_ENGINE_ACTIONS.get(str(subcmd or "").strip())
    if not argv:
        raise Gen5wAdbError(f"Unsupported engine action: {subcmd!r}")
    joined = " ".join(shlex.quote(a) for a in argv)
    cmd = f'{_HMGAPID_LOCATE}; "$H" {joined} 2>&1'
    timeout = 150.0 if subcmd in ("apply", "recover") else 45.0
    async with AsyncGen5wAdbClient(host, port, timeout=timeout) as adb:
        rc, out = await _run_checked(adb, cmd, timeout=timeout)
    return {
        "ok": rc == 0,
        "exit_code": rc,
        "subcmd": subcmd,
        "reboot_recommended": "restart the head unit" in out.lower(),
        "output": out,
        "error": "" if rc == 0 else f"engine {subcmd} exited {rc}",
    }


async def reboot_headunit_over_adb(
    host: str,
    port: int,
    *,
    gear_unknown_ok: bool = False,
) -> dict[str, Any]:
    """Request a park-gated reboot (exit 75 = not in P, exit 76 = gear unknown).

    Prefers IMicomPowerService.resetForUpdate("hmgapi") (tx 21 / MICOM 0x0173, SYS_RESET_FOR_UPDATE_C)
    so the head unit performs a clean full cold reboot and bounces back up even while parked (IG=OFF);
    bare /system/bin/reboot and 0x011c leave MICOM powered off when IG=OFF. Falls back to `hmgapid reboot`
    if the MICOM binder call is unavailable.
    """
    flag = " --gear-unknown-ok" if gear_unknown_ok else ""
    allow_unknown = "1" if gear_unknown_ok else "0"
    inner = (
        f"{_HMGAPID_LOCATE}; "
        'G=$("$H" vehicle gear.park 2>/dev/null); '
        'case "$G" in '
        '"gear.park 0"*) echo "not restarting: the car is not in P"; exit 75 ;; '
        '"gear.park 1"*) ;; '
        f'*) if [ "{allow_unknown}" != 1 ]; then echo "not restarting: gear state unreadable"; exit 76; fi ;; '
        "esac; "
        'R=$(service call com.hkmc.micom.power 21 s16 hmgapi 2>&1); '
        'case "$R" in '
        '*"Parcel(00000000"*) echo "$R"; echo "REBOOT_VIA=micom_reset_for_update"; exit 0 ;; '
        "esac; "
        'echo "$R"; '
        f'"$H" reboot{flag} 2>&1'
    )
    cmd = _wrap_root_sh(inner)
    async with AsyncGen5wAdbClient(host, port, timeout=20.0) as adb:
        try:
            rc, out = await _run_checked(adb, cmd, timeout=15.0)
        except (
            asyncio.TimeoutError,
            TimeoutError,
            asyncio.IncompleteReadError,
            ConnectionResetError,
            BrokenPipeError,
            OSError,
            Gen5wAdbError,
        ):
            # Head unit commonly drops Wi-Fi/TCP silently (without FIN/RST) right after accepting reboot.
            return {
                "ok": True,
                "exit_code": 0,
                "output": "Reboot command sent (head unit dropped ADB connection while restarting; allow ~60–90 s to reconnect).",
            }
    if rc == 75:
        return {
            "ok": False,
            "exit_code": 75,
            "not_in_park": True,
            "error": out or "Refused: vehicle is not in Park (exit 75).",
            "output": out,
        }
    if rc == 76:
        return {
            "ok": False,
            "exit_code": 76,
            "gear_unknown": True,
            "error": out or "Refused: gear state is unreadable (exit 76). Confirm the car is in Park to retry.",
            "output": out,
        }
    if "REBOOT_VIA=micom_reset_for_update" in out:
        return {
            "ok": True,
            "exit_code": 0,
            "output": "Clean MICOM update-reboot triggered (0x0173). Full reboot takes ~60–90 s; Home Wi-Fi and ADB will reconnect automatically.",
        }
    low = out.lower()
    if rc == 0 or ("restarting" in low and "not restarting" not in low):
        return {"ok": True, "exit_code": 0, "output": out or "Restarting head unit."}
    return {
        "ok": False,
        "exit_code": rc,
        "error": out or f"Reboot command failed (rc={rc})",
        "output": out,
    }


async def pull_car_report_over_adb(host: str, port: int) -> dict[str, Any]:
    """Generate and retrieve an HMG-API Car Report (.json and optional companion .md) over Wireless ADB."""
    async with AsyncGen5wAdbClient(host, port, timeout=45.0) as adb:
        out = await adb.shell(
            f"{_HMGAPID_LOCATE}; "
            '"$H" engine report >/dev/null 2>&1 || true; '
            'for f in /data/hmgapi/public/reports/car-report-*.json; do [ -f "$f" ] && echo "$f"; done',
            timeout=45.0,
        )
        matches = sorted(
            ln.strip()
            for ln in out.replace("\r", "").splitlines()
            if ln.strip().startswith("/data/hmgapi/public/reports/")
        )
        latest = matches[-1] if matches else ""
        if not latest.startswith("/data/hmgapi/public/reports/"):
            raise Gen5wAdbError("No HMG-API car report generated on head unit")
        raw = await adb.pull_bytes(latest)
        md_text = ""
        md_filename = ""
        md_path = latest[:-5] + ".md" if latest.endswith(".json") else ""
        if md_path:
            try:
                has_md = (await adb.shell(f'[ -f {shlex.quote(md_path)} ] && echo YES', timeout=10.0)).strip()
                if "YES" in has_md:
                    md_bytes = await adb.pull_bytes(md_path)
                    md_text = md_bytes.decode("utf-8", errors="replace")
                    md_filename = md_path.rsplit("/", 1)[-1]
            except Exception:
                pass
        return {
            "ok": True,
            "filename": latest.rsplit("/", 1)[-1],
            "report": json.loads(raw.decode("utf-8", errors="replace")),
            "markdown": md_text,
            "md_filename": md_filename,
        }


async def pull_live_logcat_over_adb(host: str, port: int, lines: int = 400) -> str:
    """Pull recent system logcat lines directly over Wireless ADB."""
    capped = max(50, min(5000, int(lines)))
    async with AsyncGen5wAdbClient(host, port, timeout=20.0) as adb:
        return await adb.shell(f"/system/bin/logcat -d -v time -t {capped}", timeout=20.0)


async def pull_persistent_log_over_adb(
    host: str,
    port: int,
    source: str,
    lines: int = 500,
    *,
    mod_id: str = "",
    service: str = "",
) -> dict[str, Any]:
    """Pull logcat, an HMG-API persistent keeper log, or a specific mod service log over ADB."""
    src = str(source or "logcat").strip().lower()
    capped = max(50, min(5000, int(lines or 500)))
    label = src

    if src == "logcat":
        cmd = f"/system/bin/logcat -d -v threadtime -t {capped}"
        label = "logcat"
    elif src == "hmgapid":
        cmd = f'{_HMGAPID_LOCATE}; "$H" log 2>&1'
        label = "hmgapi-log"
    elif src in ("wifi", "vehicle", "net"):
        cmd = f'{_HMGAPID_LOCATE}; "$H" service-log hmgapi {src} 2>&1'
        label = f"hmgapi-{src}"
    elif src == "micom":
        cmd = f'{_HMGAPID_LOCATE}; "$H" micom-log 2>&1'
        label = "hmgapi-micom"
    elif src == "services":
        cmd = f'{_HMGAPID_LOCATE}; "$H" services 2>&1'
        label = "services-status"
    elif src == "mod_service":
        mid = _validate_id(mod_id, "mod_id")
        svc = _validate_id(service, "service")
        cmd = f'{_HMGAPID_LOCATE}; "$H" service-log {shlex.quote(mid)} {shlex.quote(svc)} 2>&1'
        label = f"{mid}-{svc}"
    elif src == "hmgapid_daemon":
        cmd = _wrap_root_sh("cat /data/hmgapi/hmgapid.log 2>/dev/null")
        label = "hmgapid-daemon"
    elif src == "nemesis":
        cmd = _wrap_root_sh("cat /data/nemesis/nemesis.log 2>/dev/null")
        label = "nemesis"
    else:
        raise Gen5wAdbError(f"Unsupported log source: {source!r}")

    async with AsyncGen5wAdbClient(host, port, timeout=25.0) as adb:
        text = (await adb.shell(cmd, timeout=25.0)).replace("\r", "")

    if src != "services":
        all_lines = text.splitlines()
        if len(all_lines) > capped:
            text = f"... [showing last {capped} of {len(all_lines)} lines] ...\n" + "\n".join(all_lines[-capped:])
    return {"ok": True, "source": src, "label": label, "text": text, "line_count": len(text.splitlines())}


def is_allowed_screenshot_path(remote_path: str) -> bool:
    """Return True strictly when remote_path is a normalized .png inside an allowlisted screenshot folder."""
    if not remote_path or "\x00" in remote_path or "\n" in remote_path or "\r" in remote_path:
        return False
    norm = posixpath.normpath(remote_path)
    if norm != remote_path or not norm.lower().endswith(".png"):
        return False
    base = posixpath.basename(norm)
    if base.startswith("."):
        return False
    for root in SCREENSHOT_ROOTS:
        if norm.startswith(root + "/") and "/" not in norm[len(root) + 1 :]:
            return True
    return False


async def list_screenshots_over_adb(host: str, port: int) -> list[dict[str, Any]]:
    """List Synesthesia & FitcamX PNG screenshots currently present on the head unit (RAM tmpfs or USB)."""
    roots_q = " ".join(shlex.quote(r) for r in SCREENSHOT_ROOTS)
    inner = (
        f"for d in {roots_q}; do "
        '[ -d "$d" ] || continue; '
        'for f in "$d"/*.png "$d"/*.PNG; do '
        '[ -f "$f" ] || continue; '
        'set -- $(ls -l "$f" 2>/dev/null); SZ=""; '
        'case "$5" in *-*) case "$4" in \'\'|*[!0-9]*) ;; *) SZ=$4 ;; esac ;; '
        '*) case "$5" in \'\'|*[!0-9]*) ;; *) SZ=$5 ;; esac ;; esac; '
        'echo "${SZ:-0}\t$f"; '
        "done; done"
    )
    async with AsyncGen5wAdbClient(host, port, timeout=20.0) as adb:
        raw = await adb.shell(_wrap_root_sh(inner), timeout=20.0)
    shots: list[dict[str, Any]] = []
    for line in raw.replace("\r", "").splitlines():
        if "\t" not in line:
            continue
        sz_str, path = line.split("\t", 1)
        path = path.strip()
        if not is_allowed_screenshot_path(path):
            continue
        size = int(sz_str.strip()) if sz_str.strip().isdigit() else 0
        folder = posixpath.basename(posixpath.dirname(path))
        shots.append({"path": path, "filename": posixpath.basename(path), "folder": folder, "size_bytes": size})
    shots.sort(key=lambda s: s["filename"], reverse=True)
    return shots


async def pull_screenshot_over_adb(host: str, port: int, remote_path: str) -> bytes:
    """Pull a single allowlisted screenshot PNG over Wireless ADB."""
    if not is_allowed_screenshot_path(remote_path):
        raise Gen5wAdbError("Screenshot path is not in an allowlisted directory")
    async with AsyncGen5wAdbClient(host, port, timeout=45.0) as adb:
        data = await adb.pull_bytes(remote_path)
    if not data:
        raise Gen5wAdbError(f"Screenshot {remote_path} is empty")
    return data


def _build_kitkat_tail_cat(path: str, max_bytes: int = 262_144) -> str:
    """Return a KitKat-safe shell snippet that reads the tail (last max_bytes) of path.

    Android 4.4.2 KitKat toolbox lacks tail/head/stat/wc/printf, so we parse file
    size from ls -l and use dd bs=1024 skip=... when larger than max_bytes.
    """
    qp = shlex.quote(path)
    limit = max(4096, int(max_bytes))
    return (
        f'P={qp}; [ -f "$P" ] || exit 0; '
        'set -- $(ls -l "$P" 2>/dev/null); SZ=""; '
        'case "$5" in *-*) case "$4" in \'\'|*[!0-9]*) ;; *) SZ=$4 ;; esac ;; '
        '*) case "$5" in \'\'|*[!0-9]*) ;; *) SZ=$5 ;; esac ;; esac; '
        f'if [ -n "$SZ" ] && [ "$SZ" -gt {limit} ]; then '
        f'SKIP=$(( (SZ - {limit}) / 1024 )); '
        f'echo "... [truncated on-device from ${{SZ}} bytes to last ~{limit} bytes] ..."; '
        'dd if="$P" bs=1024 skip="$SKIP" 2>/dev/null; '
        'else cat "$P" 2>/dev/null; fi'
    )


def _diagnostic_log_specs() -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Return (file_specs, cmd_specs) for live head-unit ADB diagnostic capture."""
    file_specs: list[tuple[str, str]] = [
        ("installed.txt", "/data/hmgapi/installed.txt"),
        ("services.status", "/data/hmgapi/state/services.status"),
        ("keepawake.json", "/data/hmgapi/public/keepawake.json"),
        ("openlink-keepawake.json", "/data/hmgapi/public/openlink-keepawake.json"),
        ("install.log", "/data/hmgapi/install.log"),
        ("hmgapi_wifi.log", "/data/hmgapi/logs/hmgapi/wifi.log"),
        ("hmgapi_vehicle.log", "/data/hmgapi/logs/hmgapi/vehicle.log"),
        ("hmgapi_log.log", "/data/hmgapi/logs/hmgapi/log.log"),
        ("eq_engine_boot.log", "/data/hmgapi/logs/eq-engine/boot.log"),
        ("eq_engine_output.txt", "/data/eqengine/state/output"),
        ("eq_engine_output.log", "/data/eqengine/state/output.log"),
        ("eq_engine_output.prev.log", "/data/eqengine/state/output.prev.log"),
        ("eq_engine_resampler.log", "/dev/eqengine/resampler.log"),
        ("synesthesiad.log", "/data/hmgapi/logs/synesthesia/synesthesiad.log"),
        ("comfort_welcome.log", "/data/hmgapi/logs/hmgapi-comfort/welcome.log"),
        ("ble_battery_latest.json", "/data/data/dev.lemoyne.blebattery/files/handoff/latest.json"),
        ("ble_battery_sync.log", "/data/data/dev.lemoyne.blebattery/files/handoff/sync.log"),
        ("bvm02_latest.json", "/data/data/bvm02.app/files/handoff/latest.json"),
        ("bvm02_sync.log", "/data/data/bvm02.app/files/handoff/sync.log"),
        (
            "live_events.ndjson",
            f"/data/hmgapi/mods-data/{MOD_ID}/telemetry/telemetry-live/events.ndjson",
        ),
        ("manager_update.log", "/data/nemesis/logs/manager/update.log"),
        ("manager_network.log", "/data/nemesis/logs/manager/network.log"),
        ("nemesis.log", "/data/nemesis/nemesis.log"),
    ]
    cmd_specs: list[tuple[str, str]] = [
        ("nemesis_info.txt", "[ -x /system/xbin/nemesis ] && (nemesis version; nemesis pkg-list) || true"),
        ("ps.txt", "ps"),
        ("logcat_main.txt", "/system/bin/logcat -d -v threadtime -t 3000"),
    ]
    return file_specs, cmd_specs


def _build_kitkat_gzip_diag_cmd(
    remote_prefix: str,
    marker: str,
    file_specs: list[tuple[str, str]],
    cmd_specs: list[tuple[str, str]],
    tail_limit: int = 262_144,
    chunk_bytes: int = 16_384,
) -> str:
    """Build a compact KitKat-safe root shell script that stages all logs into chunked gzip parts.

    Stays well under KitKat adbd's 4096-byte CMD_OPEN MAX_PAYLOAD limit so all ~22 logs
    can be compressed locally on the head unit (~10-15x smaller) and split into small
    resumable 16 KB chunks transferred via ADB SYNC RECV (surviving lossy -72 dBm Wi-Fi
    where monolithic transfers stall and lose all progress).
    """
    limit = max(4096, int(tail_limit))
    cbytes = max(4096, int(chunk_bytes))
    qp = shlex.quote(remote_prefix)
    qm = shlex.quote(marker)
    lines: list[str] = [
        'G=/system/bin/gzip; [ -x "$G" ] || { echo NO_GZIP; exit 0; };',
        f"B={qp}; R=\"$B.gz\"; M={qm}; L={limit}; rm -f \"$R\" \"$B\".*;",
        (
            'sz(){ set -- $(ls -l "$1" 2>/dev/null); S=""; '
            'case "$5" in *-*) case "$4" in \'\'|*[!0-9]*) ;; *) S=$4 ;; esac ;; '
            '*) case "$5" in \'\'|*[!0-9]*) ;; *) S=$5 ;; esac ;; esac; echo "$S"; };'
        ),
        (
            'f(){ echo ""; echo "$M:$1"; P="$2"; [ -f "$P" ] || return 0; '
            'SZ=$(sz "$P"); '
            'if [ -n "$SZ" ] && [ "$SZ" -gt "$L" ]; then '
            'SKIP=$(( (SZ - L) / 1024 )); '
            'echo "... [truncated on-device from ${SZ} bytes to last ~${L} bytes] ..."; '
            'dd if="$P" bs=1024 skip="$SKIP" 2>/dev/null; '
            'else cat "$P" 2>/dev/null; fi; };'
        ),
        "(",
    ]
    for name, path in file_specs:
        lines.append(f"f {shlex.quote(name)} {shlex.quote(path)};")
    for name, cmd in cmd_specs:
        lines.append(f'echo ""; echo "$M:"{shlex.quote(name)}; ({cmd}) 2>/dev/null;')
    lines.append('echo ""; echo "$M:__END__";')
    lines.append(
        f') | "$G" -c > "$R" || exit 1; '
        f'i=0; while :; do C="$B.$i"; dd if="$R" of="$C" bs={cbytes} skip=$i count=1 2>/dev/null; '
        'CS=$(sz "$C"); if [ -z "$CS" ] || [ "$CS" -eq 0 ]; then rm -f "$C"; break; fi; '
        'chmod 644 "$C"; echo "CHUNK:$i:$CS"; i=$((i+1)); done; rm -f "$R"; echo "OK"'
    )
    return " ".join(lines)


def _parse_diag_bundle_stream(
    raw_bytes: bytes,
    marker: str,
    *,
    max_file_bytes: int = 1_500_000,
) -> dict[str, bytes]:
    """Split a decompressed marker-delimited diagnostic stream into per-file byte payloads."""
    out: dict[str, bytes] = {}
    prefix = f"{marker}:".encode("ascii")
    # Split lines while preserving exact line endings inside file bodies.
    cur_name: str | None = None
    chunks: list[bytes] = []

    def _flush() -> None:
        if not cur_name or cur_name == "__END__":
            return
        body = b"".join(chunks)
        # Strip the single leading/trailing separator newline injected by the shell wrapper.
        if body.endswith(b"\r\n"):
            body = body[:-2]
        elif body.endswith(b"\n"):
            body = body[:-1]
        if not body or not body.strip():
            return
        if len(body) > max_file_bytes:
            body = b"... [truncated to tail] ...\n" + body[-max_file_bytes:]
        out[cur_name] = body

    for line in raw_bytes.splitlines(keepends=True):
        stripped = line.rstrip(b"\r\n")
        if stripped.startswith(prefix):
            _flush()
            cur_name = stripped[len(prefix) :].decode("utf-8", errors="replace").strip()
            chunks = []
        elif cur_name is not None:
            chunks.append(line)
    _flush()
    return out


async def pull_diagnostic_logs_over_adb(
    host: str,
    port: int,
    *,
    max_file_bytes: int = 1_500_000,
    on_device_tail_bytes: int = 262_144,
    skipped_out: list[str] | None = None,
) -> dict[str, bytes]:
    """Pull live HMG-API, mod, NEMESIS, and logcat diagnostic files over Wireless ADB.

    Fast path: stages and gzips all files locally on the head unit via /system/bin/gzip
    and transfers a single compressed blob over ADB SYNC RECV (~10-15x less Wi-Fi traffic
    than 22 uncompressed 4 KB stop-and-wait shell streams). Automatically falls back to
    per-file streaming with strict wall-clock timeouts if gzip/SYNC is unavailable.
    """
    tail_limit = max(4096, min(int(max_file_bytes), int(on_device_tail_bytes)))
    file_specs, cmd_specs = _diagnostic_log_specs()

    def _root_file(path: str) -> str:
        return _wrap_root_sh(_build_kitkat_tail_cat(path, tail_limit))

    # Order tiny fast snapshots first and potentially large logs last (for fallback path).
    fast_names = {"installed.txt", "services.status", "keepawake.json", "openlink-keepawake.json"}
    commands: list[tuple[str, str]] = [
        (name, _root_file(path)) for name, path in file_specs if name in fast_names
    ]
    commands.extend(cmd for cmd in cmd_specs if cmd[0] != "logcat_main.txt")
    commands.extend(
        (name, _root_file(path)) for name, path in file_specs if name not in fast_names
    )
    commands.extend(cmd for cmd in cmd_specs if cmd[0] == "logcat_main.txt")

    out: dict[str, bytes] = {}
    adb: AsyncGen5wAdbClient | None = AsyncGen5wAdbClient(host, port, timeout=20.0)
    await adb.__aenter__()
    try:
        # Fast path: single-pass on-device gzip + resumable 16 KB ADB SYNC RECV chunks.
        if hasattr(adb, "pull_bytes"):
            nonce = secrets.token_hex(6)
            marker = f"__GEN5W_DIAG_{nonce}__"
            remote_prefix = f"/data/local/tmp/gen5w_diag_{nonce}"
            stage_cmd = _wrap_root_sh(
                _build_kitkat_gzip_diag_cmd(remote_prefix, marker, file_specs, cmd_specs, tail_limit=tail_limit)
            )
            stage_attempted = False
            try:
                stage_attempted = True
                stage_resp = (await adb.shell(stage_cmd, timeout=30.0)).replace("\r", "").strip()
                resp_lines = [ln.strip() for ln in stage_resp.splitlines() if ln.strip()]
                chunks: list[tuple[int, int]] = []
                for ln in resp_lines:
                    if ln.startswith("CHUNK:"):
                        parts = ln.split(":")
                        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
                            chunks.append((int(parts[1]), int(parts[2])))
                if resp_lines and resp_lines[-1] == "OK" and chunks:
                    gz_buf = bytearray()
                    all_ok = True
                    for idx, expected_sz in chunks:
                        part_path = f"{remote_prefix}.{idx}"
                        part_data: bytes | None = None
                        for _attempt in range(4):
                            if adb is None:
                                adb = AsyncGen5wAdbClient(host, port, timeout=15.0)
                                await adb.__aenter__()
                            try:
                                data = await adb.pull_bytes(part_path, timeout=12.0, idle_timeout=8.0)
                                if len(data) == expected_sz:
                                    part_data = data
                                    break
                            except Exception:
                                try:
                                    await adb.__aexit__(None, None, None)
                                except Exception:
                                    pass
                                adb = None
                        if part_data is None:
                            all_ok = False
                            break
                        gz_buf.extend(part_data)
                    if all_ok and gz_buf:
                        decompressed = gzip.decompress(bytes(gz_buf))
                        parsed = _parse_diag_bundle_stream(
                            decompressed,
                            marker,
                            max_file_bytes=max_file_bytes,
                        )
                        if parsed:
                            return parsed
            except Exception:
                try:
                    if adb is not None:
                        await adb.__aexit__(None, None, None)
                except Exception:
                    pass
                adb = None
            finally:
                if stage_attempted:
                    if adb is None:
                        try:
                            adb = AsyncGen5wAdbClient(host, port, timeout=15.0)
                            await adb.__aenter__()
                        except Exception:
                            adb = None
                    if adb is not None:
                        try:
                            await adb.shell(
                                _wrap_root_sh(f"rm -f {shlex.quote(remote_prefix)}.*"),
                                timeout=8.0,
                            )
                        except Exception:
                            pass
            if adb is None:
                adb = AsyncGen5wAdbClient(host, port, timeout=20.0)
                try:
                    await adb.__aenter__()
                except Exception:
                    adb = None
                    return out

        # Fallback path: per-file streaming with wall-clock timeout and socket recovery.
        for name, cmd in commands:
            try:
                text = await adb.shell(cmd, timeout=20.0)
            except Exception:
                if skipped_out is not None:
                    skipped_out.append(name)
                # Never reuse a socket after a mid-stream timeout or framing error.
                try:
                    await adb.__aexit__(None, None, None)
                except Exception:
                    pass
                adb = AsyncGen5wAdbClient(host, port, timeout=20.0)
                try:
                    await adb.__aenter__()
                except Exception:
                    adb = None
                    break
                continue
            if not text or not text.strip():
                continue
            raw = text.encode("utf-8", errors="replace")
            if len(raw) > max_file_bytes:
                raw = b"... [truncated to tail] ...\n" + raw[-max_file_bytes:]
            out[name] = raw
    finally:
        if adb is not None:
            try:
                await adb.__aexit__(None, None, None)
            except Exception:
                pass
    return out


def _pick_preferred_release_asset(assets: list[dict[str, Any]], repo: str) -> dict[str, str]:
    """Select the most direct installable .zip asset from a GitHub Release."""
    repo_slug = repo.split("/", 1)[-1].lower()
    zips = [a for a in assets if str(a.get("name") or "").lower().endswith(".zip")]
    for predicate in (
        lambda n: n.endswith(".hmgapi.zip"),
        lambda n: n.endswith("-nemesis-package.zip"),
        lambda n: n.startswith(f"{repo_slug}-v") and "usb" not in n and "nemesis" not in n and "sdk" not in n,
        lambda n: "usb" not in n and "sdk" not in n and "store" not in n,
    ):
        for asset in zips:
            name = str(asset.get("name") or "")
            if predicate(name.lower()):
                return {"name": name, "url": str(asset.get("browser_download_url") or "")}
    return {"name": "", "url": ""}


def _format_release_record(data: dict[str, Any], repo: str) -> dict[str, Any]:
    tag = str(data.get("tag_name") or "").lstrip("v")
    raw_assets = [a for a in (data.get("assets") or []) if isinstance(a, dict)]
    picked = _pick_preferred_release_asset(raw_assets, repo)
    zip_assets = [
        {
            "name": str(a.get("name") or ""),
            "url": str(a.get("browser_download_url") or ""),
            "size": int(a.get("size") or 0),
        }
        for a in raw_assets
        if str(a.get("name") or "").lower().endswith(".zip")
    ]
    return {
        "version": tag,
        "tag_name": str(data.get("tag_name") or ""),
        "name": str(data.get("name") or data.get("tag_name") or ""),
        "prerelease": bool(data.get("prerelease", False)),
        "published_at": str(data.get("published_at") or ""),
        "html_url": str(data.get("html_url") or ""),
        "asset_name": picked["name"],
        "asset_url": picked["url"],
        "assets": zip_assets,
        "body": str(data.get("body") or ""),
    }


def fetch_github_releases_sync(
    repo: str = GITHUB_REPO,
    *,
    include_prereleases: bool = False,
    limit: int = 10,
    token: str = "",
) -> list[dict[str, Any]]:
    """Fetch recent GitHub Releases (optionally including pre-releases, excluding drafts) in an executor."""
    clean_repo = str(repo or GITHUB_REPO).strip()
    if not _VALID_REPO_RE.match(clean_repo):
        raise ValueError(f"Invalid GitHub repository: {repo!r}")
    per_page = max(1, min(25, int(limit)))
    url = f"https://api.github.com/repos/{clean_repo}/releases?per_page={per_page}"
    headers = {"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=12) as resp:
        items = json.loads(resp.read().decode("utf-8"))
    if not isinstance(items, list):
        return []
    out: list[dict[str, Any]] = []
    for data in items:
        if not isinstance(data, dict) or data.get("draft"):
            continue
        if not include_prereleases and data.get("prerelease"):
            continue
        out.append(_format_release_record(data, clean_repo))
    return out


def fetch_latest_github_release_sync(
    repo: str = GITHUB_REPO,
    *,
    include_prereleases: bool = False,
    token: str = "",
) -> dict[str, Any] | None:
    """Fetch latest GitHub Release metadata & signed .hmgapi.zip asset URL (runs in executor)."""
    clean_repo = str(repo or GITHUB_REPO).strip()
    if not _VALID_REPO_RE.match(clean_repo):
        return None
    try:
        if include_prereleases:
            releases = fetch_github_releases_sync(clean_repo, include_prereleases=True, limit=10, token=token)
            return releases[0] if releases else None
        url = f"https://api.github.com/repos/{clean_repo}/releases/latest"
        headers = {"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return _format_release_record(data, clean_repo) if isinstance(data, dict) else None
    except Exception:
        return None


def download_url_bytes_sync(url: str, *, max_bytes: int = MAX_MOD_UPLOAD_BYTES, timeout: float = 60.0) -> bytes:
    """Download a signed mod .zip asset in a background executor thread with a strict size cap."""
    parsed = urllib.parse.urlparse(str(url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Download URL must start with http:// or https://")
    req = urllib.request.Request(parsed.geturl(), headers={"User-Agent": USER_AGENT})
    buf = bytearray()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise ValueError(f"Download exceeds maximum allowed size ({max_bytes // (1024 * 1024)} MiB)")
    return bytes(buf)
