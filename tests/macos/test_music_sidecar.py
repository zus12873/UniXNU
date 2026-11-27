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
import socket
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
            except TimeoutError:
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
                state_map = {0: "none", 1: "loading", 2: "playing", 3: "paused", 4: "stopped", 5: "ended"}
                return {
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
            if "mk.setQueue" in expr:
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
                want_play = "const wantPlay = true" in expr
                self.playback_state = 2 if want_play else 3
                mode = "playing" if want_play else "paused"
                self.commands.append(f"load:{self.now_playing_id}@{self.current_time:.1f}:{mode}")
                return {"authorized": self.authorized, "ok": True}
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


if __name__ == "__main__":
    unittest.main()
