#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Build and stage the macOS Music.app in-process EME+MSE playback bridge dylib."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess

ROOT = Path(__file__).resolve().parent


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("target", choices=("macos27",))
    args = parser.parse_args()

    out = args.output.resolve()
    for sub in ("lib", "agents"):
        (out / sub).mkdir(parents=True, exist_ok=True)

    sdk = subprocess.check_output(["xcrun", "--sdk", "macosx", "--show-sdk-path"], text=True).strip()
    dylib = out / "lib/libunixnu_music_bridge.dylib"
    subprocess.run(
        [
            "xcrun",
            "--sdk",
            "macosx",
            "clang++",
            "-std=c++17",
            "-target",
            "arm64e-apple-macos27.0",
            "-isysroot",
            sdk,
            "-dynamiclib",
            "-install_name",
            "/usr/lib/libunixnu_music_bridge.dylib",
            "-Os",
            "-fobjc-arc",
            "-fvisibility=hidden",
            "-fstack-protector-strong",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-Wl,-no_inits",
            "-Wl,-fatal_warnings",
            "-framework",
            "Foundation",
            "-framework",
            "CoreFoundation",
            "-framework",
            "AVFoundation",
            "-framework",
            "CoreMedia",
            str(ROOT / "MusicBridge.mm"),
            str(ROOT / "MusicEmeController.mm"),
            str(ROOT / "MusicFairPlayController.mm"),
            "-o",
            str(dylib),
        ],
        check=True,
    )
    pagesize = os.environ.get("UNIXNU_CODESIGN_PAGESIZE", "16384").strip()
    if pagesize not in ("4096", "16384"):
        raise SystemExit(f"UNIXNU_CODESIGN_PAGESIZE must be 4096 or 16384, got {pagesize!r}")
    subprocess.run(
        [
            "codesign",
            "--force",
            "--sign",
            "-",
            "--pagesize",
            pagesize,
            "--identifier",
            "org.unixnu.music-bridge",
            str(dylib),
        ],
        check=True,
    )
    subprocess.run(["codesign", "--verify", "--strict", str(dylib)], check=True)
    detail = subprocess.run(
        ["codesign", "--display", "--verbose=4", str(dylib)],
        check=True,
        capture_output=True,
        text=True,
    ).stderr
    if not re.search(rf"^Page size={pagesize}$", detail, re.M):
        raise SystemExit(f"signed Music bridge dylib must use {pagesize}-byte pages")
    match = re.search(r"^CDHash=([0-9a-f]{40})$", detail, re.M)
    if not match:
        raise SystemExit("signed Music bridge dylib has no CDHash")

    # Stage a disabled LaunchAgent stub so persistent Data volumes that still hold the legacy
    # cd46-cd55 org.unixnu.music-sidecar.plist overwrite it cleanly on boot instead of running Python.
    agent_plist = out / "agents/org.unixnu.music-sidecar.plist"
    agent_plist.write_bytes(
        plistlib.dumps(
            {
                "Label": "org.unixnu.music-sidecar",
                "RunAtLoad": False,
                "ProgramArguments": ["/usr/bin/true"],
            },
            fmt=plistlib.FMT_XML,
        )
    )

    report = {
        "built": True,
        "target": args.target,
        "cdhash": match[1],
        "files": {
            "lib/libunixnu_music_bridge.dylib": hashlib.sha256(dylib.read_bytes()).hexdigest(),
            "Library/LaunchAgents/org.unixnu.music-sidecar.plist": hashlib.sha256(agent_plist.read_bytes()).hexdigest(),
        },
    }
    (out / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
