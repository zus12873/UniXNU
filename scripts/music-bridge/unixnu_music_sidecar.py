#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Local Widevine L3 playback sidecar for stock macOS Music.app.

Listens on 127.0.0.1 with a 0600 random token, drives Google Chrome (--headless=new)
via DevTools Protocol WebSocket against MusicKit JS on beta.music.apple.com, and
falls back once to a visible login window when the profile is not yet authorized.
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import struct
import sys
import threading
import time
import urllib.parse
import urllib.request

DEFAULT_PORT = 29741
DEFAULT_URL = "https://beta.music.apple.com/"
CHROME_BIN_DEFAULT = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
IDLE_REAP_SECONDS = 1200.0
MAX_BODY_BYTES = 16384
LOG_MAX_BYTES = 512 * 1024
_STOREFRONT_RE = re.compile(r"^[a-z]{2}$")
# Failures of the DevTools transport itself (as opposed to a JS exception, reported as RuntimeError).
# socket.timeout is listed separately: on Python 3.9 it is an OSError but not a TimeoutError.
_CDP_TRANSPORT_ERRORS = (socket.timeout, TimeoutError, ConnectionError, OSError, struct.error, ValueError)
# Environment passed to Chrome. The sidecar may have been started from inside Music.app, whose
# environment carries LaunchServices / XPC identity (__CFBundleIdentifier, XPC_SERVICE_NAME, ...)
# that Chrome must not inherit.
_CHILD_ENV_KEEP = (
    "HOME", "USER", "LOGNAME", "SHELL", "PATH", "TMPDIR",
    "LANG", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "__CF_USER_TEXT_ENCODING",
)

_LIBC = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
_LIBC.sysctl.argtypes = [
    ctypes.POINTER(ctypes.c_int),
    ctypes.c_uint,
    ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_size_t),
    ctypes.c_void_p,
    ctypes.c_size_t,
]
_LIBC.sysctl.restype = ctypes.c_int
_CTL_KERN = 1
_KERN_PROCARGS2 = 49


def _ensure_standard_fds() -> None:
    """Guarantee fds 0, 1, 2 are open on /dev/null so socket/file opens never take fd 0..2."""
    for target_fd, flags in ((0, os.O_RDONLY), (1, os.O_WRONLY), (2, os.O_WRONLY)):
        try:
            os.fstat(target_fd)
        except OSError:
            fd = os.open("/dev/null", flags)
            if fd != target_fd:
                try:
                    os.dup2(fd, target_fd)
                finally:
                    os.close(fd)


def _read_pid_cmdline(pid: int) -> str:
    """Read a same-UID process's argv via sysctl KERN_PROCARGS2 without spawning ps or pipes."""
    if pid <= 1:
        return ""
    mib = (ctypes.c_int * 3)(_CTL_KERN, _KERN_PROCARGS2, int(pid))
    size = ctypes.c_size_t(0)
    if _LIBC.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0 or size.value < 4:
        return ""
    cap = min(size.value + 4096, 262144)
    size = ctypes.c_size_t(cap)
    buf = ctypes.create_string_buffer(cap)
    if _LIBC.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0 or size.value < 4:
        return ""
    raw = buf.raw[: size.value]
    argc = struct.unpack_from("<i", raw, 0)[0]
    if argc <= 0 or argc > 4096:
        return ""
    end_exec = raw.find(b"\x00", 4)
    if end_exec < 0:
        return ""
    pos = end_exec + 1
    while pos < len(raw) and raw[pos] == 0:
        pos += 1
    parts: list[str] = []
    for _ in range(argc):
        if pos >= len(raw):
            break
        nul = raw.find(b"\x00", pos)
        if nul < 0:
            parts.append(raw[pos:].decode("utf-8", errors="replace"))
            break
        parts.append(raw[pos:nul].decode("utf-8", errors="replace"))
        pos = nul + 1
    return " ".join(parts)


def pick_playback_time(mk_time, media_time) -> float:
    """Playhead in seconds: the media element clock when it agrees with MusicKit's whole-second clock."""
    try:
        mk = float(mk_time or 0.0)
    except (TypeError, ValueError):
        mk = 0.0
    if not math.isfinite(mk):
        mk = 0.0
    if isinstance(media_time, (int, float)) and math.isfinite(media_time) and abs(media_time - mk) <= 1.5:
        return float(media_time)
    return mk


def _child_env(base: dict | None = None) -> dict:
    """Allow-listed environment for spawned helpers, without LaunchServices/XPC/dyld identity."""
    src = os.environ if base is None else base
    env = {k: v for k, v in src.items() if k in _CHILD_ENV_KEEP}
    env.setdefault("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    return env


class _SpawnedProcess:
    """Pipe-free child process handle backed directly by os.posix_spawn and waitpid."""

    def __init__(self, args: list[str]):
        _ensure_standard_fds()
        file_actions = [
            (os.POSIX_SPAWN_OPEN, 0, "/dev/null", os.O_RDONLY, 0),
            (os.POSIX_SPAWN_OPEN, 1, "/dev/null", os.O_WRONLY, 0),
            (os.POSIX_SPAWN_OPEN, 2, "/dev/null", os.O_WRONLY, 0),
        ]
        self.pid = os.posix_spawn(args[0], args, _child_env(), file_actions=file_actions)
        self._returncode: int | None = None

    def poll(self) -> int | None:
        if self._returncode is not None:
            return self._returncode
        try:
            wpid, status = os.waitpid(self.pid, os.WNOHANG)
        except ChildProcessError:
            self._returncode = 0
            return 0
        if wpid == 0:
            return None
        self._returncode = os.waitstatus_to_exitcode(status)
        return self._returncode

    def terminate(self) -> None:
        if self.poll() is None:
            try:
                os.kill(self.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    def kill(self) -> None:
        if self.poll() is None:
            try:
                os.kill(self.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def wait(self, timeout: float = 4.0) -> int:
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            rc = self.poll()
            if rc is not None:
                return rc
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Process {self.pid} did not exit within {timeout}s")
            time.sleep(0.05)


def _parse_client_pid(value) -> int | None:
    """Parse an optional positive client PID (> 1); returns None if absent or invalid."""
    if value is None or isinstance(value, bool):
        return None
    try:
        pid = int(value)
    except (TypeError, ValueError):
        return None
    return pid if pid > 1 else None


def _pid_alive(pid: int) -> bool:
    """Return True if process `pid` exists (ESRCH -> False, EPERM -> True)."""
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return False


def _atomic_write_secret(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp), str(path))
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def seed_profile_from_webapp(sidecar_profile: Path, webapp_profile: Path) -> bool:
    """Seed sidecar Chrome profile once from existing AppleMusicWebApp profile if available."""
    marker = sidecar_profile / ".seeded_from_webapp"
    if marker.exists() or not (webapp_profile / "Default").is_dir():
        return False
    sidecar_profile.mkdir(parents=True, exist_ok=True)
    os.chmod(sidecar_profile, 0o700)
    (sidecar_profile / "Default").mkdir(parents=True, exist_ok=True)

    local_state = webapp_profile / "Local State"
    if local_state.is_file():
        try:
            shutil.copy2(local_state, sidecar_profile / "Local State")
        except (OSError, shutil.Error):
            pass

    for rel in ("Cookies", "Cookies-journal", "Preferences", "Local Storage", "IndexedDB", "Session Storage"):
        src = webapp_profile / "Default" / rel
        dst = sidecar_profile / "Default" / rel
        try:
            if src.is_file():
                shutil.copy2(src, dst)
            elif src.is_dir():
                if dst.exists():
                    shutil.rmtree(dst, ignore_errors=True)
                shutil.copytree(
                    src,
                    dst,
                    ignore=shutil.ignore_patterns("LOCK", "*.lock", "Singleton*"),
                    dirs_exist_ok=True,
                )
        except (OSError, shutil.Error):
            pass
    marker.write_text("1\n", encoding="utf-8")
    return True


class CDPWebSocket:
    """Minimal RFC 6455 WebSocket client over loopback for Chrome DevTools Protocol."""

    def __init__(self, ws_url: str, timeout: float = 5.0):
        if not ws_url.startswith("ws://"):
            raise ValueError(f"Unsupported WebSocket URL: {ws_url}")
        rest = ws_url[len("ws://") :]
        host_port, _, path = rest.partition("/")
        host, _, port_s = host_port.partition(":")
        port = int(port_s) if port_s else 80
        if host not in ("127.0.0.1", "localhost"):
            raise ValueError(f"Refusing non-loopback CDP endpoint: {host}")
        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._lock = threading.Lock()
        self._next_id = 1
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET /{path} HTTP/1.1\r\n"
            f"Host: {host_port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(req.encode("ascii"))
        header = b""
        while b"\r\n\r\n" not in header:
            chunk = self._sock.recv(4096)
            if not chunk:
                self.close()
                raise ConnectionError("CDP handshake closed prematurely")
            header += chunk
            if len(header) > 32768:
                self.close()
                raise ConnectionError("CDP handshake header overflow")
        status_line = header.split(b"\r\n", 1)[0]
        if b" 101 " not in status_line:
            self.close()
            raise ConnectionError(f"CDP WebSocket upgrade failed: {status_line.decode('latin1', 'replace')}")
        self._rx_buf = header.split(b"\r\n\r\n", 1)[1]

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass

    def _read_exact(self, length: int) -> bytes:
        while len(self._rx_buf) < length:
            chunk = self._sock.recv(max(4096, length - len(self._rx_buf)))
            if not chunk:
                raise ConnectionError("CDP WebSocket EOF")
            self._rx_buf += chunk
        out = self._rx_buf[:length]
        self._rx_buf = self._rx_buf[length:]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        header = bytearray([0x80 | (opcode & 0x0F)])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_message(self) -> str:
        fragments: list[bytes] = []
        total_len = 0
        while True:
            b0, b1 = self._read_exact(2)
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            if length > (16 << 20):
                raise ConnectionError("CDP frame too large")
            mask = self._read_exact(4) if masked else b""
            data = self._read_exact(length)
            if masked:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
            if opcode == 0x8:  # Close
                raise ConnectionError("CDP WebSocket closed by peer")
            if opcode == 0x9:  # Ping -> reply Pong
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode in (0x0, 0x1, 0x2):
                total_len += len(data)
                if total_len > (16 << 20):
                    raise ConnectionError("CDP message too large")
                fragments.append(data)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")

    def call(self, method: str, params: dict | None = None, timeout: float = 8.0) -> dict:
        with self._lock:
            msg_id = self._next_id
            self._next_id += 1
            req = {"id": msg_id, "method": method, "params": params or {}}
            deadline = time.monotonic() + timeout
            try:
                self._sock.settimeout(max(0.05, timeout))
                self._send_frame(0x1, json.dumps(req).encode("utf-8"))
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(f"CDP call timed out: {method}")
                    self._sock.settimeout(max(0.05, remaining))
                    raw = self._recv_message()
                    msg = json.loads(raw)
                    if msg.get("id") == msg_id:
                        if "error" in msg:
                            raise RuntimeError(f"CDP error in {method}: {msg['error']}")
                        return msg.get("result", {})
            except (OSError, TimeoutError, ConnectionError, struct.error, json.JSONDecodeError):
                self.close()
                raise

    def evaluate(self, expression: str, timeout: float = 8.0):
        res = self.call(
            "Runtime.evaluate",
            {"expression": expression, "awaitPromise": True, "returnByValue": True},
            timeout=timeout,
        )
        if "exceptionDetails" in res:
            text = res["exceptionDetails"].get("text", "JS exception")
            exc = res["exceptionDetails"].get("exception", {}).get("description", "")
            raise RuntimeError(f"{text}: {exc}")
        return res.get("result", {}).get("value")


MUSICKIT_POLL_JS = r"""(() => {
  if (typeof window === 'undefined' || !window.MusicKit) {
    return { ready: false };
  }
  let mk = null;
  try { mk = window.MusicKit.getInstance(); } catch (e) { return { ready: false }; }
  if (!mk) return { ready: false };
  const stateMap = {
    0: 'none', 1: 'loading', 2: 'playing', 3: 'paused', 4: 'stopped',
    5: 'ended', 6: 'seeking', 8: 'waiting', 9: 'stalled', 10: 'completed'
  };
  const rawState = mk.playbackState;
  const state = (typeof rawState === 'number' ? stateMap[rawState] : String(rawState || 'none')) || 'none';
    let itemId = '';
  const item = mk.nowPlayingItem;
  if (item) {
    itemId = String(
      window.__unixnuLoadedSongId ||
      (item.attributes && item.attributes.playParams && item.attributes.playParams.id) ||
      item.id || ''
    );
  } else if (state === 'ended' || state === 'completed') {
    itemId = String(window.__unixnuEndedSongId || window.__unixnuLoadedSongId || '');
  }
  // MusicKit reports currentPlaybackTime rounded to whole seconds; the media element it plays through is exact.
  let mediaTime = null;
  try {
    const els = Array.from(document.querySelectorAll('audio,video')).filter(e => e.currentSrc && e.readyState > 0);
    const el = els.find(e => !e.paused) || els[0];
    if (el && Number.isFinite(el.currentTime)) mediaTime = el.currentTime;
  } catch (e) { mediaTime = null; }
  return {
    ready: true,
    authorized: Boolean(mk.isAuthorized),
    preview_only: Boolean(mk.previewOnly),
    playback_state: state,
    mk_time: Number(mk.currentPlaybackTime || 0),
    media_time: mediaTime,
    duration: Number(mk.currentPlaybackDuration || 0),
    volume: typeof mk.volume === 'number' ? Number(mk.volume) : 1.0,
    now_playing_id: itemId,
    load: window.__unixnuLoad || null,
    // When the page read the clocks; the DevTools round trip can take seconds on a loaded tablet.
    sampled_at: Date.now() / 1000
  };
})()"""

# The web player forces 30 s previews (MusicKit previewOnly = true) whenever the storefront in the
# page route differs from the account's subscription storefront (setPreviewOnlyBasedOnSF), e.g. a
# US subscription opened from a mainland China IP, which beta.music.apple.com/ redirects to /cn/home.
STOREFRONT_PROBE_JS = r"""(() => {
  let mk = null;
  try { mk = window.MusicKit && window.MusicKit.getInstance(); } catch (e) { mk = null; }
  return {
    authorized: Boolean(mk && mk.isAuthorized),
    account_storefront: String((mk && mk.storefrontCountryCode) || '').toLowerCase(),
    route_storefront: String(location.pathname.split('/')[1] || '').toLowerCase(),
    preview_only: Boolean(mk && mk.previewOnly)
  };
})()"""


def build_load_js(adam_id: str, start_time: float, play: bool, volume: float, token: int) -> str:
    """Page script that starts a queue load and returns at once.

    setQueue of a full Widevine track (certificate, license, CDM start) takes 10+ s on the tablet; the state
    poll reports the outcome from window.__unixnuLoad. play/pause/seek/stop arriving meanwhile only update
    window.__unixnuWant, which the load applies, re-reading it after every await, until it stops changing.
    """
    return f"""(() => {{
  const mk = window.MusicKit.getInstance();
  if (!mk.isAuthorized) return {{ authorized: false }};
  try {{ mk.previewOnly = false; }} catch (e) {{}}
  if (!window.__unixnuHooked) {{
    window.__unixnuHooked = true;
    mk.addEventListener('playbackStateDidChange', () => {{
      const s = mk.playbackState;
      if (s === 5 || s === 10 || s === 'ended' || s === 'completed') {{
        window.__unixnuEndedSongId = window.__unixnuLoadedSongId || '';
      }}
    }});
  }}
  window.__unixnuEndedSongId = '';
  mk.volume = Math.max(0, Math.min(1, {float(volume):.4f}));
  const songId = {json.dumps(str(adam_id))};
  const wantPlay = {'true' if play else 'false'};
  const startAt = {float(max(0.0, start_time)):.3f};
  const loadToken = {int(token)};
  window.__unixnuLoad = {{ token: loadToken, id: songId, status: 'pending', error: '' }};
  window.__unixnuWant = {{ token: loadToken, play: wantPlay, pos: startAt, stop: false }};
  const current = () => (window.__unixnuWant && window.__unixnuWant.token === loadToken &&
                         window.__unixnuLoad && window.__unixnuLoad.token === loadToken) ? window.__unixnuWant : null;
  const finish = (status, error) => {{
    if (window.__unixnuLoad && window.__unixnuLoad.token === loadToken) {{
      window.__unixnuLoad = {{ token: loadToken, id: songId, status: status, error: String(error || '').slice(0, 200) }};
    }}
  }};
  const stopIfUnwanted = async () => {{
    const cur = window.__unixnuWant;
    if (!cur || cur.stop || !cur.play) {{
      try {{
        if (!cur || cur.stop) {{ await mk.stop(); }} else {{ await mk.pause(); }}
      }} catch (e) {{}}
    }}
  }};
  (async () => {{
    await mk.setQueue({{ song: songId, startPlaying: false }});
    if (!current()) {{
      await stopIfUnwanted();
      return 'superseded';
    }}
    window.__unixnuLoadedSongId = songId;
    let appliedPlay = null, appliedPos = -1;
    for (let i = 0; i < 12; i++) {{
      const w = current();
      if (!w) {{
        await stopIfUnwanted();
        return 'superseded';
      }}
      if (w.stop) {{
        window.__unixnuLoadedSongId = '';
        try {{ await mk.stop(); }} catch (e) {{}}
        return 'cancelled';
      }}
      if (w.play && appliedPlay !== true) {{
        appliedPlay = true;
        if (mk.playbackState !== 2 && mk.playbackState !== 'playing') {{
          try {{ await mk.play(); }} catch (e) {{}}
        }}
        continue;
      }}
      if (!w.play && appliedPlay !== false) {{
        appliedPlay = false;
        try {{ await mk.pause(); }} catch (e) {{}}
        continue;
      }}
      if (w.pos !== appliedPos) {{
        const prevPos = appliedPos;
        appliedPos = w.pos;
        if (w.pos > 0.35 || prevPos > 0.35) {{
          const curTime = Number(mk.currentPlaybackTime || 0);
          if (!w.play || !Number.isFinite(curTime) || Math.abs(curTime - w.pos) > 1.0) {{
            try {{ await mk.seekToTime(w.pos); }} catch (e) {{}}
          }}
        }}
        continue;
      }}
      break;
    }}
    return 'ok';
  }})().then((r) => finish(r === 'cancelled' ? 'cancelled' : 'ok', ''),
            (e) => finish('error', (e && (e.errorCode || e.name || e.message)) || e));
  return {{ authorized: true, started: true, token: loadToken }};
}})()"""


def build_transport_js(action: str, pos: float = 0.0) -> str:
    """play/pause/seek in the page; while a queue load is pending, hand it to that load instead."""
    if action == "seek":
        want, act = f"W.pos = {pos:.3f};", f"await mk.seekToTime({pos:.3f});"
    elif action == "pause":
        want, act = "W.play = false;", "await mk.pause();"
    else:
        want, act = "W.play = true;", "await mk.play();"
    return (
        "(async () => { const L = window.__unixnuLoad, W = window.__unixnuWant; "
        f"if (L && L.status === 'pending' && W && W.token === L.token) {{ {want} return 'deferred'; }} "
        f"const mk = MusicKit.getInstance(); {act} return true; }})()"
    )


# Stop playback; any pending or superseded queue load sees W.stop=true / W.play=false so it never starts playing.
STOP_JS = (
    "(async () => { const W = window.__unixnuWant; "
    "if (W) { W.stop = true; W.play = false; } "
    "window.__unixnuLoadedSongId = ''; window.__unixnuEndedSongId = ''; "
    "try { await MusicKit.getInstance().stop(); } catch (e) {} })()"
)


class SidecarController:
    """Manages the hidden/login Chrome process and MusicKit playback state machine."""

    # A single slow DevTools reply only drops the socket (the page keeps playing and is reattached);
    # Chrome is relaunched after MAX_POLL_FAILURES consecutive failed polls.
    POLL_EVAL_TIMEOUT = 3.0
    MAX_POLL_FAILURES = 5
    MUSICKIT_WAIT_SECONDS = 45.0
    DOC_COMMIT_WAIT_SECONDS = 15.0
    ATTACH_TIMEOUT = 35.0
    AUTO_WARM_DELAY = 8.0
    IDLE_REAP_SECONDS = IDLE_REAP_SECONDS
    # A Chrome launch that failed is retried after 5 s, doubling up to 60 s, whoever asks for it.
    LAUNCH_BACKOFF_MIN = 5.0
    LAUNCH_BACKOFF_MAX = 60.0
    # A queue load still pending after this long is treated as lost (a later load_play may start it again).
    LOAD_PENDING_LIMIT = 60.0
    LOAD_KICKOFF_TIMEOUT = 8.0
    # Music.app's bridge polls /v1/state every 250 ms while it plays a bridged track. Without contact for
    # this long it quit or crashed: pause the hidden page and do not relaunch Chrome for it.
    CLIENT_CONTACT_WINDOW = 30.0

    def __init__(
        self,
        state_dir: Path,
        chrome_bin: str = CHROME_BIN_DEFAULT,
        app_url: str = DEFAULT_URL,
        webapp_dir: Path | None = None,
        external_cdp_http: str | None = None,
    ):
        self.state_dir = state_dir
        self.profile_dir = state_dir / "chrome-profile"
        self.webapp_dir = webapp_dir or (Path.home() / "Library/Application Support/AppleMusicWebApp")
        self.chrome_bin = chrome_bin
        self.app_url = app_url
        self.external_cdp_http = external_cdp_http

        self._state_lock = threading.Lock()
        self._log_lock = threading.Lock()
        self._cmd_cv = threading.Condition()
        self._cmd_queue: list[dict] = []
        self._stop_event = threading.Event()

        self._proc: _SpawnedProcess | None = None
        self._cdp_http: str | None = external_cdp_http
        self._ws: CDPWebSocket | None = None
        self._login_mode = False
        self._storefront_checked = False
        self._last_activity = time.monotonic()
        # A Chrome page is open (launched here or reachable through external_cdp_http), whether or not the
        # DevTools socket to it is currently connected.
        self._session_open = False
        self._poll_failures = 0
        # window.__unixnuLoad token of the last queue load started in the page, and its reported outcome.
        self._load_token = 0
        self._load_reported = ""
        self._launch_backoff = 0.0
        self._relaunch_after = 0.0
        self._last_client_contact = time.monotonic()
        self._client_pid = 0
        self._desired_duration = 0.0

        self._desired_adam_id = ""
        self._desired_play = False
        self._desired_volume = 1.0
        self._pending_start_time = 0.0
        # Where the wanted track should be now (the bridge's clock), for reloading it after a lost page.
        self._desired_pos = 0.0
        self._desired_pos_mono = time.monotonic()
        self._last_load_adam_id = ""
        self._last_load_start = 0.0
        self._last_load_mono = 0.0

        self._snapshot = {
            "ok": True,
            "chrome_ready": False,
            "authorized": False,
            "login_window_open": False,
            "storefront": "",
            "preview_only": False,
            "adam_id": "",
            "now_playing_id": "",
            "playback_state": "none",
            "current_time": 0.0,
            "time_sampled_at": 0.0,
            "duration": 0.0,
            "volume": 1.0,
            "updated_at": time.time(),
            "error": None,
            # Unlike `error`, which every successful poll clears, these keep the last failure for diagnosis.
            "last_error": None,
            "last_error_at": 0.0,
            "chrome_launches": 0,
        }
        self._worker = threading.Thread(target=self._run_loop, name="music-sidecar-worker", daemon=True)
        self._worker.start()
        self._auto_warm_timer: threading.Timer | None = None
        if (self.profile_dir / "Default").is_dir() and not self.external_cdp_http and self.AUTO_WARM_DELAY >= 0.0:
            self._auto_warm_timer = threading.Timer(self.AUTO_WARM_DELAY, self._enqueue_auto_warm)
            self._auto_warm_timer.daemon = True
            self._auto_warm_timer.start()

    def _enqueue_auto_warm(self) -> None:
        if self._stop_event.is_set() or self._session_open:
            return
        with self._cmd_cv:
            if self._stop_event.is_set() or self._session_open:
                return
            if any(c.get("cmd") in ("warmup", "load_play") for c in self._cmd_queue):
                return
            self._cmd_queue.append({"cmd": "warmup", "_auto_warm": True})
            self._cmd_cv.notify()
        self._log("scheduled startup auto-warm")

    def shutdown(self) -> None:
        self._stop_event.set()
        if self._auto_warm_timer is not None:
            self._auto_warm_timer.cancel()
        with self._cmd_cv:
            self._cmd_cv.notify_all()
        self._worker.join(timeout=3.0)
        self._teardown_chrome("shutdown")

    def get_state(self) -> dict:
        with self._state_lock:
            return dict(self._snapshot)

    def note_client_contact(self, client_pid: int | None = None) -> None:
        self._last_client_contact = time.monotonic()
        pid = _parse_client_pid(client_pid)
        if pid is None:
            if not self._session_open and self._desired_adam_id and self._desired_play:
                with self._cmd_cv:
                    self._cmd_cv.notify()
            return
        changed_from = 0
        with self._cmd_cv:
            if self._client_pid > 1 and self._client_pid != pid:
                changed_from = self._client_pid
                self._client_pid = pid
                self._desired_adam_id = ""
                self._desired_play = False
                self._desired_pos = 0.0
                self._desired_pos_mono = time.monotonic()
                self._last_load_adam_id = ""
                self._last_load_mono = 0.0
                self._cmd_queue = [
                    c for c in self._cmd_queue
                    if c.get("cmd") not in ("load_play", "play", "pause", "seek", "stop")
                ]
                self._cmd_queue.append({"cmd": "stop", "_internal": True})
                self._cmd_cv.notify()
            else:
                self._client_pid = pid
                if not self._session_open and self._desired_adam_id and self._desired_play:
                    self._cmd_cv.notify()
        if changed_from:
            self._log(f"client pid changed {changed_from} -> {pid}; clearing stale play intent")

    def _client_recent(self) -> bool:
        return (time.monotonic() - self._last_client_contact) <= self.CLIENT_CONTACT_WINDOW

    def _client_pid_alive(self) -> bool:
        return _pid_alive(self._client_pid)

    def _handle_dead_client_pid(self) -> bool:
        """If the tracked Music.app PID exited/crashed (ESRCH), immediately cancel playback intent."""
        with self._cmd_cv:
            pid = self._client_pid
            if pid <= 1 or _pid_alive(pid):
                return False
            self._client_pid = 0
            self._cmd_queue = [
                c for c in self._cmd_queue
                if not (
                    c.get("cmd") in ("load_play", "play", "pause", "seek")
                    and _parse_client_pid(c.get("client_pid")) in (None, pid)
                )
            ]
        self._log(f"tracked client pid {pid} exited; stopping hidden playback")
        self._set_desired_pos(0.0, False)
        self._desired_adam_id = ""
        self._last_load_adam_id = ""
        self._last_load_mono = 0.0
        if self._ws is not None and not self._login_mode:
            try:
                self._ws.evaluate(STOP_JS, timeout=4.0)
            except (TimeoutError, socket.timeout) as exc:
                self._teardown_chrome(f"dead-client stop timed out: {exc!r}")
                self._note_session_lost()
                return True
            except Exception as exc:
                self._drop_ws(f"dead-client stop failed: {exc!r}")
            self._update_snapshot(adam_id="", playback_state="stopped", current_time=0.0)
        return True

    def submit_command(self, cmd: dict) -> dict:
        client_pid = _parse_client_pid(cmd.get("client_pid"))
        self.note_client_contact(client_pid=client_pid)
        op = str(cmd.get("cmd", "")).strip()
        if op not in ("warmup", "load_play", "play", "pause", "seek", "volume", "stop", "ping"):
            raise ValueError(f"Unknown command: {op}")
        if op == "load_play":
            adam_id = str(cmd.get("adam_id", "")).strip()
            if not adam_id or not adam_id.isdigit():
                raise ValueError(f"Invalid adam_id: {adam_id}")
        elif op == "seek":
            t = float(cmd.get("time", -1.0))
            if not (0.0 <= t <= 86400.0):
                raise ValueError(f"Invalid seek time: {t}")
        elif op == "volume":
            v = float(cmd.get("volume", -1.0))
            if not (0.0 <= v <= 1.0):
                raise ValueError(f"Invalid volume: {v}")
        if op == "ping":
            return self.get_state()
        with self._cmd_cv:
            if op in ("seek", "volume"):
                self._cmd_queue = [c for c in self._cmd_queue if c.get("cmd") != op]
            elif op == "stop":
                self._cmd_queue = [
                    c for c in self._cmd_queue
                    if c.get("cmd") not in ("load_play", "seek", "play", "pause", "stop")
                ]
            elif op == "load_play":
                self._cmd_queue = [c for c in self._cmd_queue if c.get("cmd") not in ("load_play", "seek", "play", "pause")]
            elif op in ("play", "pause"):
                for existing in reversed(self._cmd_queue):
                    if existing.get("cmd") == "load_play":
                        existing["play"] = op == "play"
                        self._cmd_cv.notify()
                        return {"ok": True, "queued": op, "merged": True}
                self._cmd_queue = [c for c in self._cmd_queue if c.get("cmd") not in ("play", "pause")]
            self._cmd_queue.append(dict(cmd))
            self._cmd_cv.notify()
        return {"ok": True, "queued": op}

    def _update_snapshot(self, **kwargs) -> None:
        with self._state_lock:
            self._snapshot.update(kwargs)
            self._snapshot["updated_at"] = time.time()

    def _estimate_desired_pos(self) -> float:
        if self._desired_play:
            return self._desired_pos + (time.monotonic() - self._desired_pos_mono)
        return self._desired_pos

    def _set_desired_pos(self, pos: float, play: bool) -> None:
        self._desired_pos = max(0.0, pos)
        self._desired_pos_mono = time.monotonic()
        self._desired_play = play

    def _load_pending(self) -> bool:
        """A queue load was started in this page and has not reported ok or error yet."""
        return (
            self._load_token > 0
            and bool(self._last_load_adam_id)
            and self._load_reported == ""
            and (time.monotonic() - self._last_load_mono) < self.LOAD_PENDING_LIMIT
        )

    def _note_session_lost(self) -> None:
        """A running page was lost (Chrome exited, polls failed). The first loss relaunches at once; repeated
        losses without a successful load in between back off like failed launches."""
        self._relaunch_after = time.monotonic() + self._launch_backoff
        self._launch_backoff = min(self.LAUNCH_BACKOFF_MAX, max(self.LAUNCH_BACKOFF_MIN, self._launch_backoff * 2))

    def _note_launch_failure(self) -> None:
        self._launch_backoff = min(self.LAUNCH_BACKOFF_MAX, max(self.LAUNCH_BACKOFF_MIN, self._launch_backoff * 2))
        self._relaunch_after = time.monotonic() + self._launch_backoff
        self._log(f"chrome launch failed; next attempt in {self._launch_backoff:.0f}s")

    def _needs_replay(self) -> bool:
        return bool(self._desired_adam_id) and self._last_load_adam_id != self._desired_adam_id

    def _replay_desired(self, why: str) -> None:
        pos = self._estimate_desired_pos()
        if self._desired_duration > 0.0 and pos >= self._desired_duration - 0.5:
            self._log(f"wanted track {self._desired_adam_id} already ended at {pos:.1f}s; not replaying ({why})")
            self._set_desired_pos(self._desired_duration, False)
            return
        self._log(f"replay {self._desired_adam_id} at {pos:.1f}s play={self._desired_play} ({why})")
        self._update_snapshot(adam_id=self._desired_adam_id, playback_state="loading", current_time=pos, error=None)
        self._exec_load_play(self._desired_adam_id, pos, self._desired_play, self._desired_volume)

    def _log(self, msg: str) -> None:
        """Append one line to state_dir/sidecar.log, rotated to sidecar.log.1 past LOG_MAX_BYTES."""
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n".encode("utf-8", errors="replace")
        path = self.state_dir / "sidecar.log"
        with self._log_lock:
            try:
                if path.is_file() and path.stat().st_size > LOG_MAX_BYTES:
                    os.replace(path, self.state_dir / "sidecar.log.1")
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                try:
                    os.write(fd, line)
                finally:
                    os.close(fd)
            except OSError:
                pass

    def _set_error(self, msg: str) -> None:
        self._log(f"error: {msg}")
        self._update_snapshot(error=msg, last_error=msg, last_error_at=time.time())

    def _drop_ws(self, reason: str) -> None:
        """Close only the DevTools socket; Chrome, its page and any playback keep running."""
        if self._ws is not None:
            self._ws.close()
            self._ws = None
            self._log(f"devtools socket dropped: {reason}")
        self._update_snapshot(chrome_ready=False)

    def _session_alive(self) -> bool:
        if not self._session_open:
            return False
        if self.external_cdp_http:
            return True
        return self._proc is not None and self._proc.poll() is None

    def _reap_stale_profile_chrome(self) -> None:
        pids: set[int] = set()
        pid_file = self.state_dir / "chrome.pid"
        if pid_file.is_file():
            try:
                pids.add(int(pid_file.read_text(encoding="utf-8").strip()))
            except (OSError, ValueError):
                pass
        singleton_lock = self.profile_dir / "SingletonLock"
        if singleton_lock.is_symlink():
            try:
                target = os.readlink(singleton_lock)
                tail = target.rsplit("-", 1)[-1]
                if tail.isdigit():
                    pids.add(int(tail))
            except OSError:
                pass
        for pid in pids:
            if pid <= 1 or pid == os.getpid():
                continue
            cmdline = _read_pid_cmdline(pid)
            if "Chrome" not in cmdline or str(self.profile_dir) not in cmdline:
                continue
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                continue
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                    time.sleep(0.05)
                except OSError:
                    break
            else:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass

    def _teardown_chrome(self, reason: str = "") -> None:
        if self._session_open or self._ws is not None or self._proc is not None:
            self._log(f"teardown chrome: {reason or 'requested'}")
        self._session_open = False
        self._poll_failures = 0
        if self._ws is not None:
            try:
                if not self.external_cdp_http:
                    self._ws.call("Browser.close", timeout=1.2)
            except Exception:
                pass
            self._ws.close()
            self._ws = None
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=4.0)
            except Exception:
                try:
                    self._proc.kill()
                    self._proc.wait(timeout=2.0)
                except Exception:
                    pass
            self._proc = None
        try:
            (self.state_dir / "chrome.pid").unlink()
        except OSError:
            pass
        if not self.external_cdp_http:
            self._cdp_http = None
        self._login_mode = False
        self._storefront_checked = False
        self._last_load_adam_id = ""
        self._last_load_mono = 0.0
        # The page and whatever it held are gone. Reporting the old track would make the bridge believe the
        # sidecar still plays it and never resend the load.
        self._update_snapshot(chrome_ready=False, login_window_open=False, now_playing_id="", playback_state="none")

    def _pick_free_port(self) -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    def _cached_storefront(self) -> str:
        try:
            sf = (self.state_dir / "storefront").read_text(encoding="utf-8").strip().lower()
        except OSError:
            return ""
        return sf if _STOREFRONT_RE.match(sf) else ""

    def _app_origin(self) -> str:
        parts = urllib.parse.urlsplit(self.app_url)
        return f"{parts.scheme}://{parts.netloc}"

    def _launch_url(self) -> str:
        """Open the account's storefront directly once known, instead of the GeoIP-redirected home page."""
        sf = self._cached_storefront()
        if sf and urllib.parse.urlsplit(self.app_url).path in ("", "/"):
            return f"{self._app_origin()}/{sf}/search"
        return self.app_url

    def _proc_exited(self) -> bool:
        return not self.external_cdp_http and self._proc is not None and self._proc.poll() is not None

    def _attach_ws(self, timeout: float) -> bool:
        """Connect the DevTools socket to the Chrome page (preferring music.apple.com)."""
        ws_url = None
        deadline = time.monotonic() + timeout
        while self._cdp_http and time.monotonic() < deadline and not self._stop_event.is_set():
            if self._proc_exited():
                return False
            try:
                with urllib.request.urlopen(f"{self._cdp_http}/json", timeout=1.0) as resp:
                    targets = json.loads(resp.read().decode("utf-8"))
                pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
                if pages:
                    chosen = next((p for p in pages if "music.apple.com" in p.get("url", "")), pages[0])
                    ws_url = chosen["webSocketDebuggerUrl"]
                    break
            except Exception:
                pass
            time.sleep(0.2)
        if not ws_url:
            return False
        try:
            self._ws = CDPWebSocket(ws_url, timeout=6.0)
        except Exception as exc:
            self._log(f"devtools attach failed: {exc!r}")
            self._ws = None
            return False
        return True

    def _wait_musickit(self, timeout: float) -> dict | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self._stop_event.is_set():
            if self._proc_exited():
                return None
            if self._ws is None and not self._attach_ws(min(3.0, max(0.5, deadline - time.monotonic()))):
                time.sleep(0.35)
                continue
            try:
                st = self._ws.evaluate(MUSICKIT_POLL_JS, timeout=4.0)
            except RuntimeError:
                # The execution context is replaced while a navigation commits.
                st = None
            except _CDP_TRANSPORT_ERRORS as exc:
                # A busy renderer (page load on a loaded tablet) can miss the reply deadline; CDPWebSocket
                # then closes itself. Reattach to the same page and keep waiting.
                self._drop_ws(f"waiting for MusicKit: {exc!r}")
                st = None
            if isinstance(st, dict) and st.get("ready"):
                return st
            time.sleep(0.35)
        return None

    def _settle_initial_page(self, navigate: bool) -> None:
        """Wait for the launch document to commit before judging the URL: a cold page still reads about:blank.

        Only a page that never reaches music.apple.com is navigated, and to the launch URL (the cached
        storefront), not to the GeoIP-redirected home page that the storefront alignment would leave again.
        """
        deadline = time.monotonic() + self.DOC_COMMIT_WAIT_SECONDS
        while not self._stop_event.is_set():
            if self._proc_exited():
                return
            cur = ""
            if self._ws is None:
                self._attach_ws(2.0)
            if self._ws is not None:
                try:
                    cur = str(self._ws.evaluate("String(location.href)", timeout=4.0) or "")
                except RuntimeError:
                    cur = ""
                except _CDP_TRANSPORT_ERRORS as exc:
                    self._drop_ws(f"reading location: {exc!r}")
            if "music.apple.com" in cur:
                return
            if time.monotonic() >= deadline:
                break
            time.sleep(0.25)
        if navigate and self._ws is not None and not self._proc_exited():
            url = self._launch_url()
            self._log(f"initial page is not on music.apple.com; navigating to {url}")
            self._ws.call("Page.navigate", {"url": url}, timeout=6.0)

    def _align_storefront(self) -> None:
        """Route the page to the account's subscription storefront so MusicKit plays full tracks."""
        if self._storefront_checked or self._login_mode or self._ws is None:
            return
        try:
            info = self._ws.evaluate(STOREFRONT_PROBE_JS, timeout=4.0)
        except RuntimeError as exc:
            self._log(f"storefront probe failed: {exc}")
            return
        except _CDP_TRANSPORT_ERRORS as exc:
            self._drop_ws(f"storefront probe: {exc!r}")
            return
        if not isinstance(info, dict) or not info.get("authorized"):
            return
        self._storefront_checked = True
        sf = str(info.get("account_storefront", ""))
        if not _STOREFRONT_RE.match(sf):
            return
        if self._cached_storefront() != sf:
            _atomic_write_secret(self.state_dir / "storefront", sf + "\n")
        self._update_snapshot(storefront=sf)
        route = str(info.get("route_storefront", ""))
        if route == sf:
            return
        self._log(f"aligning storefront: route {route or '-'} -> {sf}")
        try:
            self._ws.call("Page.navigate", {"url": f"{self._app_origin()}/{sf}/search"}, timeout=6.0)
        except RuntimeError as exc:
            self._log(f"storefront navigation failed: {exc}")
            return
        except _CDP_TRANSPORT_ERRORS as exc:
            self._drop_ws(f"storefront navigation: {exc!r}")
            return
        time.sleep(0.5)
        st = self._wait_musickit(self.MUSICKIT_WAIT_SECONDS)
        if st is None:
            self._set_error(f"MusicKit did not return after switching to storefront {sf}")
            return
        self._update_snapshot(authorized=bool(st.get("authorized")), preview_only=bool(st.get("preview_only")))

    def _build_chrome_args(self, port: int, login_window: bool) -> list[str]:
        args = [
            self.chrome_bin,
            f"--user-data-dir={self.profile_dir}",
            f"--remote-debugging-port={port}",
            "--no-first-run",
            "--no-default-browser-check",
            "--autoplay-policy=no-user-gesture-required",
            "--disable-features=HardwareMediaKeyHandling,MediaSessionService,MacWebContentsOcclusionChecker,WebContentsOcclusionCheckerMac,NotifyCompositorOfWindowOcclusionOnMacOs",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
        ]
        if login_window:
            args.extend([
                f"--app={self.app_url}",
                "--ignore-gpu-blocklist",
                "--use-angle=metal",
                "--window-size=1120,760",
            ])
        else:
            # Chrome --headless=new includes an 87 px top UI bar (500 px min width); anything <= 87 px tall
            # collapses innerHeight to 0, marking the page hidden and deferring WebMediaPlayerImpl::DoLoad.
            args.extend([
                "--headless=new",
                "--window-size=520,240",
                "--blink-settings=imagesEnabled=false",
                self._launch_url(),
            ])
        return args

    def _ensure_chrome(self, login_window: bool = False) -> bool:
        reason = ""
        if self._session_alive():
            if self._login_mode == login_window or self.external_cdp_http:
                if self._ws is not None:
                    return True
                # Only the DevTools socket was lost: reattach to the running page instead of relaunching
                # Chrome, which would also drop whatever the page is playing or loading.
                if self._attach_ws(5.0):
                    st = self._wait_musickit(10.0)
                    if st is not None:
                        self._log("reattached devtools socket")
                        self._poll_failures = 0
                        self._update_snapshot(chrome_ready=True, authorized=bool(st.get("authorized")), error=None)
                        return True
                reason = "page unreachable after the devtools socket was lost"
                self._note_session_lost()
            else:
                reason = "switching window mode"
        elif self._session_open:
            reason = "chrome exited"
            self._note_session_lost()
        self._teardown_chrome(reason)
        if time.monotonic() < self._relaunch_after:
            msg = f"chrome launch backing off for {self._relaunch_after - time.monotonic():.0f}s after a failure"
            self._log(msg)
            self._update_snapshot(error=msg)
            return False

        if not self.external_cdp_http:
            if not Path(self.chrome_bin).is_file():
                self._update_snapshot(error=f"Chrome not installed at {self.chrome_bin}")
                return False
            seed_profile_from_webapp(self.profile_dir, self.webapp_dir)
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self.profile_dir, 0o700)
            self._reap_stale_profile_chrome()
            for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
                lock_path = self.profile_dir / lock_name
                if lock_path.is_symlink() or lock_path.exists():
                    try:
                        lock_path.unlink()
                    except OSError:
                        pass
            port = self._pick_free_port()
            args = self._build_chrome_args(port, login_window)
            self._proc = _SpawnedProcess(args)
            _atomic_write_secret(self.state_dir / "chrome.pid", f"{self._proc.pid}\n")
            self._cdp_http = f"http://127.0.0.1:{port}"
            self._login_mode = login_window
            with self._state_lock:
                launches = int(self._snapshot.get("chrome_launches", 0)) + 1
            self._update_snapshot(chrome_launches=launches)
            self._log(f"launched chrome pid {self._proc.pid} ({'login window' if login_window else 'headless'})")

        if not self._attach_ws(self.ATTACH_TIMEOUT):
            self._set_error("Failed to attach to Chrome CDP target")
            self._teardown_chrome("no devtools target")
            self._note_launch_failure()
            return False
        self._session_open = True
        self._poll_failures = 0

        try:
            self._settle_initial_page(navigate=not self.external_cdp_http)
            st = self._wait_musickit(self.MUSICKIT_WAIT_SECONDS)
            if st is not None:
                self._update_snapshot(
                    chrome_ready=True,
                    authorized=bool(st.get("authorized")),
                    preview_only=bool(st.get("preview_only")),
                    login_window_open=self._login_mode,
                    error=None,
                )
                self._align_storefront()
                return True
            self._set_error("Timed out waiting for MusicKit JS instance")
        except Exception as exc:
            self._set_error(str(exc) or exc.__class__.__name__)
        self._teardown_chrome("MusicKit never became ready")
        self._note_launch_failure()
        return False

    def _exec_load_play(self, adam_id: str, start_time: float, play: bool, volume: float) -> None:
        if not self._ws:
            return
        self._align_storefront()
        if not self._ws:
            return
        self._load_token += 1
        token = self._load_token
        js = build_load_js(adam_id, start_time, play, volume, token)
        res = self._ws.evaluate(js, timeout=self.LOAD_KICKOFF_TIMEOUT)
        if isinstance(res, dict) and res.get("authorized") is False:
            # Switch once to visible login window so user can authenticate Apple Music Web.
            if not self._login_mode and not self.external_cdp_http:
                self._log("MusicKit is not authorized; opening the login window")
                self._ensure_chrome(login_window=True)
        elif isinstance(res, dict) and res.get("started"):
            self._last_load_adam_id = adam_id
            self._last_load_start = start_time
            self._last_load_mono = time.monotonic()
            self._load_reported = ""
            self._log(f"load started {adam_id} at {start_time:.1f}s play={play}")

    def _reconcile_page_load(self, load) -> bool:
        """Line up the sidecar's view of the current queue load with what the page holds.

        Returns False when a wedged queue load exceeded LOAD_PENDING_LIMIT and Chrome was torn down.
        """
        if self._load_token == 0:
            return True
        if isinstance(load, dict) and load.get("token") == self._load_token:
            adam_id = str(load.get("id", ""))
            if (
                adam_id
                and adam_id == self._desired_adam_id
                and self._last_load_adam_id != adam_id
                and load.get("status") in ("pending", "ok")
            ):
                # The kick-off call timed out after the page had started the load: adopt it.
                self._log(f"adopting the load of {adam_id} that the page started")
                self._last_load_adam_id = adam_id
                self._last_load_start = self._pending_start_time
                self._last_load_mono = time.monotonic()
                self._load_reported = ""
                return True
            if (
                load.get("status") == "pending"
                and bool(self._last_load_adam_id)
                and self._load_reported == ""
                and self._last_load_mono > 0.0
                and (time.monotonic() - self._last_load_mono) >= self.LOAD_PENDING_LIMIT
            ):
                stuck_id = self._last_load_adam_id
                self._set_error(f"load {stuck_id} timed out after {self.LOAD_PENDING_LIMIT:.0f}s")
                self._teardown_chrome(f"queue load {stuck_id} timed out")
                self._note_session_lost()
                return False
            return True
        if self._load_pending():
            # No load, or an older one: the page reloaded or never ran the kick-off. Allow a reload.
            self._log(f"page lost the pending load of {self._last_load_adam_id}")
            self._last_load_adam_id = ""
            self._last_load_mono = 0.0
        return True

    def _handle_load_status(self, load) -> None:
        """React once to the outcome of the page's current queue load (window.__unixnuLoad)."""
        if not isinstance(load, dict) or self._load_token == 0 or load.get("token") != self._load_token:
            return
        status = str(load.get("status", ""))
        if status == self._load_reported or status not in ("ok", "error"):
            return
        self._load_reported = status
        adam_id = str(load.get("id", ""))
        if status == "ok":
            self._log(f"load ok {adam_id} after {time.monotonic() - self._last_load_mono:.1f}s")
            self._launch_backoff = 0.0
            self._relaunch_after = 0.0
            return
        # The page does not hold the track: let a later play/seek or a bridge resend load it again.
        if self._last_load_adam_id == adam_id:
            self._last_load_adam_id = ""
            self._last_load_mono = 0.0
        self._set_error(f"load {adam_id} failed: {load.get('error') or 'unknown error'}")

    def _has_newer_commands_for(self, op: str) -> list[str]:
        """Return newer queued command names that supersede an in-flight pre-boot `op`."""
        with self._cmd_cv:
            if not self._cmd_queue:
                return []
            ops = [str(c.get("cmd", "")) for c in self._cmd_queue]
            if op == "volume":
                supersede = ("stop", "volume")
            elif op == "pause":
                supersede = ("stop", "play", "load_play")
            else:
                supersede = ("stop", "pause", "load_play", "seek")
            return ops if any(o in supersede for o in ops) else []

    def _handle_command(self, cmd: dict) -> None:
        self._last_activity = time.monotonic()
        op = cmd.get("cmd")
        if op in ("play", "pause", "stop"):
            self._log(f"cmd {op}")
        elif op == "seek":
            self._log(f"cmd seek {float(cmd.get('time', 0.0)):.1f}")
        if op == "warmup":
            if self._login_mode and self._session_alive():
                return
            self._ensure_chrome(login_window=False)
            return
        if op == "stop":
            self._set_desired_pos(0.0, False)
            self._desired_adam_id = ""
            self._last_load_adam_id = ""
            self._last_load_mono = 0.0
            if self._ws:
                try:
                    self._ws.evaluate(STOP_JS, timeout=4.0)
                except (TimeoutError, socket.timeout) as exc:
                    self._teardown_chrome(f"stop timed out: {exc!r}")
                    self._note_session_lost()
                    return
                except Exception as exc:
                    self._drop_ws(f"stop failed: {exc!r}")
            self._update_snapshot(adam_id="", playback_state="stopped", current_time=0.0)
            return

        # Record what Music.app wants before touching Chrome: when Chrome is unavailable now, a later
        # relaunch, recovery or replay must still follow the latest command.
        if op == "load_play":
            adam_id = str(cmd.get("adam_id", "")).strip()
            if not adam_id or not adam_id.isdigit():
                self._update_snapshot(error=f"Invalid adam_id: {adam_id}")
                return
            same_pending = adam_id == self._last_load_adam_id and self._load_pending()
            new_track = adam_id != self._desired_adam_id
            self._desired_adam_id = adam_id
            if "volume" in cmd:
                self._desired_volume = max(0.0, min(1.0, float(cmd["volume"])))
            want_play = bool(cmd.get("play", True))
            if same_pending:
                self._pending_start_time = self._estimate_desired_pos()
                self._set_desired_pos(self._pending_start_time, want_play)
            else:
                if new_track:
                    self._desired_duration = 0.0
                self._pending_start_time = max(0.0, float(cmd.get("start_time", 0.0)))
                self._set_desired_pos(self._pending_start_time, want_play)
        elif op == "play":
            self._set_desired_pos(self._estimate_desired_pos(), True)
        elif op == "pause":
            self._set_desired_pos(self._estimate_desired_pos(), False)
        elif op == "seek":
            self._set_desired_pos(max(0.0, float(cmd.get("time", 0.0))), self._desired_play)
        elif op == "volume":
            self._desired_volume = max(0.0, min(1.0, float(cmd.get("volume", 1.0))))

        if not self._ensure_chrome(login_window=self._login_mode):
            return

        # _ensure_chrome can block 10-35 s on cold start; if Music.app exited or sent newer commands
        # (stop, pause, track switch, seek) meanwhile, skip this stale pre-boot command so the newer
        # commands in _cmd_queue take effect first without triggering ghost audio.
        if self._stop_event.is_set() or self._handle_dead_client_pid():
            return
        newer = self._has_newer_commands_for(str(op))
        if newer:
            self._log(f"skipping stale pre-boot {op}; newer command(s) queued: {','.join(newer)}")
            return

        try:
            if op == "load_play":
                adam_id = self._desired_adam_id
                if adam_id == self._last_load_adam_id and (
                    self._load_pending()
                    or (
                        (time.monotonic() - self._last_load_mono) < 1.5
                        and abs(self._pending_start_time - self._last_load_start) < 1.0
                    )
                ):
                    # The same track is still loading (a bridge resend, a repeated click) or was just
                    # loaded: do not start setQueue over again, only follow play/pause.
                    self._page_transport("play" if self._desired_play else "pause")
                    return
                self._update_snapshot(
                    adam_id=adam_id,
                    playback_state="loading",
                    current_time=self._pending_start_time,
                    error=None,
                )
                self._exec_load_play(adam_id, self._pending_start_time, self._desired_play, self._desired_volume)
            elif op in ("play", "seek"):
                if self._needs_replay():
                    # The page lost the track (relaunched Chrome, failed load); the bridge only sends play
                    # and seek for a track it already loaded, so load it again here.
                    self._replay_desired(f"{op} without the track loaded")
                elif op == "play":
                    self._page_transport("play")
                else:
                    self._page_transport("seek", self._desired_pos)
            elif op == "pause":
                self._page_transport("pause")
            elif op == "volume":
                if self._ws:
                    self._ws.evaluate(
                        f"(() => {{ MusicKit.getInstance().volume = {self._desired_volume:.4f}; return true; }})()",
                        timeout=4.0,
                    )
        except Exception as exc:
            # Keep Chrome and its page: a failed or slow DevTools call is not a dead browser. The next poll
            # or command reattaches; Chrome is relaunched only after MAX_POLL_FAILURES failed polls.
            self._drop_ws(f"{op} failed: {exc!r}")
            raise

    def _page_transport(self, action: str, pos: float = 0.0) -> None:
        """play/pause/seek in the page. While a queue load is pending the page applies it when the load
        settles (window.__unixnuWant), so a pause or seek during a 10+ s load is not overridden by it."""
        if self._ws is None:
            return
        self._ws.evaluate(build_transport_js(action, pos), timeout=6.0)

    def _maybe_recover(self) -> None:
        """Bring Chrome back for a track Music.app still plays after Chrome was torn down."""
        if self._handle_dead_client_pid():
            return
        if self._session_open or self._login_mode or not self._desired_adam_id or not self._desired_play:
            return
        if time.monotonic() < self._relaunch_after or not self._client_recent():
            return
        if not self.get_state().get("authorized"):
            # Not signed in: relaunching would only reopen the login window the user closed.
            return
        self._log(f"recovering: starting chrome again for {self._desired_adam_id}")
        if not self._ensure_chrome(login_window=False):
            return
        if (
            self._stop_event.is_set()
            or self._handle_dead_client_pid()
            or not self._desired_play
            or not self._client_recent()
            or self._has_newer_commands_for("load_play")
        ):
            return
        if self._needs_replay():
            self._replay_desired("recovering after chrome was torn down")

    def _note_poll_failure(self, why: str) -> None:
        self._poll_failures += 1
        self._set_error(why)
        if self._poll_failures >= self.MAX_POLL_FAILURES:
            self._teardown_chrome(f"poll failed {self._poll_failures} times in a row: {why}")
            self._note_session_lost()

    def _poll_once(self) -> None:
        if not self._session_open:
            self._handle_dead_client_pid()
            return
        if not self.external_cdp_http and (self._proc is None or self._proc.poll() is not None):
            self._teardown_chrome("chrome exited")
            self._note_session_lost()
            return
        if self._ws is None:
            if not self._attach_ws(2.0):
                self._handle_dead_client_pid()
                self._note_poll_failure("devtools target unreachable")
                return
            self._log("reattached devtools socket")
        if self._handle_dead_client_pid():
            return
        try:
            t_before = time.time()
            st = self._ws.evaluate(MUSICKIT_POLL_JS, timeout=self.POLL_EVAL_TIMEOUT)
            t_after = time.time()
        except Exception as exc:
            self._drop_ws(f"poll: {exc!r}")
            self._note_poll_failure(f"poll: {exc!r}")
            return
        self._poll_failures = 0
        if not isinstance(st, dict) or not st.get("ready"):
            return
        page_at = st.get("sampled_at")
        if isinstance(page_at, (int, float)) and t_before - 1.0 <= page_at <= t_after + 1.0:
            sampled_at = float(page_at)
        else:
            sampled_at = (t_before + t_after) / 2.0

        authorized = bool(st.get("authorized"))
        playback_state = str(st.get("playback_state", "none"))
        if playback_state == "playing":
            self._last_activity = time.monotonic()
        now_playing_id = str(st.get("now_playing_id", ""))
        current_time = pick_playback_time(st.get("mk_time"), st.get("media_time"))
        load = st.get("load")
        if not self._reconcile_page_load(load):
            return
        reported_state = playback_state
        if (
            self._load_pending()
            and isinstance(load, dict)
            and load.get("token") == self._load_token
            and load.get("status") == "pending"
        ):
            # MusicKit passes through "waiting"/"playing" during a long load while now_playing_id still names
            # the previous track; report "loading" so the bridge does not resend the load meanwhile.
            reported_state = "loading"
        elif playback_state == "playing" and now_playing_id and now_playing_id == self._desired_adam_id:
            # Re-anchor the wanted position to what Chrome really plays (it may have buffered or stalled).
            self._desired_pos = current_time
            self._desired_pos_mono = time.monotonic() - max(0.0, time.time() - sampled_at)
            duration = float(st.get("duration", 0.0) or 0.0)
            if duration > 0.0:
                self._desired_duration = duration
            if not self._client_recent() and not self._login_mode:
                # Music.app quit or crashed mid-track: do not keep playing in the hidden page.
                self._log("no bridge contact; pausing the hidden page")
                self._set_desired_pos(current_time, False)
                self._page_transport("pause")

        self._update_snapshot(
            chrome_ready=True,
            authorized=authorized,
            preview_only=bool(st.get("preview_only")),
            login_window_open=self._login_mode,
            now_playing_id=now_playing_id,
            playback_state=reported_state,
            current_time=current_time,
            time_sampled_at=sampled_at,
            duration=float(st.get("duration", 0.0)),
            volume=float(st.get("volume", self._desired_volume)),
            error=None,
        )
        self._handle_load_status(load)

        # Once user completes sign-in in the visible login window, switch back to hidden headless Chrome!
        if self._login_mode and authorized and not self.external_cdp_http:
            time.sleep(1.2)
            if (
                self._ensure_chrome(login_window=False)
                and not self._stop_event.is_set()
                and not self._handle_dead_client_pid()
                and self._desired_adam_id
                and not self._has_newer_commands_for("load_play")
            ):
                self._exec_load_play(
                    self._desired_adam_id,
                    self._estimate_desired_pos(),
                    self._desired_play,
                    self._desired_volume,
                )
            return

        # Reap idle headless Chrome after 20 minutes of inactivity once Music.app is no longer running
        # to save RAM on 12 GiB hardware, while keeping warm Chrome alive as long as Music.app is open.
        if (
            not self._login_mode
            and not self.external_cdp_http
            and not self._client_pid_alive()
            and playback_state in ("none", "paused", "stopped", "ended", "completed")
            and (time.monotonic() - self._last_activity) > self.IDLE_REAP_SECONDS
        ):
            # Nothing played for 20 minutes and Music.app is not running: do not recover this page.
            self._set_desired_pos(self._estimate_desired_pos(), False)
            self._teardown_chrome("idle")

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            item: dict | None = None
            with self._cmd_cv:
                if not self._cmd_queue:
                    timeout = 0.20 if self._session_open else 1.0
                    self._cmd_cv.wait(timeout=timeout)
                if self._cmd_queue:
                    item = self._cmd_queue.pop(0)
            while item is not None:
                if self._stop_event.is_set():
                    return
                try:
                    self._handle_command(item)
                except Exception as exc:
                    self._set_error(f"{item.get('cmd')}: {exc!r}")
                with self._cmd_cv:
                    item = self._cmd_queue.pop(0) if self._cmd_queue else None
            if not self._stop_event.is_set():
                try:
                    self._poll_once()
                    self._maybe_recover()
                except Exception as exc:
                    # Never let the worker thread die: it is the only thing driving Chrome.
                    self._set_error(f"worker: {exc!r}")


def make_http_handler(controller_ref: list[SidecarController | None], token: str):
    class SidecarHTTPHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args) -> None:  # noqa: A003
            return

        def _send_json(self, code: int, payload: dict) -> None:
            body = (json.dumps(payload) + "\n").encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _authorize(self) -> bool:
            if self.headers.get("Origin"):
                self._send_json(403, {"ok": False, "error": "origin_forbidden"})
                return False
            got = self.headers.get("X-UniXNU-Token", "")
            if not got or not hmac.compare_digest(got, token):
                self._send_json(403, {"ok": False, "error": "unauthorized"})
                return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            if not self._authorize():
                return
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path != "/v1/state":
                self._send_json(404, {"ok": False, "error": "not_found"})
                return
            ctrl = controller_ref[0]
            if ctrl is None:
                self._send_json(503, {"ok": False, "error": "starting"})
                return
            qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
            client_pid = _parse_client_pid(qs.get("client_pid", [None])[0])
            ctrl.note_client_contact(client_pid=client_pid)
            self._send_json(200, ctrl.get_state())

        def do_POST(self) -> None:  # noqa: N802
            if not self._authorize():
                return
            if self.path != "/v1/command":
                self._send_json(404, {"ok": False, "error": "not_found"})
                return
            ctrl = controller_ref[0]
            if ctrl is None:
                self._send_json(503, {"ok": False, "error": "starting"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(400, {"ok": False, "error": "bad_length"})
                return
            if length <= 0 or length > MAX_BODY_BYTES:
                self._send_json(400, {"ok": False, "error": "invalid_body_size"})
                return
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("JSON object required")
                result = ctrl.submit_command(payload)
                self._send_json(200, result)
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})

    return SidecarHTTPHandler


def create_server(
    state_dir: Path,
    port: int = DEFAULT_PORT,
    chrome_bin: str = CHROME_BIN_DEFAULT,
    app_url: str = DEFAULT_URL,
    webapp_dir: Path | None = None,
    external_cdp_http: str | None = None,
) -> tuple[ThreadingHTTPServer, SidecarController, str]:
    state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(state_dir, 0o700)
    token = secrets.token_hex(32)
    controller_ref: list[SidecarController | None] = [None]
    # Bind the loopback port BEFORE writing ipc.token or starting worker threads so a duplicate
    # sidecar invocation fails with EADDRINUSE without clobbering the active instance's token.
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_http_handler(controller_ref, token))
    try:
        controller = SidecarController(
            state_dir=state_dir,
            chrome_bin=chrome_bin,
            app_url=app_url,
            webapp_dir=webapp_dir,
            external_cdp_http=external_cdp_http,
        )
        controller_ref[0] = controller
        actual_port = int(httpd.server_address[1])
        _atomic_write_secret(state_dir / "ipc.token", token + "\n")
        _atomic_write_secret(state_dir / "ipc.port", f"{actual_port}\n")
    except Exception:
        httpd.server_close()
        raise
    return httpd, controller, token


def main(argv: list[str] | None = None) -> int:
    _ensure_standard_fds()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(os.environ.get("UNIXNU_MUSIC_SIDECAR_DIR", Path.home() / "Library/Application Support/UniXNUMusicSidecar")),
    )
    parser.add_argument("--port", type=int, default=int(os.environ.get("UNIXNU_MUSIC_SIDECAR_PORT", DEFAULT_PORT)))
    parser.add_argument("--chrome-bin", default=os.environ.get("UNIXNU_MUSIC_CHROME_BIN", CHROME_BIN_DEFAULT))
    parser.add_argument("--app-url", default=os.environ.get("APPLE_MUSIC_WEB_URL", DEFAULT_URL))
    args = parser.parse_args(argv)

    try:
        httpd, controller, _ = create_server(
            state_dir=args.state_dir,
            port=args.port,
            chrome_bin=args.chrome_bin,
            app_url=args.app_url,
            external_cdp_http=os.environ.get("UNIXNU_MUSIC_SIDECAR_CDP_URL"),
        )
    except OSError:
        # Another instance is already bound on 127.0.0.1:port.
        return 0

    def _stop(_signum, _frame):
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGHUP, _stop)
    try:
        httpd.serve_forever(poll_interval=0.25)
    finally:
        httpd.server_close()
        controller.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
