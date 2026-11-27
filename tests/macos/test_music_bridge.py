#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Host and arm64e build + end-to-end behavioral tests for MusicBridge.mm."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[2]
TESTS_DIR = Path(__file__).resolve().parent

SIDECAR_TEST_SPEC = importlib.util.spec_from_file_location(
    "test_music_sidecar_mod", TESTS_DIR / "test_music_sidecar.py"
)
assert SIDECAR_TEST_SPEC and SIDECAR_TEST_SPEC.loader
SIDECAR_TEST = importlib.util.module_from_spec(SIDECAR_TEST_SPEC)
SIDECAR_TEST_SPEC.loader.exec_module(SIDECAR_TEST)

HARNESS_MM = r"""
#import <AVFoundation/AVFoundation.h>
#import <CoreMedia/CoreMedia.h>
#import <Foundation/Foundation.h>
#import <assert.h>

extern "C" void unixnu_music_bridge_install_for_testing(void);

@interface ITAVAsset : NSObject
@property (nonatomic, copy) NSString *assetURL;
@property (nonatomic, strong) AVURLAsset *avAsset;
@property (nonatomic, assign) int loadOriginalCount;
- (void)loadAVAsset;
@end

@implementation ITAVAsset
- (AVURLAsset *)avAsset {
    if (!_avAsset) {
        [self loadAVAsset];
    }
    return _avAsset;
}
- (void)loadAVAsset {
    self.loadOriginalCount += 1;
    if (self.assetURL.length > 0) {
        NSURL *u = [self.assetURL hasPrefix:@"/"] ? [NSURL fileURLWithPath:self.assetURL] : [NSURL URLWithString:self.assetURL];
        if (u) {
            self.avAsset = [AVURLAsset URLAssetWithURL:u options:nil];
        }
    }
}
@end

@interface ITMPAVItem : NSObject
@property (nonatomic, assign) int64_t storeSubscriptionAdamID;
@property (nonatomic, assign) int64_t storeItemInt64ID;
@property (nonatomic, assign) double durationFromExternalMetadata;
@property (nonatomic, assign) BOOL isHLSAsset;
@property (nonatomic, copy) NSString *sourceURLString;
@property (nonatomic, strong) ITAVAsset *itavAsset;
@property (nonatomic, strong) AVURLAsset *asset;
@property (nonatomic, strong) AVPlayerItem *playerItem;
@property (nonatomic, assign) int hlsSetupCalls;
@property (nonatomic, assign) int protectedPrepCalls;
- (void)setupForHLSStreaming:(id)asset contentKeyStore:(id)store isOfflineHLS:(BOOL)offline;
- (void)prepareProtectedContent;
- (void)createAVAsset;
- (void)createAVPlayerItem;
- (void)_didBecomeActivePlayerItem;
- (void)_didResignActivePlayerItem;
@end

@implementation ITMPAVItem
- (void)setupForHLSStreaming:(id)asset contentKeyStore:(id)store isOfflineHLS:(BOOL)offline {
    (void)asset; (void)store; (void)offline;
    self.hlsSetupCalls += 1;
}
- (void)prepareProtectedContent {
    self.protectedPrepCalls += 1;
}
- (void)createAVAsset {
    self.itavAsset = [[ITAVAsset alloc] init];
    self.itavAsset.assetURL = self.sourceURLString;
    AVURLAsset *a = [self.itavAsset avAsset];
    if (self.isHLSAsset) {
        [self setupForHLSStreaming:a contentKeyStore:nil isOfflineHLS:NO];
    }
    self.asset = a;
}
- (void)createAVPlayerItem {
    self.playerItem = [AVPlayerItem playerItemWithAsset:self.asset];
    if (!self.isHLSAsset) {
        [self prepareProtectedContent];
    }
}
- (void)_didBecomeActivePlayerItem {}
- (void)_didResignActivePlayerItem {}
@end

@interface MPCPlaybackEngine : NSObject
- (void)setRelativeVolume:(float)v;
@end
@implementation MPCPlaybackEngine
- (void)setRelativeVolume:(float)v { (void)v; }
@end

static void spinRunLoop(double seconds) {
    [[NSRunLoop currentRunLoop] runUntilDate:[NSDate dateWithTimeIntervalSinceNow:seconds]];
}

int main(void) {
    @autoreleasepool {
        unixnu_music_bridge_install_for_testing();

        // 1. Encrypted streaming catalog item (NSString *assetURL, matching real Music.app ABI!) -> replaced with silent local WAV, zero FairPlay HLS setup!
        ITMPAVItem *streamItem = [[ITMPAVItem alloc] init];
        streamItem.storeSubscriptionAdamID = 1440857781;
        streamItem.durationFromExternalMetadata = 3.0;
        streamItem.isHLSAsset = YES;
        streamItem.sourceURLString = @"https://aod-ssl.itunes.apple.com/encrypted/master.m3u8";
        [streamItem createAVAsset];
        [streamItem createAVPlayerItem];

        assert(streamItem.hlsSetupCalls == 0);
        assert(streamItem.protectedPrepCalls == 0);
        assert(streamItem.itavAsset.loadOriginalCount == 0);
        assert(streamItem.asset != nil);
        assert(streamItem.asset.URL.isFileURL);
        assert([streamItem.asset.URL.path containsString:@"unixnu-music-silence-"]);

        // 2. Purchased DRM-free local WAV file WITH storeItemInt64ID > 0 -> must force unbridged and play natively!
        NSString *localWav = [NSTemporaryDirectory() stringByAppendingPathComponent:@"native_local_test.wav"];
        NSMutableData *wd = [NSMutableData dataWithLength:44 + 8000];
        uint8_t *b = (uint8_t *)wd.mutableBytes;
        memcpy(b, "RIFF", 4); *(uint32_t *)(b + 4) = 36 + 8000; memcpy(b + 8, "WAVEfmt ", 8);
        *(uint32_t *)(b + 16) = 16; *(uint16_t *)(b + 20) = 1; *(uint16_t *)(b + 22) = 1;
        *(uint32_t *)(b + 24) = 8000; *(uint32_t *)(b + 28) = 8000; *(uint16_t *)(b + 32) = 1; *(uint16_t *)(b + 34) = 8;
        memcpy(b + 36, "data", 4); *(uint32_t *)(b + 40) = 8000;
        memset(b + 44, 0x80, 8000);
        [wd writeToFile:localWav atomically:YES];

        ITMPAVItem *localItem = [[ITMPAVItem alloc] init];
        localItem.storeItemInt64ID = 999888777;
        localItem.isHLSAsset = NO;
        localItem.sourceURLString = [[NSURL fileURLWithPath:localWav] absoluteString];
        [localItem createAVAsset];
        [localItem createAVPlayerItem];
        assert(localItem.itavAsset.loadOriginalCount == 1);
        assert(localItem.protectedPrepCalls == 1);
        assert([localItem.asset.URL.path isEqualToString:localWav]);

        // 3. Paused restore on launch (_didBecomeActivePlayerItem while paused) must NOT auto-play until [qp play]!
        AVQueuePlayer *qp = [AVQueuePlayer queuePlayerWithItems:@[streamItem.playerItem, localItem.playerItem]];
        [streamItem _didBecomeActivePlayerItem];
        spinRunLoop(0.25);
        [qp play];
        spinRunLoop(0.35);

        MPCPlaybackEngine *eng = [[MPCPlaybackEngine alloc] init];
        [eng setRelativeVolume:0.65f];
        [qp seekToTime:CMTimeMakeWithSeconds(1.4, 1000) completionHandler:^(BOOL finished) { (void)finished; }];
        spinRunLoop(0.35);

        [qp pause];
        spinRunLoop(0.30);

        [streamItem _didResignActivePlayerItem];
        [localItem _didBecomeActivePlayerItem];
        spinRunLoop(0.30);

        [[NSFileManager defaultManager] removeItemAtPath:localWav error:nil];
    }
    return 0;
}
"""


SPAWN_HARNESS_MM = r"""
#import <Foundation/Foundation.h>
#import <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>

extern "C" void unixnu_music_bridge_install_for_testing(void);
extern "C" void unixnu_music_bridge_spawn_sidecar_for_testing(void);

static bool waitForFile(const char *path, double seconds) {
    for (int i = 0; i < (int)(seconds * 20); ++i) {
        if (access(path, R_OK) == 0) {
            return true;
        }
        usleep(50000);
    }
    return false;
}

int main(int argc, char **argv) {
    @autoreleasepool {
        assert(argc == 3);
        const char *mode = argv[1];
        const char *record = argv[2];
        unixnu_music_bridge_install_for_testing();
        if (strcmp(mode, "kickstart") == 0) {
            unixnu_music_bridge_spawn_sidecar_for_testing();
            assert(access(record, R_OK) == 0);  // launchctl kickstart is waited for
            return 0;
        }
        // Direct-spawn fallback (no LaunchAgent): nothing may start before Music finished launching.
        unixnu_music_bridge_spawn_sidecar_for_testing();
        usleep(400000);
        assert(access(record, R_OK) != 0);
        [[NSNotificationCenter defaultCenter] postNotificationName:@"NSApplicationDidFinishLaunchingNotification" object:nil];
        unixnu_music_bridge_spawn_sidecar_for_testing();
        assert(waitForFile(record, 5.0));
    }
    return 0;
}
"""


CLOCK_HARNESS_MM = r"""
#import <Foundation/Foundation.h>
#include <assert.h>
#include <math.h>
#include <stdio.h>

extern "C" int unixnu_music_bridge_clock_sync_step_for_testing(double *lead, int *leadCheckPending, double *graceUntil,
                                                                double localTime, double chromeTime, double sampleAgeSec,
                                                                int chromePlaying, int idMatch, double nowMono,
                                                                double *target);
extern "C" double unixnu_music_bridge_initial_seek_lead_for_testing(void);
extern "C" int unixnu_music_bridge_play_state_action_for_testing(int wantPlaying, int idMatch, int sidecarLoading,
                                                                 int chromeState, double mismatchSeconds,
                                                                 double secondsSinceLastResend);
extern "C" int unixnu_music_bridge_should_resend_load_for_testing(int authorized, int idMatch, int sidecarLoading,
                                                                  int wantPlaying, double secondsSinceLastLoad);
extern "C" double unixnu_music_bridge_sample_age_for_testing(double sampledAt, double nowWall);

struct SimResult {
    int seeks;
    double finalOffset;
};

// 60 s of the bridge's 250 ms poll against sidecar samples taken every 0.20-0.28 s (as measured on hardware).
// quantize: the sample is MusicKit's whole-second currentPlaybackTime instead of the media element clock.
// stall: after each realignment seek the silent player holds still this long (about 0.55 s on hardware: the
// seek drops the player rate to 0 until SeekDidComplete and the rate is restored).
static SimResult simulate(double initialOffset, double stall, bool quantize) {
    double lead = unixnu_music_bridge_initial_seek_lead_for_testing();
    int pending = 0;
    double grace = 0.0, local = initialOffset, stallUntil = -1.0;
    double snapVal = 0.0, snapAt = 0.0, nextSnap = 0.0, nextPoll = 0.25;
    unsigned seed = 1;
    int seeks = 0;
    for (int i = 1; i <= 6000; ++i) {
        double t = i * 0.01;
        if (t >= stallUntil) {
            local += 0.01;
        }
        if (t >= nextSnap) {
            snapVal = quantize ? round(t) : t;
            snapAt = t;
            seed = seed * 1103515245u + 12345u;
            nextSnap = t + 0.20 + (double)((seed >> 8) % 80) / 1000.0;
        }
        if (t >= nextPoll) {
            nextPoll = t + 0.25;
            double target = 0.0;
            if (unixnu_music_bridge_clock_sync_step_for_testing(&lead, &pending, &grace, local, snapVal, t - snapAt, 1, 1,
                                                               t, &target)) {
                ++seeks;
                local = target;
                stallUntil = t + stall;
            }
        }
    }
    return SimResult{seeks, local - 60.0};
}

int main(void) {
    @autoreleasepool {
        SimResult q = simulate(0.0, 0.0, true), f = simulate(0.0, 0.0, false);
        // On hardware a realignment left the silent player ~0.6-0.7 s behind (the seek stall plus the restart), so the
        // old 0.6 s tolerance re-seeked about every 1.25 s, forever. Under load the lag can be longer.
        SimResult ahead = simulate(2.0, 0.7, false), behind = simulate(-2.0, 0.7, false);
        SimResult heavy = simulate(2.0, 1.2, false), qahead = simulate(2.0, 0.7, true);
        printf("seeks quantized=%d fractional=%d ahead=%d(%.2f) behind=%d(%.2f) heavy=%d(%.2f) qahead=%d(%.2f)\n", q.seeks,
               f.seeks, ahead.seeks, ahead.finalOffset, behind.seeks, behind.finalOffset, heavy.seeks, heavy.finalOffset,
               qahead.seeks, qahead.finalOffset);
        assert(q.seeks == 0);
        assert(f.seeks == 0);
        // A realignment must not cause the next one, and must end close to the sidecar clock.
        assert(ahead.seeks <= 2 && fabs(ahead.finalOffset) < 0.3);
        assert(behind.seeks <= 2 && fabs(behind.finalOffset) < 0.3);
        assert(heavy.seeks <= 2 && fabs(heavy.finalOffset) < 0.3);
        assert(qahead.seeks <= 3 && fabs(qahead.finalOffset) < 0.7);

        double lead = unixnu_music_bridge_initial_seek_lead_for_testing(), grace = 0.0, target = -1.0;
        int pending = 0;
        // Local clock 2 s ahead: realign to the sample extrapolated by its age, plus the seek lead.
        assert(unixnu_music_bridge_clock_sync_step_for_testing(&lead, &pending, &grace, 42.0, 40.0, 0.1, 1, 1, 100.0,
                                                              &target) == 1);
        assert(fabs(target - (40.1 + lead)) < 1e-9);
        assert(pending == 3 && grace > 100.0);  // lead check pending, one follow-up allowed
        // Within the grace period after a realignment, during which the local seek settles.
        assert(unixnu_music_bridge_clock_sync_step_for_testing(&lead, &pending, &grace, 42.0, 40.0, 0.1, 1, 1, 100.5,
                                                              &target) == 0);
        // The first look after the grace learns the lead from how far the seek fell short (here 0.25 s behind, within
        // the follow-up threshold, so no second seek).
        double before = lead;
        assert(unixnu_music_bridge_clock_sync_step_for_testing(&lead, &pending, &grace, 49.85, 50.0, 0.1, 1, 1, 103.0,
                                                              &target) == 0);
        assert(pending == 0 && fabs(lead - (before + 0.25)) < 1e-9);

        // Still 0.7 s short at the first look (a long stall): one follow-up seek with the learned lead, then no more.
        double hl = unixnu_music_bridge_initial_seek_lead_for_testing(), hg = 0.0;
        int hp = 0;
        assert(unixnu_music_bridge_clock_sync_step_for_testing(&hl, &hp, &hg, 42.0, 40.0, 0.1, 1, 1, 200.0, &target) == 1);
        assert(unixnu_music_bridge_clock_sync_step_for_testing(&hl, &hp, &hg, 41.9, 42.5, 0.1, 1, 1, 202.5, &target) == 1);
        assert(fabs(hl - 1.2) < 1e-9 && fabs(target - (42.6 + 1.2)) < 1e-9);
        assert(unixnu_music_bridge_clock_sync_step_for_testing(&hl, &hp, &hg, 44.6, 45.0, 0.1, 1, 1, 205.0, &target) == 0);
        // Stale or future-dated samples, paused playback and another track never move the lyric clock.
        double g0 = 0.0;
        int p0 = 0;
        assert(unixnu_music_bridge_clock_sync_step_for_testing(&lead, &p0, &g0, 42.0, 40.0, 2.0, 1, 1, 200.0, &target) == 0);
        assert(unixnu_music_bridge_clock_sync_step_for_testing(&lead, &p0, &g0, 42.0, 40.0, -0.1, 1, 1, 200.0, &target) == 0);
        assert(unixnu_music_bridge_clock_sync_step_for_testing(&lead, &p0, &g0, 42.0, 40.0, 0.1, 0, 1, 200.0, &target) == 0);
        assert(unixnu_music_bridge_clock_sync_step_for_testing(&lead, &p0, &g0, 42.0, 40.0, 0.1, 1, 0, 200.0, &target) == 0);
        // Whole-second rounding alone (40.65 s read as 41) stays inside the tolerance.
        assert(unixnu_music_bridge_clock_sync_step_for_testing(&lead, &p0, &g0, 40.65, 41.0, 0.0, 1, 1, 200.0, &target) == 0);

        // Play state: Music plays but the hidden page sits paused on the same track (a lost play) -> resend play
        // after 3 s, at most every 5 s; the reverse resends pause. chromeState: 1 playing, 2 paused/stopped.
        assert(unixnu_music_bridge_play_state_action_for_testing(1, 1, 0, 2, 3.5, 10.0) == 1);
        assert(unixnu_music_bridge_play_state_action_for_testing(1, 1, 0, 2, 2.0, 10.0) == 0);
        assert(unixnu_music_bridge_play_state_action_for_testing(1, 1, 0, 2, 3.5, 4.0) == 0);
        assert(unixnu_music_bridge_play_state_action_for_testing(0, 1, 0, 1, 3.5, 10.0) == 2);
        assert(unixnu_music_bridge_play_state_action_for_testing(1, 1, 0, 1, 9.0, 10.0) == 0);
        assert(unixnu_music_bridge_play_state_action_for_testing(1, 0, 0, 2, 9.0, 10.0) == 0);
        assert(unixnu_music_bridge_play_state_action_for_testing(1, 1, 1, 2, 9.0, 10.0) == 0);
        assert(unixnu_music_bridge_play_state_action_for_testing(0, 1, 0, 2, 9.0, 10.0) == 0);

        // Resend load_play when the sidecar holds another track and is not loading, at most every 10 s.
        assert(unixnu_music_bridge_should_resend_load_for_testing(1, 0, 0, 1, 10.5) == 1);
        assert(unixnu_music_bridge_should_resend_load_for_testing(1, 0, 1, 1, 30.0) == 0);
        assert(unixnu_music_bridge_should_resend_load_for_testing(1, 1, 0, 1, 30.0) == 0);
        assert(unixnu_music_bridge_should_resend_load_for_testing(1, 0, 0, 0, 30.0) == 0);
        assert(unixnu_music_bridge_should_resend_load_for_testing(0, 0, 0, 1, 30.0) == 0);
        assert(unixnu_music_bridge_should_resend_load_for_testing(1, 0, 0, 1, 9.9) == 0);

        // A sidecar without time_sampled_at is treated as a fresh sample rather than disabling the resync.
        assert(unixnu_music_bridge_sample_age_for_testing(0.0, 1795790000.0) == 0.0);
        assert(fabs(unixnu_music_bridge_sample_age_for_testing(1795789999.5, 1795790000.0) - 0.5) < 1e-9);
    }
    return 0;
}
"""


def _compile_harness(source: Path, binary: Path) -> None:
    sdk = subprocess.check_output(["xcrun", "--sdk", "macosx", "--show-sdk-path"], text=True).strip()
    subprocess.run(
        [
            "xcrun", "--sdk", "macosx", "clang++", "-std=c++17", "-isysroot", sdk, "-O1", "-g",
            "-fsanitize=address,undefined", "-fno-sanitize-recover=all", "-fobjc-arc",
            "-Wall", "-Wextra", "-Werror",
            "-framework", "Foundation", "-framework", "CoreFoundation",
            "-framework", "AVFoundation", "-framework", "CoreMedia",
            str(ROOT / "scripts/music-bridge/MusicBridge.mm"), str(source), "-o", str(binary),
        ],
        check=True,
    )


class MusicBridgeTests(unittest.TestCase):
    def test_arm64e_packaging_and_4k_signature(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "staged"
            subprocess.run(
                [sys.executable, str(ROOT / "scripts/music-bridge/build.py"), str(out), "macos27"],
                check=True,
            )
            report = json.loads((out / "report.json").read_text(encoding="utf-8"))
            self.assertTrue(report["built"])
            self.assertRegex(report["cdhash"], r"^[0-9a-f]{40}$")
            self.assertTrue((out / "lib/libunixnu_music_bridge.dylib").is_file())
            self.assertTrue((out / "bin/unixnu-music-sidecar").is_file())
            self.assertTrue((out / "agents/org.unixnu.music-sidecar.plist").is_file())

    def test_objc_runtime_bridge_with_avqueueplayer_and_sidecar(self):
        cdp = SIDECAR_TEST.MockCDPServer()
        td = tempfile.TemporaryDirectory()
        base = Path(td.name)
        state_dir = base / "sidecar"
        httpd, controller, _ = SIDECAR_TEST.SIDECAR.create_server(
            state_dir=state_dir,
            port=0,
            external_cdp_http=cdp.http_url,
        )
        srv_thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        srv_thread.start()

        try:
            harness_src = base / "harness.mm"
            harness_bin = base / "harness"
            harness_src.write_text(HARNESS_MM, encoding="utf-8")
            sdk = subprocess.check_output(["xcrun", "--sdk", "macosx", "--show-sdk-path"], text=True).strip()
            subprocess.run(
                [
                    "xcrun",
                    "--sdk",
                    "macosx",
                    "clang++",
                    "-std=c++17",
                    "-isysroot",
                    sdk,
                    "-O1",
                    "-g",
                    "-fsanitize=address,undefined",
                    "-fno-sanitize-recover=all",
                    "-fobjc-arc",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    "-framework",
                    "Foundation",
                    "-framework",
                    "CoreFoundation",
                    "-framework",
                    "AVFoundation",
                    "-framework",
                    "CoreMedia",
                    str(ROOT / "scripts/music-bridge/MusicBridge.mm"),
                    str(harness_src),
                    "-o",
                    str(harness_bin),
                ],
                check=True,
            )
            env = dict(os.environ)
            env["UNIXNU_MUSIC_SIDECAR_DIR"] = str(state_dir)
            subprocess.run([str(harness_bin)], env=env, check=True, timeout=15.0)

            with cdp.lock:
                cmds = list(cdp.commands)
            self.assertIn("load:1440857781@0.0:paused", cmds, f"expected initial paused load in {cmds}")
            self.assertIn("play", cmds, f"expected play after [qp play] in {cmds}")
            self.assertFalse(any(c.startswith("load:999888777") for c in cmds), f"local item should not bridge: {cmds}")
            self.assertIn("vol:0.65", cmds)
            self.assertIn("seek:1.4", cmds)
            self.assertIn("pause", cmds)
            self.assertIn("stop", cmds)
        finally:
            httpd.shutdown()
            httpd.server_close()
            controller.shutdown()
            cdp.close()
            td.cleanup()

    def test_clock_sync_and_load_resend_rules(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            harness_src = base / "clock_harness.mm"
            harness_bin = base / "clock_harness"
            harness_src.write_text(CLOCK_HARNESS_MM, encoding="utf-8")
            _compile_harness(harness_src, harness_bin)
            out = subprocess.run([str(harness_bin)], check=True, timeout=30.0, capture_output=True, text=True)
            self.assertIn("seeks quantized=0 fractional=0", out.stdout, out.stdout)

    def test_sidecar_starts_outside_music_job_with_scrubbed_env(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            harness_src = base / "spawn_harness.mm"
            harness_bin = base / "spawn_harness"
            harness_src.write_text(SPAWN_HARNESS_MM, encoding="utf-8")
            _compile_harness(harness_src, harness_bin)

            def recorder(name: str, record: Path) -> Path:
                script = base / name
                script.write_text(
                    f'#!/bin/sh\n{{ echo "ARGS $*"; /usr/bin/env; }} > "{record}.tmp" && /bin/mv "{record}.tmp" "{record}"\n',
                    encoding="utf-8",
                )
                script.chmod(0o755)
                return script

            def parse(record: Path) -> tuple[str, set[str]]:
                lines = record.read_text(encoding="utf-8").splitlines()
                args = lines[0][len("ARGS "):]
                names = {line.split("=", 1)[0] for line in lines[1:] if "=" in line}
                return args, names

            music_env = dict(os.environ)
            music_env.update({
                "UNIXNU_MUSIC_SIDECAR_DIR": str(base / "state"),
                "__CFBundleIdentifier": "com.apple.Music",
                "XPC_SERVICE_NAME": "application.com.apple.Music.1152921500311889689",
            })

            # 1. With the LaunchAgent installed, the sidecar is started by launchd (its own job).
            plist = base / "org.unixnu.music-sidecar.plist"
            plist.write_text("<plist/>", encoding="utf-8")
            ks_record = base / "kickstart.txt"
            env = dict(music_env)
            env["UNIXNU_MUSIC_LAUNCHCTL"] = str(recorder("launchctl", ks_record))
            env["UNIXNU_MUSIC_SIDECAR_AGENT_PLIST"] = str(plist)
            subprocess.run([str(harness_bin), "kickstart", str(ks_record)], env=env, check=True, timeout=30.0)
            args, names = parse(ks_record)
            self.assertEqual(args, f"kickstart gui/{os.getuid()}/org.unixnu.music-sidecar")
            self.assertNotIn("__CFBundleIdentifier", names)
            self.assertNotIn("XPC_SERVICE_NAME", names)
            self.assertIn("HOME", names)
            self.assertIn("UNIXNU_MUSIC_SIDECAR_DIR", names)

            # 2. Without it, the direct child waits for didFinishLaunching and gets the scrubbed env.
            py_record = base / "python.txt"
            script = base / "sidecar.py"
            script.write_text("# sidecar\n", encoding="utf-8")
            env = dict(music_env)
            env["UNIXNU_MUSIC_SIDECAR_AGENT_PLIST"] = str(base / "missing.plist")
            env["UNIXNU_MUSIC_PYTHON3"] = str(recorder("python3", py_record))
            env["UNIXNU_MUSIC_SIDECAR_SCRIPT"] = str(script)
            subprocess.run([str(harness_bin), "direct", str(py_record)], env=env, check=True, timeout=30.0)
            args, names = parse(py_record)
            self.assertEqual(args, str(script))
            self.assertNotIn("__CFBundleIdentifier", names)
            self.assertNotIn("XPC_SERVICE_NAME", names)
            self.assertIn("HOME", names)


if __name__ == "__main__":
    unittest.main()
