#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Unit tests for unixnu_music_sidecar (auth, profile seeding, and CDP MusicKit control)."""
from __future__ import annotations

import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import struct
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[2]
SIDECAR_PATH = ROOT / "scripts/music-bridge/unixnu_music_sidecar.py"
SPEC = importlib.util.spec_from_file_location("unixnu_music_sidecar", SIDECAR_PATH)
assert SPEC and SPEC.loader
SIDECAR = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SIDECAR)


class MockCDPServer:
    """Loopback HTTP + RFC 6455 WebSocket mock emulating Chrome DevTools + MusicKit JS."""

    def __init__(self):
        self.lock = threading.Lock()
        self.authorized = True
        self.playback_state = 0
        # True playhead (the media element clock). MusicKit's currentPlaybackTime is reported rounded to
        # whole seconds, as on hardware; media_time "auto" mirrors current_time, None means no element.
        self.current_time = 0.0
        self.media_time: float | str | None = "auto"
        self.duration = 212.5
        self.volume = 1.0
        self.now_playing_id = ""
        self.commands: list[str] = []
        self.pings_answered = 0
        # GeoIP redirect of a US subscriber opening beta.music.apple.com/ from mainland China.
        self.location_url = "https://beta.music.apple.com/cn/home"
        self.account_storefront = "us"
        self.preview_only = True
        # Values location.href returns before the document commits (e.g. "about:blank" on a cold launch).
        self.location_script: list[str] = []
        self.location_polls = 0
        # The next hang_evals Runtime.evaluate replies are delayed by hang_seconds (a busy renderer).
        self.hang_evals = 0
        self.hang_seconds = 0.0
        self.hang_match = ""  # only delay expressions containing this text (empty: any)
        self.ws_connections = 0
        # window.__unixnuLoad as the page would hold it after a queue load was started.
        self.load: dict | None = None
        self.load_status = "ok"
        self.load_error = ""
        self._stop = threading.Event()

        self._ws_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._ws_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._ws_sock.bind(("127.0.0.1", 0))
        self._ws_sock.listen(4)
        self.ws_port = self._ws_sock.getsockname()[1]

        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):  # noqa: N802
                if self.path == "/json":
                    body = json.dumps([
                        {
                            "type": "page",
                            "url": "https://beta.music.apple.com/",
                            "webSocketDebuggerUrl": f"ws://127.0.0.1:{parent.ws_port}/devtools/page/1",
                        }
                    ]).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

        self._http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http_port = self._http.server_address[1]
        self._http_thread = threading.Thread(target=self._http.serve_forever, daemon=True)
        self._ws_thread = threading.Thread(target=self._accept_ws, daemon=True)
        self._http_thread.start()
        self._ws_thread.start()

    @property
    def http_url(self) -> str:
        return f"http://127.0.0.1:{self.http_port}"

    def close(self) -> None:
        self._stop.set()
        self._http.shutdown()
        self._http.server_close()
        try:
            self._ws_sock.close()
        except OSError:
            pass

    def _accept_ws(self) -> None:
        self._ws_sock.settimeout(0.3)
        while not self._stop.is_set():
            try:
                conn, _ = self._ws_sock.accept()
            except (TimeoutError, socket.timeout):  # distinct classes on Python 3.9 (the tablet's python3)
                continue
            except OSError:
                break
            threading.Thread(target=self._serve_ws, args=(conn,), daemon=True).start()

    def _send_ws_frame(self, conn: socket.socket, opcode: int, payload: bytes) -> None:
        header = bytearray([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header.append(n)
        elif n < 65536:
            header.append(126)
            header.extend(struct.pack("!H", n))
        else:
            header.append(127)
            header.extend(struct.pack("!Q", n))
        conn.sendall(bytes(header) + payload)

    def _recv_ws_frame(self, conn: socket.socket) -> tuple[int, bytes]:
        def rx(k: int) -> bytes:
            out = b""
            while len(out) < k:
                chunk = conn.recv(k - len(out))
                if not chunk:
                    raise EOFError
                out += chunk
            return out

        b0, b1 = rx(2)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        ln = b1 & 0x7F
        if ln == 126:
            ln = struct.unpack("!H", rx(2))[0]
        elif ln == 127:
            ln = struct.unpack("!Q", rx(8))[0]
        mask = rx(4) if masked else b""
        data = rx(ln)
        if masked:
            data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
        return opcode, data

    def _serve_ws(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(5.0)
            req = b""
            while b"\r\n\r\n" not in req:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                req += chunk
            key = ""
            for line in req.decode("latin1").splitlines():
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            accept = base64.b64encode(
                hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
            ).decode("ascii")
            conn.sendall(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode("ascii")
            )
            with self.lock:
                self.ws_connections += 1
            # Send a Ping frame right away to verify RFC 6455 Pong handling!
            self._send_ws_frame(conn, 0x9, b"ping-check")
            while not self._stop.is_set():
                opcode, data = self._recv_ws_frame(conn)
                if opcode == 0xA and data == b"ping-check":
                    with self.lock:
                        self.pings_answered += 1
                    continue
                if opcode == 0x8:
                    return
                msg = json.loads(data.decode("utf-8"))
                msg_id = msg["id"]
                if msg.get("method") == "Page.navigate":
                    url = msg.get("params", {}).get("url", "")
                    with self.lock:
                        self.location_url = url
                        route = urllib.parse.urlsplit(url).path.split("/")[1:2]
                        # The web player sets previewOnly = (route storefront != account storefront).
                        self.preview_only = (route[0] if route else "") != self.account_storefront
                        self.commands.append(f"navigate:{url}")
                    reply = {"id": msg_id, "result": {"frameId": "1"}}
                    self._send_ws_frame(conn, 0x1, json.dumps(reply).encode("utf-8"))
                    continue
                expr = msg.get("params", {}).get("expression", "")
                delay = 0.0
                with self.lock:
                    if self.hang_evals > 0 and (not self.hang_match or self.hang_match in expr):
                        self.hang_evals -= 1
                        delay = self.hang_seconds
                if delay:
                    time.sleep(delay)
                val = self._eval_js(expr)
                reply = {"id": msg_id, "result": {"result": {"type": "object", "value": val}}}
                self._send_ws_frame(conn, 0x1, json.dumps(reply).encode("utf-8"))
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _eval_js(self, expr: str):
        with self.lock:
            if "location.href" in expr:
                self.location_polls += 1
                if self.location_script:
                    return self.location_script.pop(0)
                return self.location_url
            if "account_storefront" in expr:
                route = urllib.parse.urlsplit(self.location_url).path.split("/")[1:2]
                return {
                    "authorized": self.authorized,
                    "account_storefront": self.account_storefront,
                    "route_storefront": route[0] if route else "",
                    "preview_only": self.preview_only,
                }
            if "const stateMap =" in expr:
                state_map = {0: "none", 1: "loading", 2: "playing", 3: "paused", 4: "stopped", 5: "ended", 8: "waiting"}
                state = {
                    "ready": True,
                    "authorized": self.authorized,
                    "preview_only": self.preview_only,
                    "playback_state": state_map.get(self.playback_state, "none"),
                    "mk_time": float(round(self.current_time)),
                    "media_time": self.current_time if self.media_time == "auto" else self.media_time,
                    "duration": self.duration,
                    "volume": self.volume,
                    "now_playing_id": self.now_playing_id,
                }
                # Only what the expression asks the page for (a mock that volunteers fields hides real gaps).
                if re.search(r"__unixnuLoad\b", expr):  # not __unixnuLoadedSongId
                    state["load"] = dict(self.load) if self.load else None
                if "Date.now()" in expr:
                    state["sampled_at"] = time.time()
                return state
            if "mk.setQueue" in expr:
                if not self.authorized:
                    return {"authorized": False}
                token = 0
                if "mk.previewOnly = false" in expr:
                    self.preview_only = False
                    self.commands.append("preview_only:false")
                for line in expr.splitlines():
                    line = line.strip()
                    if line.startswith("const songId ="):
                        self.now_playing_id = json.loads(line.split("=", 1)[1].rstrip(";").strip())
                    elif line.startswith("const startAt ="):
                        self.current_time = float(line.split("=", 1)[1].rstrip(";").strip())
                    elif line.startswith("mk.volume ="):
                        num = line.split("min(1,", 1)[1].split(")", 1)[0].strip()
                        self.volume = float(num)
                    elif line.startswith("const loadToken ="):
                        token = int(line.split("=", 1)[1].rstrip(";").strip())
                want_play = "const wantPlay = true" in expr
                self.playback_state = 2 if want_play else 3
                mode = "playing" if want_play else "paused"
                self.commands.append(f"load:{self.now_playing_id}@{self.current_time:.1f}:{mode}")
                self.load = {"token": token, "id": self.now_playing_id, "status": self.load_status, "error": self.load_error}
                return {"authorized": True, "started": True, "token": token}
            if "__unixnuWant" in expr and ".stop()" not in expr and self.load and self.load.get("status") == "pending":
                # The page applies play/pause/seek itself once the pending queue load settles.
                if ".seekToTime(" in expr:
                    op = "seek:" + f"{float(expr.split('seekToTime(', 1)[1].split(')', 1)[0]):.1f}"
                elif ".pause()" in expr:
                    op = "pause"
                else:
                    op = "play"
                self.commands.append(f"deferred:{op}")
                return "deferred"
            if ".pause()" in expr:
                self.playback_state = 3
                self.commands.append("pause")
                return True
            if ".play()" in expr:
                self.playback_state = 2
                self.commands.append("play")
                return True
            if ".seekToTime(" in expr:
                num = expr.split("seekToTime(", 1)[1].split(")", 1)[0]
                self.current_time = float(num)
                self.commands.append(f"seek:{self.current_time:.1f}")
                return True
            if ".volume =" in expr:
                num = expr.split(".volume =", 1)[1].split(";", 1)[0].strip()
                self.volume = float(num)
                self.commands.append(f"vol:{self.volume:.2f}")
                return True
            if ".stop()" in expr:
                self.playback_state = 4
                self.now_playing_id = ""
                self.commands.append("stop")
                return True
            return None


def _wait_until(pred, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


def _log_text(state_dir: Path) -> str:
    try:
        return (state_dir / "sidecar.log").read_text(encoding="utf-8")
    except OSError:
        return ""


class MusicSidecarTests(unittest.TestCase):
    def test_profile_seeding_copies_auth_stores_and_skips_singleton_locks(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            webapp = base / "AppleMusicWebApp"
            (webapp / "Default/Local Storage/leveldb").mkdir(parents=True)
            (webapp / "Local State").write_text('{"os_crypt":{}}', encoding="utf-8")
            (webapp / "Default/Cookies").write_bytes(b"sqlite3-cookies")
            (webapp / "Default/Local Storage/leveldb/0001.ldb").write_bytes(b"musickit-token")
            (webapp / "Default/Local Storage/leveldb/LOCK").write_bytes(b"locked")

            sidecar_prof = base / "Sidecar/chrome-profile"
            self.assertTrue(SIDECAR.seed_profile_from_webapp(sidecar_prof, webapp))
            self.assertEqual((sidecar_prof / "Default/Cookies").read_bytes(), b"sqlite3-cookies")
            self.assertEqual(
                (sidecar_prof / "Default/Local Storage/leveldb/0001.ldb").read_bytes(),
                b"musickit-token",
            )
            self.assertFalse((sidecar_prof / "Default/Local Storage/leveldb/LOCK").exists())
            # Second call is idempotent
            self.assertFalse(SIDECAR.seed_profile_from_webapp(sidecar_prof, webapp))

    def test_ipc_security_and_playback_commands_end_to_end(self):
        cdp = MockCDPServer()
        td = tempfile.TemporaryDirectory()
        state_dir = Path(td.name) / "sidecar-state"
        httpd, controller, token = SIDECAR.create_server(
            state_dir=state_dir,
            port=0,
            external_cdp_http=cdp.http_url,
        )
        srv_thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        srv_thread.start()
        port = int((state_dir / "ipc.port").read_text().strip())
        base_url = f"http://127.0.0.1:{port}"

        try:
            # Verify 0600 file mode on ipc.token
            mode = (state_dir / "ipc.token").stat().st_mode & 0o777
            self.assertEqual(mode, 0o600)

            # 1. Missing token -> 403
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"{base_url}/v1/state", timeout=2.0)
            self.assertEqual(ctx.exception.code, 403)

            # 2. Browser Origin header -> 403 even with valid token
            req = urllib.request.Request(
                f"{base_url}/v1/state",
                headers={"X-UniXNU-Token": token, "Origin": "https://evil.example"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx2:
                urllib.request.urlopen(req, timeout=2.0)
            self.assertEqual(ctx2.exception.code, 403)

            def post_cmd(payload: dict) -> dict:
                r = urllib.request.Request(
                    f"{base_url}/v1/command",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"X-UniXNU-Token": token, "Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(r, timeout=2.0) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            def get_state() -> dict:
                r = urllib.request.Request(f"{base_url}/v1/state", headers={"X-UniXNU-Token": token})
                with urllib.request.urlopen(r, timeout=2.0) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            # 3. Load and play catalog track
            post_cmd({"cmd": "load_play", "adam_id": "1440857781", "start_time": 12.5, "play": True, "volume": 0.75})
            deadline = time.monotonic() + 3.0
            state = {}
            while time.monotonic() < deadline:
                state = get_state()
                if state.get("now_playing_id") == "1440857781" and state.get("playback_state") == "playing":
                    break
                time.sleep(0.05)
            self.assertEqual(state["now_playing_id"], "1440857781")
            self.assertEqual(state["playback_state"], "playing")
            self.assertAlmostEqual(state["current_time"], 12.5, places=1)
            self.assertAlmostEqual(state["volume"], 0.75, places=2)
            self.assertGreaterEqual(cdp.pings_answered, 1)

            # 4. Seek, pause, resume, volume
            post_cmd({"cmd": "seek", "time": 88.2})
            post_cmd({"cmd": "pause"})
            post_cmd({"cmd": "volume", "volume": 0.4})
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                state = get_state()
                if state.get("playback_state") == "paused" and abs(state.get("volume", 1.0) - 0.4) < 0.02:
                    break
                time.sleep(0.05)
            self.assertEqual(state["playback_state"], "paused")
            self.assertAlmostEqual(state["current_time"], 88.2, places=1)
            self.assertAlmostEqual(state["volume"], 0.40, places=2)

            post_cmd({"cmd": "play"})
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                state = get_state()
                if state.get("playback_state") == "playing":
                    break
                time.sleep(0.05)
            self.assertEqual(state["playback_state"], "playing")

            # 5. Reject non-numeric adam_id injection attempts synchronously with HTTP 400
            with self.assertRaises(urllib.error.HTTPError) as ctx3:
                post_cmd({"cmd": "load_play", "adam_id": "123;alert(1)", "play": True})
            self.assertEqual(ctx3.exception.code, 400)

            # 6. Duplicate create_server on an already-bound port raises OSError WITHOUT overwriting ipc.token!
            with self.assertRaises(OSError):
                SIDECAR.create_server(state_dir=state_dir, port=port, external_cdp_http=cdp.http_url)
            self.assertEqual((state_dir / "ipc.token").read_text().strip(), token)
            self.assertTrue(get_state()["ok"])
        finally:
            httpd.shutdown()
            httpd.server_close()
            controller.shutdown()
            cdp.close()
            td.cleanup()


    def test_pipe_free_process_helpers_and_dead_websocket_teardown(self):
        orig_pipe = os.pipe

        def _forbid_pipe():
            raise AssertionError("os.pipe must not be called by unixnu_music_sidecar")

        os.pipe = _forbid_pipe
        try:
            cmdline = SIDECAR._read_pid_cmdline(os.getpid())
            self.assertIn("python", cmdline.lower())

            proc_ok = SIDECAR._SpawnedProcess(["/usr/bin/true"])
            self.assertEqual(proc_ok.wait(timeout=2.0), 0)
            self.assertEqual(proc_ok.poll(), 0)

            proc_sleep = SIDECAR._SpawnedProcess(["/bin/sleep", "30"])
            self.assertIsNone(proc_sleep.poll())
            proc_sleep.terminate()
            rc = proc_sleep.wait(timeout=2.0)
            self.assertNotEqual(rc, 0)
        finally:
            os.pipe = orig_pipe

        cdp = MockCDPServer()
        td = tempfile.TemporaryDirectory()
        state_dir = Path(td.name) / "sidecar-dead-ws"
        httpd, controller, _ = SIDECAR.create_server(
            state_dir=state_dir,
            port=0,
            external_cdp_http=cdp.http_url,
        )
        try:
            self.assertTrue(controller._ensure_chrome(login_window=False))
            self.assertTrue(controller.get_state()["chrome_ready"])
            # Simulate Chrome renderer / CDP socket dying mid-command; _handle_command must tear down _ws.
            controller._ws._sock.close()
            with self.assertRaises(Exception):
                controller._handle_command({"cmd": "pause"})
            self.assertIsNone(controller._ws)
            self.assertFalse(controller.get_state()["chrome_ready"])
        finally:
            httpd.server_close()
            controller.shutdown()
            cdp.close()
            td.cleanup()

    def test_child_env_drops_launchservices_identity(self):
        env = SIDECAR._child_env({
            "HOME": "/Users/u",
            "PATH": "/usr/bin:/bin",
            "LANG": "zh_CN.UTF-8",
            "__CFBundleIdentifier": "com.apple.Music",
            "XPC_SERVICE_NAME": "application.com.apple.Music.1152921500311889689",
            "XPC_FLAGS": "0x0",
            "DYLD_INSERT_LIBRARIES": "/usr/lib/libunixnu_music_bridge.dylib",
            "MallocNanoZone": "0",
        })
        self.assertEqual(env, {"HOME": "/Users/u", "PATH": "/usr/bin:/bin", "LANG": "zh_CN.UTF-8"})
        self.assertEqual(SIDECAR._child_env({"HOME": "/Users/u"})["PATH"], "/usr/bin:/bin:/usr/sbin:/sbin")

        # The spawned child really receives only the allow-listed environment.
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "env.txt"
            script = Path(td) / "dump.sh"
            script.write_text(f'#!/bin/sh\n/usr/bin/env > "{out}"\n', encoding="utf-8")
            script.chmod(0o755)
            saved = dict(os.environ)
            os.environ["__CFBundleIdentifier"] = "com.apple.Music"
            os.environ["XPC_SERVICE_NAME"] = "application.com.apple.Music.1"
            try:
                proc = SIDECAR._SpawnedProcess([str(script)])
                self.assertEqual(proc.wait(timeout=5.0), 0)
            finally:
                os.environ.clear()
                os.environ.update(saved)
            names = {line.split("=", 1)[0] for line in out.read_text(encoding="utf-8").splitlines() if "=" in line}
            self.assertNotIn("__CFBundleIdentifier", names)
            self.assertNotIn("XPC_SERVICE_NAME", names)
            self.assertIn("HOME", names)

    def test_storefront_alignment_lifts_preview_only(self):
        cdp = MockCDPServer()
        td = tempfile.TemporaryDirectory()
        state_dir = Path(td.name) / "sidecar-storefront"
        httpd, controller, _ = SIDECAR.create_server(state_dir=state_dir, port=0, external_cdp_http=cdp.http_url)
        try:
            self.assertEqual(controller._launch_url(), SIDECAR.DEFAULT_URL)
            self.assertTrue(controller._ensure_chrome(login_window=False))
            with cdp.lock:
                cmds = list(cdp.commands)
                preview = cdp.preview_only
            # /cn/home with a US subscription forces previews; the sidecar moves to /us/ once.
            self.assertEqual(cmds, ["navigate:https://beta.music.apple.com/us/search"])
            self.assertFalse(preview)
            state = controller.get_state()
            self.assertEqual(state["storefront"], "us")
            self.assertFalse(state["preview_only"])
            self.assertEqual((state_dir / "storefront").read_text(encoding="utf-8").strip(), "us")
            # Next Chrome launch opens the account storefront directly instead of the GeoIP home page.
            self.assertEqual(controller._launch_url(), "https://beta.music.apple.com/us/search")
            controller.app_url = "https://beta.music.apple.com/jp/browse"
            self.assertEqual(controller._launch_url(), "https://beta.music.apple.com/jp/browse")
            controller.app_url = SIDECAR.DEFAULT_URL

            # A web-player reset of previewOnly is overridden before every queue load.
            with cdp.lock:
                cdp.preview_only = True
            controller._handle_command({"cmd": "load_play", "adam_id": "1799868485", "play": False})
            with cdp.lock:
                cmds = list(cdp.commands)
                preview = cdp.preview_only
            self.assertIn("preview_only:false", cmds)
            self.assertIn("load:1799868485@0.0:paused", cmds)
            self.assertFalse(preview)
            # Alignment runs once per Chrome session.
            self.assertEqual(sum(c.startswith("navigate:") for c in cmds), 1)
        finally:
            httpd.server_close()
            controller.shutdown()
            cdp.close()
            td.cleanup()

    def test_poll_prefers_media_element_clock_and_reports_sample_time(self):
        # MusicKit rounds currentPlaybackTime to whole seconds (40.65 s reads as 41); the media element is exact.
        self.assertEqual(SIDECAR.pick_playback_time(41, 40.65), 40.65)
        self.assertEqual(SIDECAR.pick_playback_time(41, None), 41.0)
        self.assertEqual(SIDECAR.pick_playback_time(41, 10.0), 41.0)
        self.assertEqual(SIDECAR.pick_playback_time(None, None), 0.0)

        cdp = MockCDPServer()
        td = tempfile.TemporaryDirectory()
        state_dir = Path(td.name) / "sidecar-clock"
        httpd, controller, _ = SIDECAR.create_server(state_dir=state_dir, port=0, external_cdp_http=cdp.http_url)
        try:
            self.assertTrue(controller._ensure_chrome(login_window=False))
            with cdp.lock:
                cdp.current_time = 40.65
                cdp.playback_state = 2
                cdp.now_playing_id = "1536128950"
            before = time.time()
            controller._poll_once()
            after = time.time()
            state = controller.get_state()
            self.assertAlmostEqual(state["current_time"], 40.65, places=3)
            self.assertLessEqual(before, state["time_sampled_at"])
            self.assertLessEqual(state["time_sampled_at"], after)

            with cdp.lock:
                cdp.media_time = None
            controller._poll_once()
            self.assertEqual(controller.get_state()["current_time"], 41.0)
            with cdp.lock:
                cdp.media_time = 10.0
            controller._poll_once()
            self.assertEqual(controller.get_state()["current_time"], 41.0)
        finally:
            httpd.server_close()
            controller.shutdown()
            cdp.close()
            td.cleanup()

    def _controller(self, name: str, cdp: MockCDPServer):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        state_dir = Path(td.name) / name
        httpd, controller, _ = SIDECAR.create_server(state_dir=state_dir, port=0, external_cdp_http=cdp.http_url)
        self.addCleanup(cdp.close)
        self.addCleanup(controller.shutdown)
        self.addCleanup(httpd.server_close)
        return controller, state_dir

    def test_poll_timeout_reattaches_instead_of_relaunching(self):
        cdp = MockCDPServer()
        controller, state_dir = self._controller("sidecar-reattach", cdp)
        controller.POLL_EVAL_TIMEOUT = 0.3
        self.assertTrue(controller._ensure_chrome(login_window=False))
        with cdp.lock:
            cdp.hang_seconds = 1.0
            cdp.hang_evals = 1
        # One slow renderer reply drops only the DevTools socket; the next poll reattaches to the same page.
        self.assertTrue(_wait_until(lambda: "reattach" in _log_text(state_dir), 5.0), _log_text(state_dir))
        self.assertTrue(_wait_until(lambda: controller.get_state()["chrome_ready"], 3.0))
        with cdp.lock:
            self.assertGreaterEqual(cdp.ws_connections, 2)
        self.assertNotIn("teardown", _log_text(state_dir))

        # A page that stays unresponsive is relaunched after MAX_POLL_FAILURES consecutive failures.
        controller.MAX_POLL_FAILURES = 2
        with cdp.lock:
            cdp.hang_evals = 10**6
        self.assertTrue(_wait_until(lambda: "teardown" in _log_text(state_dir), 8.0), _log_text(state_dir))
        self.assertFalse(controller.get_state()["chrome_ready"])

    def test_failed_load_from_page_is_reported_and_retryable(self):
        cdp = MockCDPServer()
        cdp.load_status = "pending"
        controller, state_dir = self._controller("sidecar-load-error", cdp)
        self.assertTrue(controller._ensure_chrome(login_window=False))
        controller._handle_command({"cmd": "load_play", "adam_id": "1536128950", "play": True})
        self.assertEqual(controller._last_load_adam_id, "1536128950")
        with cdp.lock:
            cdp.load["status"] = "error"
            cdp.load["error"] = "MEDIA_LICENSE"
        self.assertTrue(_wait_until(lambda: "MEDIA_LICENSE" in str(controller.get_state().get("last_error")), 3.0))
        # The page no longer holds the track, so a later play/seek or a bridge resend must load it again.
        self.assertEqual(controller._last_load_adam_id, "")
        time.sleep(0.6)  # several successful polls clear `error` but keep `last_error`
        state = controller.get_state()
        self.assertIsNone(state["error"])
        self.assertIn("MEDIA_LICENSE", state["last_error"])
        self.assertGreater(state["last_error_at"], 0)
        self.assertIn("MEDIA_LICENSE", _log_text(state_dir))

    def test_stale_load_token_is_ignored(self):
        cdp = MockCDPServer()
        controller, state_dir = self._controller("sidecar-stale-token", cdp)
        self.assertTrue(controller._ensure_chrome(login_window=False))
        controller._handle_command({"cmd": "load_play", "adam_id": "1536128950", "play": True})
        with cdp.lock:
            token = cdp.load["token"]
            cdp.load = {"token": token - 1, "id": "1", "status": "error", "error": "OLD_LOAD"}
        time.sleep(0.6)
        # An older load's outcome is never reported as the current one's...
        self.assertNotIn("OLD_LOAD", str(controller.get_state().get("last_error")))
        # ...and a page that only holds an older load never ran the current kick-off: it may be reloaded.
        self.assertEqual(controller._last_load_adam_id, "")
        self.assertIn("lost", _log_text(state_dir))

    def test_initial_page_waits_for_document_commit(self):
        cdp = MockCDPServer()
        cdp.location_url = "https://beta.music.apple.com/us/search"
        cdp.location_script = ["about:blank"] * 3
        controller, state_dir = self._controller("sidecar-cold-attach", cdp)
        controller.DOC_COMMIT_WAIT_SECONDS = 3.0
        self.assertTrue(controller._ensure_chrome(login_window=False))
        with cdp.lock:
            self.assertGreaterEqual(cdp.location_polls, 4)
            self.assertFalse(any(c.startswith("navigate:") for c in cdp.commands), cdp.commands)

        # A page that never reaches music.apple.com is sent to the launch URL, not the GeoIP home page.
        (state_dir / "storefront").write_text("us\n", encoding="utf-8")
        controller.DOC_COMMIT_WAIT_SECONDS = 0.3
        with cdp.lock:
            cdp.location_script = ["about:blank"] * 1000
        controller._settle_initial_page(navigate=True)
        with cdp.lock:
            self.assertIn("navigate:https://beta.music.apple.com/us/search", cdp.commands)

    def test_play_after_session_loss_replays_desired_track(self):
        cdp = MockCDPServer()
        controller, state_dir = self._controller("sidecar-replay", cdp)
        self.assertTrue(controller._ensure_chrome(login_window=False))
        controller._handle_command({"cmd": "load_play", "adam_id": "1536128950", "start_time": 12.5, "play": False})
        controller._handle_command({"cmd": "seek", "time": 30.0})
        # Chrome lost the page (relaunched): the new page has an empty queue.
        controller._teardown_chrome("test: page lost")
        with cdp.lock:
            cdp.now_playing_id = ""
            cdp.playback_state = 0
            cdp.load = None
            cdp.commands.clear()
        controller._handle_command({"cmd": "play"})
        with cdp.lock:
            cmds = list(cdp.commands)
        # The bridge only sends `play` for a track it already loaded; the sidecar loads it again itself.
        self.assertTrue(cmds and cmds[-1] == "load:1536128950@30.0:playing", cmds)
        self.assertNotIn("play", cmds)
        self.assertIn("replay", _log_text(state_dir))
        # Every transport command is logged, so a lost play shows up in sidecar.log.
        for line in ("cmd seek 30.0", "cmd play"):
            self.assertIn(line, _log_text(state_dir))

    def test_paused_estimate_does_not_advance(self):
        cdp = MockCDPServer()
        # Keep the page loading so the poll does not re-anchor the estimate to the mock's frozen clock.
        cdp.load_status = "pending"
        controller, _ = self._controller("sidecar-estimate", cdp)
        self.assertTrue(controller._ensure_chrome(login_window=False))
        controller._handle_command({"cmd": "load_play", "adam_id": "1536128950", "start_time": 5.0, "play": True})
        time.sleep(0.3)
        controller._handle_command({"cmd": "pause"})
        paused_at = controller._estimate_desired_pos()
        self.assertGreater(paused_at, 5.2)
        time.sleep(0.3)
        self.assertAlmostEqual(controller._estimate_desired_pos(), paused_at, delta=0.05)
        controller._handle_command({"cmd": "play"})
        time.sleep(0.3)
        self.assertGreater(controller._estimate_desired_pos(), paused_at + 0.2)

    def test_pending_load_reports_loading_and_ignores_a_duplicate_load(self):
        cdp = MockCDPServer()
        cdp.load_status = "pending"
        controller, _ = self._controller("sidecar-pending", cdp)
        self.assertTrue(controller._ensure_chrome(login_window=False))
        controller._handle_command({"cmd": "load_play", "adam_id": "1536128950", "play": True})
        with cdp.lock:
            cdp.playback_state = 8  # MusicKit "waiting" while the Widevine license is fetched
            cdp.now_playing_id = "1440857781"  # still the previous track until setQueue resolves
        # The bridge resends load_play when the track differs and the sidecar is not "loading".
        self.assertTrue(_wait_until(lambda: controller.get_state()["playback_state"] == "loading", 2.0),
                        controller.get_state())
        time.sleep(0.4)
        self.assertEqual(controller.get_state()["playback_state"], "loading")
        controller._handle_command({"cmd": "load_play", "adam_id": "1536128950", "start_time": 3.0, "play": True})
        with cdp.lock:
            loads = [c for c in cdp.commands if c.startswith("load:")]
        self.assertEqual(len(loads), 1, cdp.commands)

    def test_pause_and_seek_during_a_pending_load_are_handed_to_the_page(self):
        cdp = MockCDPServer()
        cdp.load_status = "pending"
        controller, _ = self._controller("sidecar-deferred", cdp)
        self.assertTrue(controller._ensure_chrome(login_window=False))
        controller._handle_command({"cmd": "load_play", "adam_id": "1536128950", "play": True})
        controller._handle_command({"cmd": "pause"})
        controller._handle_command({"cmd": "seek", "time": 42.0})
        controller._handle_command({"cmd": "play"})
        with cdp.lock:
            cmds = list(cdp.commands)
        self.assertEqual(cmds[-3:], ["deferred:pause", "deferred:seek:42.0", "deferred:play"], cmds)
        # The kick-off script reads the latest wish when setQueue settles instead of its own snapshot.
        with cdp.lock:
            kick = [c for c in cmds if c.startswith("load:")]
        self.assertEqual(len(kick), 1)

    def test_desired_state_is_kept_when_chrome_is_unavailable(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        state_dir = Path(td.name) / "sidecar-no-chrome"
        httpd, controller, _ = SIDECAR.create_server(
            state_dir=state_dir, port=0, external_cdp_http="http://127.0.0.1:9"  # nothing listens there
        )
        self.addCleanup(controller.shutdown)
        self.addCleanup(httpd.server_close)
        controller.ATTACH_TIMEOUT = 0.3
        controller._handle_command({"cmd": "load_play", "adam_id": "1536128950", "start_time": 20.0, "play": True})
        controller._handle_command({"cmd": "pause"})
        self.assertEqual(controller._desired_adam_id, "1536128950")
        self.assertFalse(controller._desired_play)
        self.assertGreaterEqual(controller._estimate_desired_pos(), 20.0)
        # Failed launches back off instead of relaunching Chrome on every command or bridge resend.
        t0 = time.monotonic()
        self.assertFalse(controller._ensure_chrome(login_window=False))
        self.assertLess(time.monotonic() - t0, 0.2)
        self.assertIn("backing off", _log_text(state_dir))

    def test_poll_reanchors_the_wanted_position_to_chrome(self):
        cdp = MockCDPServer()
        controller, _ = self._controller("sidecar-anchor", cdp)
        self.assertTrue(controller._ensure_chrome(login_window=False))
        controller._handle_command({"cmd": "load_play", "adam_id": "1536128950", "start_time": 5.0, "play": True})
        with cdp.lock:
            cdp.current_time = 100.0  # e.g. Chrome sat buffering while the wall clock ran on
            cdp.playback_state = 2
        self.assertTrue(_wait_until(lambda: abs(controller._estimate_desired_pos() - 100.0) < 0.5, 2.0),
                        controller._estimate_desired_pos())

    def test_sample_time_comes_from_the_page(self):
        cdp = MockCDPServer()
        controller, _ = self._controller("sidecar-sample-time", cdp)
        self.assertTrue(controller._ensure_chrome(login_window=False))
        time.sleep(0.3)
        t0 = time.time()
        with cdp.lock:
            cdp.hang_seconds = 1.5
            cdp.hang_evals = 1
        # The first poll to finish after t0 + 1 s is the delayed one (the worker is blocked on it). Its sample
        # is when the page read the clock, after the delay, not the round trip's midpoint (about t0 + 0.75).
        self.assertTrue(_wait_until(lambda: controller.get_state()["updated_at"] > t0 + 1.0, 4.0))
        sampled = controller.get_state()["time_sampled_at"]
        self.assertGreater(sampled - t0, 1.3)

    def test_teardown_clears_the_reported_track(self):
        cdp = MockCDPServer()
        controller, _ = self._controller("sidecar-teardown-state", cdp)
        self.assertTrue(controller._ensure_chrome(login_window=False))
        controller._handle_command({"cmd": "load_play", "adam_id": "1536128950", "play": False})
        self.assertTrue(_wait_until(lambda: controller.get_state()["now_playing_id"] == "1536128950", 2.0))
        controller._teardown_chrome("test")
        # With the old track still reported, the bridge would see a match and never resend the load.
        state = controller.get_state()
        self.assertEqual(state["now_playing_id"], "")
        self.assertEqual(state["playback_state"], "none")

    def test_worker_recovers_the_wanted_track_after_a_teardown(self):
        cdp = MockCDPServer()
        controller, state_dir = self._controller("sidecar-recover", cdp)
        controller.POLL_EVAL_TIMEOUT = 0.3
        controller.MAX_POLL_FAILURES = 2
        self.assertTrue(controller._ensure_chrome(login_window=False))
        controller._handle_command({"cmd": "load_play", "adam_id": "1536128950", "start_time": 10.0, "play": True})
        self.assertTrue(_wait_until(lambda: controller.get_state()["now_playing_id"] == "1536128950", 2.0))
        with cdp.lock:
            cdp.hang_seconds = 0.6
            cdp.hang_evals = 2
        self.assertTrue(_wait_until(lambda: "teardown" in _log_text(state_dir), 5.0), _log_text(state_dir))
        # The worker brings Chrome back and loads the wanted track again without waiting for a command.
        self.assertTrue(_wait_until(lambda: "recovering" in _log_text(state_dir), 5.0), _log_text(state_dir))
        self.assertTrue(_wait_until(
            lambda: sum(c.startswith("load:1536128950") for c in list(cdp.commands)) >= 2, 5.0), cdp.commands)

    def test_worker_survives_an_exception_in_the_poll(self):
        cdp = MockCDPServer()
        controller, _ = self._controller("sidecar-worker", cdp)

        def boom():
            raise RuntimeError("poll exploded")

        controller._poll_once = boom
        self.assertTrue(_wait_until(lambda: "poll exploded" in str(controller.get_state().get("last_error")), 3.0))
        time.sleep(0.3)
        self.assertTrue(controller._worker.is_alive())

    def _run_page_scripts(self, steps: list[tuple[int, str]]) -> dict:
        """Run sidecar page scripts at the given millisecond offsets against a fake MusicKit in node."""
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        runner = r"""
const steps = JSON.parse(process.argv[process.argv.length - 1]);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const log = [];
const mk = {
  isAuthorized: true, playbackState: 0, volume: 1, previewOnly: true, addEventListener() {},
  async setQueue(o) { await sleep(60); log.push('setQueue:' + o.song); if (o.startPlaying) this.playbackState = 2; return { length: 1 }; },
  async play() { await sleep(80); this.playbackState = 2; log.push('play'); },
  async pause() { await sleep(20); this.playbackState = 3; log.push('pause'); },
  async seekToTime(t) { await sleep(80); log.push('seek:' + t); },
  async stop() { await sleep(20); this.playbackState = 4; log.push('stop'); },
};
globalThis.window = globalThis;
window.MusicKit = { getInstance: () => mk };
for (const [at, js] of steps) setTimeout(() => { Promise.resolve(eval(js)).catch((e) => log.push('throw:' + e)); }, at);
setTimeout(() => {
  console.log(JSON.stringify({ state: mk.playbackState, log, loaded: window.__unixnuLoadedSongId || '', load: window.__unixnuLoad || null }));
}, 800);
"""
        out = subprocess.run([node, "-e", runner, json.dumps(steps)], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout.strip().splitlines()[-1])

    def test_load_script_applies_commands_made_while_it_finishes(self):
        # Pause arriving while the load is still awaiting its seek: the old script read the wish once.
        load = SIDECAR.build_load_js("1536128950", 30.0, True, 1.0, 1)
        res = self._run_page_scripts([(0, load), (90, SIDECAR.build_transport_js("pause"))])
        self.assertEqual(res["state"], 3, res)
        self.assertEqual(res["load"]["status"], "ok", res)
        # Stop during the load cancels it: nothing keeps playing in the hidden page.
        res = self._run_page_scripts([(0, load), (20, SIDECAR.STOP_JS)])
        self.assertEqual(res["state"], 4, res)
        self.assertNotIn("play", res["log"])
        self.assertEqual(res["loaded"], "")
        # A load superseded by a newer one does nothing once its setQueue settles.
        newer = SIDECAR.build_load_js("1440857781", 0.0, True, 1.0, 2)
        res = self._run_page_scripts([(0, load), (10, newer)])
        self.assertEqual(res["loaded"], "1440857781", res)
        self.assertNotIn("seek:30", res["log"])
        self.assertEqual(res["load"]["token"], 2)
        self.assertEqual(res["load"]["status"], "ok")

    def test_recovery_needs_recent_bridge_contact_and_authorization(self):
        cdp = MockCDPServer()
        controller, state_dir = self._controller("sidecar-recover-guard", cdp)
        controller.CLIENT_CONTACT_WINDOW = 0.5
        controller.note_client_contact()
        self.assertTrue(controller._ensure_chrome(login_window=False))
        controller._handle_command({"cmd": "load_play", "adam_id": "1536128950", "play": True})
        controller._teardown_chrome("test")
        time.sleep(1.0)  # Music.app quit or crashed: no bridge has polled since
        self.assertNotIn("recovering", _log_text(state_dir))
        controller.note_client_contact()
        self.assertTrue(_wait_until(lambda: "recovering" in _log_text(state_dir), 3.0), _log_text(state_dir))
        # Not signed in (e.g. the user closed the login window): do not reopen Chrome and its window.
        self.assertTrue(_wait_until(lambda: controller.get_state()["chrome_ready"], 3.0))
        controller._teardown_chrome("test again")
        controller._update_snapshot(authorized=False)
        log_len = len(_log_text(state_dir))
        controller.note_client_contact()
        time.sleep(1.0)
        self.assertNotIn("recovering", _log_text(state_dir)[log_len:])

    def test_playback_pauses_when_the_bridge_goes_away(self):
        cdp = MockCDPServer()
        controller, _ = self._controller("sidecar-orphan", cdp)
        controller.CLIENT_CONTACT_WINDOW = 0.5
        controller.note_client_contact()
        self.assertTrue(controller._ensure_chrome(login_window=False))
        controller._handle_command({"cmd": "load_play", "adam_id": "1536128950", "play": True})
        # Music.app stopped polling (quit or crashed) while the hidden page plays on.
        self.assertTrue(_wait_until(lambda: "pause" in list(cdp.commands), 3.0), cdp.commands)
        self.assertFalse(controller._desired_play)

    def test_replay_skips_a_track_that_already_ended(self):
        cdp = MockCDPServer()
        controller, state_dir = self._controller("sidecar-ended", cdp)
        controller._desired_adam_id = "1536128950"
        controller._desired_duration = 212.5
        controller._set_desired_pos(213.0, True)
        controller._replay_desired("test")
        self.assertFalse(controller._desired_play)
        self.assertIn("already ended", _log_text(state_dir))

    def test_lost_sessions_back_off_until_a_load_succeeds(self):
        cdp = MockCDPServer()
        controller, _ = self._controller("sidecar-session-backoff", cdp)
        controller._note_session_lost()
        self.assertLessEqual(controller._relaunch_after, time.monotonic())  # the first loss relaunches at once
        controller._note_session_lost()
        self.assertGreater(controller._relaunch_after, time.monotonic() + 4.0)
        controller._load_token = 3
        controller._last_load_adam_id = "1536128950"
        controller._load_reported = ""
        controller._last_load_mono = time.monotonic()
        controller._handle_load_status({"token": 3, "id": "1536128950", "status": "ok", "error": ""})
        self.assertEqual(controller._launch_backoff, 0.0)

    def test_kickoff_timeout_adopts_the_load_the_page_started(self):
        cdp = MockCDPServer()
        cdp.load_status = "pending"
        controller, _ = self._controller("sidecar-adopt", cdp)
        controller.LOAD_KICKOFF_TIMEOUT = 0.3
        self.assertTrue(controller._ensure_chrome(login_window=False))
        with cdp.lock:
            cdp.hang_match = "mk.setQueue"
            cdp.hang_seconds = 0.8
            cdp.hang_evals = 1
        with self.assertRaises(Exception):
            controller._handle_command({"cmd": "load_play", "adam_id": "1536128950", "play": True})
        # The page did start the load after the deadline; the poll adopts it instead of a stale marker.
        self.assertTrue(_wait_until(lambda: controller._last_load_adam_id == "1536128950", 4.0))
        self.assertTrue(_wait_until(lambda: controller.get_state()["playback_state"] == "loading", 2.0))

    def test_a_page_that_lost_its_pending_load_allows_a_reload(self):
        cdp = MockCDPServer()
        cdp.load_status = "pending"
        controller, state_dir = self._controller("sidecar-lost-load", cdp)
        self.assertTrue(controller._ensure_chrome(login_window=False))
        controller._handle_command({"cmd": "load_play", "adam_id": "1536128950", "play": True})
        with cdp.lock:
            cdp.load = None  # e.g. the web player reloaded itself
        self.assertTrue(_wait_until(lambda: controller._last_load_adam_id == "", 2.0))
        self.assertIn("lost", _log_text(state_dir))

    def test_storefront_alignment_waits_for_authorization(self):
        cdp = MockCDPServer()
        cdp.authorized = False
        td = tempfile.TemporaryDirectory()
        state_dir = Path(td.name) / "sidecar-unauth"
        httpd, controller, _ = SIDECAR.create_server(state_dir=state_dir, port=0, external_cdp_http=cdp.http_url)
        try:
            self.assertTrue(controller._ensure_chrome(login_window=False))
            with cdp.lock:
                self.assertEqual(cdp.commands, [])
            self.assertFalse((state_dir / "storefront").exists())
            with cdp.lock:
                cdp.authorized = True
            controller._align_storefront()
            with cdp.lock:
                self.assertEqual(cdp.commands, ["navigate:https://beta.music.apple.com/us/search"])
        finally:
            httpd.server_close()
            controller.shutdown()
            cdp.close()
            td.cleanup()

    def test_attach_timeout_default_is_35s(self):
        self.assertEqual(SIDECAR.SidecarController.ATTACH_TIMEOUT, 35.0)

    def test_startup_auto_warm_schedules_only_when_profile_default_exists(self):
        orig_delay = SIDECAR.SidecarController.AUTO_WARM_DELAY
        SIDECAR.SidecarController.AUTO_WARM_DELAY = 0.15
        try:
            with tempfile.TemporaryDirectory() as td:
                base = Path(td)
                # 1. Without chrome-profile/Default -> no auto-warm timer.
                s1 = base / "no-profile"
                s1.mkdir()
                c1 = SIDECAR.SidecarController(state_dir=s1, chrome_bin="/nonexistent/chrome")
                self.addCleanup(c1.shutdown)
                self.assertIsNone(c1._auto_warm_timer)

                # 2. With chrome-profile/Default and no external_cdp_http -> auto-warm runs warmup.
                s2 = base / "has-profile"
                (s2 / "chrome-profile/Default").mkdir(parents=True)
                warmed = threading.Event()
                orig_ensure = SIDECAR.SidecarController._ensure_chrome

                def stub_ensure(self_ctrl, login_window=False):
                    if self_ctrl.state_dir == s2 and not login_window:
                        warmed.set()
                        return False
                    return orig_ensure(self_ctrl, login_window=login_window)

                SIDECAR.SidecarController._ensure_chrome = stub_ensure
                try:
                    c2 = SIDECAR.SidecarController(state_dir=s2, chrome_bin="/nonexistent/chrome")
                    self.addCleanup(c2.shutdown)
                    self.assertIsNotNone(c2._auto_warm_timer)
                    self.assertTrue(warmed.wait(timeout=3.0), "auto-warm did not invoke _ensure_chrome")
                finally:
                    SIDECAR.SidecarController._ensure_chrome = orig_ensure
        finally:
            SIDECAR.SidecarController.AUTO_WARM_DELAY = orig_delay

    def test_stale_preboot_command_skipped_when_newer_command_arrives_during_ensure_chrome(self):
        for newer_cmd, expected_present, expected_absent in (
            ({"cmd": "stop"}, "stop", "load:1111111111@0.0:playing"),
            ({"cmd": "pause"}, "pause", "load:1111111111@0.0:playing"),
            ({"cmd": "load_play", "adam_id": "2222222222", "start_time": 0.0, "play": False},
             "load:2222222222@0.0:paused", "load:1111111111@0.0:playing"),
        ):
            cdp = MockCDPServer()
            ctrl, state_dir = self._controller(f"sidecar-stale-{newer_cmd['cmd']}", cdp)
            in_ensure = threading.Event()
            release_ensure = threading.Event()
            orig_ensure = ctrl._ensure_chrome
            first_call = [True]

            def slow_ensure(login_window=False):
                if first_call[0]:
                    first_call[0] = False
                    in_ensure.set()
                    release_ensure.wait(timeout=5.0)
                return orig_ensure(login_window=login_window)

            ctrl._ensure_chrome = slow_ensure
            ctrl.submit_command({"cmd": "load_play", "adam_id": "1111111111", "start_time": 0.0, "play": True})
            self.assertTrue(in_ensure.wait(timeout=3.0))
            ctrl.submit_command(newer_cmd)
            release_ensure.set()

            self.assertTrue(
                _wait_until(lambda: expected_present in list(cdp.commands), 4.0),
                f"expected {expected_present} in {cdp.commands}; log={_log_text(state_dir)}",
            )
            with cdp.lock:
                cmds = list(cdp.commands)
            self.assertNotIn(expected_absent, cmds, f"stale pre-boot command leaked: {cmds}")
            self.assertIn("skipping stale pre-boot load_play", _log_text(state_dir))

    def test_build_load_js_never_starts_playing_in_set_queue_and_guards_superseded(self):
        js_play = SIDECAR.build_load_js("1536128950", 0.0, True, 1.0, 1)
        self.assertIn("startPlaying: false", js_play)
        self.assertNotIn("startPlaying: true", js_play)

        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        # 1. Verify setQueue ALWAYS gets startPlaying === false, and stop during setQueue never plays.
        runner = r"""
const steps = JSON.parse(process.argv[process.argv.length - 1]);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const log = [];
const startPlayingArgs = [];
const mk = {
  isAuthorized: true, playbackState: 0, volume: 1, previewOnly: true, addEventListener() {},
  async setQueue(o) {
    startPlayingArgs.push(o.startPlaying);
    await sleep(60);
    log.push('setQueue:' + o.song);
    if (o.startPlaying) this.playbackState = 2;
    return { length: 1 };
  },
  async play() { await sleep(40); this.playbackState = 2; log.push('play'); },
  async pause() { await sleep(20); this.playbackState = 3; log.push('pause'); },
  async seekToTime(t) { await sleep(40); log.push('seek:' + t); },
  async stop() { await sleep(20); this.playbackState = 4; log.push('stop'); },
};
globalThis.window = globalThis;
window.MusicKit = { getInstance: () => mk };
for (const [at, js] of steps) setTimeout(() => { Promise.resolve(eval(js)).catch((e) => log.push('throw:' + e)); }, at);
setTimeout(() => {
  console.log(JSON.stringify({ state: mk.playbackState, log, startPlayingArgs }));
}, 600);
"""
        load1 = SIDECAR.build_load_js("1536128950", 0.0, True, 1.0, 1)
        out = subprocess.run([node, "-e", runner, json.dumps([(0, load1), (15, SIDECAR.STOP_JS)])], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        res = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertEqual(res["startPlayingArgs"], [False], res)
        self.assertNotIn("play", res["log"], res)
        self.assertEqual(res["state"], 4, res)

        # 2. Superseded load whose replacement wants paused/stopped defensively pauses/stops MusicKit.
        superseded_runner = r"""
const steps = JSON.parse(process.argv[process.argv.length - 1]);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const log = [];
const mk = {
  isAuthorized: true, playbackState: 2, volume: 1, previewOnly: true, addEventListener() {},
  async setQueue(o) { await sleep(50); log.push('setQueue:' + o.song); this.playbackState = 2; return { length: 1 }; },
  async play() { this.playbackState = 2; log.push('play'); },
  async pause() { this.playbackState = 3; log.push('pause'); },
  async seekToTime(t) { log.push('seek:' + t); },
  async stop() { this.playbackState = 4; log.push('stop'); },
};
globalThis.window = globalThis;
window.MusicKit = { getInstance: () => mk };
for (const [at, js] of steps) setTimeout(() => { Promise.resolve(eval(js)).catch((e) => log.push('throw:' + e)); }, at);
setTimeout(() => { console.log(JSON.stringify({ state: mk.playbackState, log })); }, 400);
"""
        load_old = SIDECAR.build_load_js("1536128950", 0.0, True, 1.0, 1)
        supersede_paused = "window.__unixnuWant = { token: 2, play: false, pos: 0, stop: false }; window.__unixnuLoad = { token: 2, id: '2', status: 'pending', error: '' };"
        out2 = subprocess.run([node, "-e", superseded_runner, json.dumps([(0, load_old), (10, supersede_paused)])], capture_output=True, text=True, timeout=20)
        self.assertEqual(out2.returncode, 0, out2.stderr)
        res2 = json.loads(out2.stdout.strip().splitlines()[-1])
        self.assertEqual(res2["state"], 3, res2)
        self.assertIn("pause", res2["log"], res2)

        # 3. Non-zero start_time with play=True seeks AFTER mk.play() so MusicKit JS does not drop pre-play seeks.
        seek_after_play_runner = r"""
const js = JSON.parse(process.argv[process.argv.length - 1]);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const log = [];
const mk = {
  isAuthorized: true, playbackState: 0, currentPlaybackTime: 0, volume: 1, previewOnly: true, addEventListener() {},
  async setQueue(o) { await sleep(30); log.push('setQueue:' + o.song + ':' + o.startPlaying); return { length: 1 }; },
  async play() { await sleep(30); this.playbackState = 2; this.currentPlaybackTime = 0.09; log.push('play'); },
  async pause() { this.playbackState = 3; log.push('pause'); },
  async seekToTime(t) {
    // Emulate real MusicKit JS: seeks before play() are dropped when playback starts.
    if (this.playbackState === 2) { this.currentPlaybackTime = t; }
    log.push('seek:' + t + '@' + this.playbackState);
  },
  async stop() { this.playbackState = 4; log.push('stop'); },
};
globalThis.window = globalThis;
window.MusicKit = { getInstance: () => mk };
eval(js);
setTimeout(() => { console.log(JSON.stringify({ state: mk.playbackState, time: mk.currentPlaybackTime, log })); }, 400);
"""
        load_seek = SIDECAR.build_load_js("1788255157", 10.0, True, 1.0, 1)
        out3 = subprocess.run([node, "-e", seek_after_play_runner, json.dumps(load_seek)], capture_output=True, text=True, timeout=20)
        self.assertEqual(out3.returncode, 0, out3.stderr)
        res3 = json.loads(out3.stdout.strip().splitlines()[-1])
        self.assertEqual(res3["state"], 2, res3)
        self.assertAlmostEqual(res3["time"], 10.0, places=2)
        self.assertIn("play", res3["log"], res3)
        self.assertIn("seek:10@2", res3["log"], res3)
        self.assertLess(res3["log"].index("play"), res3["log"].index("seek:10@2"), res3)

        # 4. STOP arriving while mk.play() is awaiting cancels immediately before seekToTime.
        stop_during_play_runner = r"""
const steps = JSON.parse(process.argv[process.argv.length - 1]);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const log = [];
const mk = {
  isAuthorized: true, playbackState: 0, currentPlaybackTime: 0, volume: 1, previewOnly: true, addEventListener() {},
  async setQueue(o) { await sleep(30); log.push('setQueue:' + o.song); return { length: 1 }; },
  async play() { await sleep(80); this.playbackState = 2; log.push('play'); },
  async pause() { this.playbackState = 3; log.push('pause'); },
  async seekToTime(t) { log.push('seek:' + t); },
  async stop() { this.playbackState = 4; log.push('stop'); },
};
globalThis.window = globalThis;
window.MusicKit = { getInstance: () => mk };
for (const [at, js] of steps) setTimeout(() => { Promise.resolve(eval(js)).catch((e) => log.push('throw:' + e)); }, at);
setTimeout(() => { console.log(JSON.stringify({ state: mk.playbackState, log })); }, 400);
"""
        load_sp = SIDECAR.build_load_js("1788255157", 10.0, True, 1.0, 1)
        out4 = subprocess.run([node, "-e", stop_during_play_runner, json.dumps([(0, load_sp), (50, SIDECAR.STOP_JS)])], capture_output=True, text=True, timeout=20)
        self.assertEqual(out4.returncode, 0, out4.stderr)
        res4 = json.loads(out4.stdout.strip().splitlines()[-1])
        self.assertEqual(res4["state"], 4, res4)
        self.assertNotIn("seek:10", res4["log"], res4)

    def test_client_pid_exit_stops_playback_immediately_and_new_pid_clears_stale_intent(self):
        cdp = MockCDPServer()
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        state_dir = Path(td.name) / "sidecar-pid"
        httpd, controller, token = SIDECAR.create_server(
            state_dir=state_dir,
            port=0,
            external_cdp_http=cdp.http_url,
        )
        srv_thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        srv_thread.start()
        self.addCleanup(cdp.close)
        self.addCleanup(controller.shutdown)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        port = int((state_dir / "ipc.port").read_text().strip())
        base_url = f"http://127.0.0.1:{port}"

        def post_cmd(payload: dict) -> dict:
            r = urllib.request.Request(
                f"{base_url}/v1/command",
                data=json.dumps(payload).encode("utf-8"),
                headers={"X-UniXNU-Token": token, "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(r, timeout=2.0) as resp:
                return json.loads(resp.read().decode("utf-8"))

        def get_state(query: str = "") -> dict:
            r = urllib.request.Request(f"{base_url}/v1/state{query}", headers={"X-UniXNU-Token": token})
            with urllib.request.urlopen(r, timeout=2.0) as resp:
                return json.loads(resp.read().decode("utf-8"))

        # Spawn a dummy client process whose PID we control.
        dummy = subprocess.Popen(["/bin/sleep", "30"])
        self.addCleanup(lambda: (dummy.kill(), dummy.wait()) if dummy.poll() is None else None)
        post_cmd({"cmd": "load_play", "adam_id": "1440857781", "start_time": 0.0, "play": True, "client_pid": dummy.pid})
        self.assertTrue(_wait_until(lambda: get_state(f"?client_pid={dummy.pid}").get("playback_state") == "playing", 3.0))
        self.assertEqual(controller._client_pid, dummy.pid)

        # Terminate dummy client -> ESRCH must immediately stop playback (< 2 s, NOT 30 s CLIENT_CONTACT_WINDOW).
        dummy.terminate()
        dummy.wait(timeout=3.0)
        self.assertTrue(_wait_until(lambda: "stop" in list(cdp.commands), 2.5), f"cmds={cdp.commands} log={_log_text(state_dir)}")
        self.assertFalse(controller._desired_play)
        self.assertEqual(controller._desired_adam_id, "")
        self.assertEqual(controller._client_pid, 0)
        self.assertIn("exited; stopping hidden playback", _log_text(state_dir))

        # New client_pid connecting while an older PID had play intent clears stale intent and stops playback.
        dummy2 = subprocess.Popen(["/bin/sleep", "30"])
        self.addCleanup(lambda: (dummy2.kill(), dummy2.wait()) if dummy2.poll() is None else None)
        with cdp.lock:
            cdp.commands.clear()
        post_cmd({"cmd": "load_play", "adam_id": "1536128950", "start_time": 0.0, "play": True, "client_pid": dummy2.pid})
        self.assertTrue(_wait_until(lambda: controller.get_state().get("playback_state") == "playing", 3.0))
        # Different client PID polls /v1/state?client_pid=<new_pid>
        new_pid = os.getpid()
        self.assertNotEqual(new_pid, dummy2.pid)
        get_state(f"?client_pid={new_pid}")
        self.assertTrue(_wait_until(lambda: "stop" in list(cdp.commands), 2.5), f"cmds={cdp.commands}")
        self.assertFalse(controller._desired_play)
        self.assertEqual(controller._desired_adam_id, "")
        self.assertEqual(controller._client_pid, new_pid)

    def test_idle_reap_keeps_chrome_alive_while_client_pid_alive(self):
        cdp = MockCDPServer()
        ctrl, state_dir = self._controller("sidecar-idle-pid", cdp)
        self.assertTrue(ctrl._ensure_chrome(login_window=False))
        ctrl.IDLE_REAP_SECONDS = 0.05

        class AliveProc:
            pid = 999998

            def poll(self):
                return None

            def terminate(self):
                pass

            def kill(self):
                pass

            def wait(self, timeout=4.0):
                return 0

        # Simulate non-external headless Chrome sitting paused past IDLE_REAP_SECONDS.
        ctrl.external_cdp_http = None
        ctrl._proc = AliveProc()
        with cdp.lock:
            cdp.playback_state = 3  # paused
        ctrl._last_activity = time.monotonic() - 10.0
        ctrl._client_pid = os.getpid()  # alive!

        ctrl._poll_once()
        self.assertTrue(ctrl._session_open, "Chrome must stay alive while tracked client PID is alive")
        self.assertNotIn("teardown chrome: idle", _log_text(state_dir))

        # Once client PID is gone (0), idle reap tears down Chrome.
        ctrl._client_pid = 0
        ctrl._last_activity = time.monotonic() - 10.0
        ctrl._poll_once()
        self.assertFalse(ctrl._session_open, "Chrome should be reaped once idle with no live client PID")
        self.assertIn("teardown chrome: idle", _log_text(state_dir))

    def test_chrome_launch_flags_shrink_headless_rasterization_without_touching_login_window(self):
        spawned_argv: list[list[str]] = []
        orig_spawn = SIDECAR._SpawnedProcess
        orig_auto_warm = SIDECAR.SidecarController.AUTO_WARM_DELAY

        class FakeSpawnedProcess:
            pid = 424242

            def __init__(self, args: list[str]):
                spawned_argv.append(list(args))

            def poll(self):
                return 0

            def terminate(self):
                pass

            def kill(self):
                pass

            def wait(self, timeout=4.0):
                return 0

        SIDECAR._SpawnedProcess = FakeSpawnedProcess
        SIDECAR.SidecarController.AUTO_WARM_DELAY = -1.0
        try:
            with tempfile.TemporaryDirectory() as td:
                base = Path(td)
                fake_chrome = base / "Fake Chrome"
                fake_chrome.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                fake_chrome.chmod(0o755)
                state_dir = base / "sidecar-flags"
                ctrl = SIDECAR.SidecarController(state_dir=state_dir, chrome_bin=str(fake_chrome))
                self.addCleanup(ctrl.shutdown)
                ctrl.ATTACH_TIMEOUT = 0.05

                self.assertFalse(ctrl._ensure_chrome(login_window=False))
                self.assertEqual(len(spawned_argv), 1)
                headless_args = spawned_argv[0]
                self.assertIn("--headless=new", headless_args)
                self.assertIn("--window-size=520,240", headless_args)
                self.assertNotIn("--window-size=64,64", headless_args)
                ws_arg = next(a for a in headless_args if a.startswith("--window-size="))
                w_px, h_px = (int(x) for x in ws_arg.split("=", 1)[1].split(",", 1))
                # Chrome 158 --headless=new top UI bar is 500x87; <= 87 px collapses innerHeight to 0 (hidden).
                self.assertGreaterEqual(w_px, 500)
                self.assertGreater(h_px, 120)
                self.assertIn("--blink-settings=imagesEnabled=false", headless_args)
                self.assertIn("--disable-backgrounding-occluded-windows", headless_args)
                self.assertIn("--disable-renderer-backgrounding", headless_args)
                feat_arg = next(a for a in headless_args if a.startswith("--disable-features="))
                self.assertIn("MacWebContentsOcclusionChecker", feat_arg)
                self.assertNotIn("--window-size=1120,760", headless_args)

                ctrl._relaunch_after = 0.0
                ctrl._launch_backoff = 0.0
                self.assertFalse(ctrl._ensure_chrome(login_window=True))
                self.assertEqual(len(spawned_argv), 2)
                login_args = spawned_argv[1]
                self.assertNotIn("--headless=new", login_args)
                self.assertIn("--window-size=1120,760", login_args)
                self.assertNotIn("--window-size=520,240", login_args)
                self.assertFalse(any("imagesEnabled=false" in a for a in login_args), login_args)
                self.assertTrue(any(a.startswith("--app=") for a in login_args), login_args)
        finally:
            SIDECAR._SpawnedProcess = orig_spawn
            SIDECAR.SidecarController.AUTO_WARM_DELAY = orig_auto_warm

    def test_wedged_stop_or_pending_load_timeout_tears_down_and_recovers(self):
        # 1. STOP_JS timing out (MusicKit _deferredPlay deadlock) tears down Chrome instead of reattaching.
        cdp = MockCDPServer()
        ctrl, state_dir = self._controller("sidecar-wedged-stop", cdp)
        self.assertTrue(ctrl._ensure_chrome(login_window=False))
        with cdp.lock:
            cdp.hang_match = ".stop()"
            cdp.hang_seconds = 4.6
            cdp.hang_evals = 1
        ctrl._handle_command({"cmd": "stop"})
        self.assertFalse(ctrl._session_open)
        self.assertFalse(ctrl.get_state()["chrome_ready"])
        self.assertIn("teardown chrome: stop timed out", _log_text(state_dir))

        # 2. A queue load stuck in status='pending' past LOAD_PENDING_LIMIT tears down and replays automatically.
        cdp2 = MockCDPServer()
        cdp2.load_status = "pending"
        ctrl2, state_dir2 = self._controller("sidecar-wedged-load", cdp2)
        ctrl2.LOAD_PENDING_LIMIT = 0.35
        ctrl2.note_client_contact()
        self.assertTrue(ctrl2._ensure_chrome(login_window=False))
        ctrl2._handle_command({"cmd": "load_play", "adam_id": "1536128950", "start_time": 7.0, "play": True})
        # Flip mock so the relaunched load succeeds with status='ok'.
        with cdp2.lock:
            cdp2.load_status = "ok"
        self.assertTrue(
            _wait_until(lambda: "queue load 1536128950 timed out" in _log_text(state_dir2), 3.0),
            _log_text(state_dir2),
        )
        self.assertTrue(
            _wait_until(lambda: sum(c.startswith("load:1536128950") for c in list(cdp2.commands)) >= 2, 4.0),
            f"cmds={cdp2.commands} log={_log_text(state_dir2)}",
        )

    def test_real_headless_chrome_viewport_is_visible_and_opens_mediasource(self):
        chrome = Path(SIDECAR.CHROME_BIN_DEFAULT)
        if not chrome.is_file():
            self.skipTest(f"Chrome not installed at {chrome}")
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td) / "real-headless"
            ctrl = SIDECAR.SidecarController(
                state_dir=state_dir,
                chrome_bin=str(chrome),
                app_url="about:blank",
            )
            self.addCleanup(ctrl.shutdown)
            ctrl.DOC_COMMIT_WAIT_SECONDS = 0.2
            ctrl.MUSICKIT_WAIT_SECONDS = 0.2
            # _ensure_chrome navigates about:blank and fails waiting for MusicKit, so inspect right after launch+attach.
            port = ctrl._pick_free_port()
            ctrl.profile_dir.mkdir(parents=True, exist_ok=True)
            proc = SIDECAR._SpawnedProcess(ctrl._build_chrome_args(port, login_window=False))
            try:
                ctrl._proc = proc
                ctrl._cdp_http = f"http://127.0.0.1:{port}"
                self.assertTrue(ctrl._attach_ws(10.0))
                info = ctrl._ws.evaluate(
                    """(async () => {
                      const ms = new MediaSource();
                      let opened = false;
                      ms.addEventListener('sourceopen', () => { opened = true; });
                      const a = document.createElement('audio');
                      document.body.appendChild(a);
                      a.src = URL.createObjectURL(ms);
                      a.load();
                      await new Promise(r => setTimeout(r, 250));
                      return {
                        innerW: window.innerWidth,
                        innerH: window.innerHeight,
                        vis: document.visibilityState,
                        hidden: document.hidden,
                        msReady: ms.readyState,
                        opened
                      };
                    })()""",
                    timeout=5.0,
                )
            finally:
                ctrl._teardown_chrome("real-headless-test")
            self.assertGreater(info["innerW"], 0, info)
            self.assertGreater(info["innerH"], 0, info)
            self.assertEqual(info["vis"], "visible", info)
            self.assertFalse(info["hidden"], info)
            self.assertEqual(info["msReady"], "open", info)
            self.assertTrue(info["opened"], info)


if __name__ == "__main__":
    unittest.main()
