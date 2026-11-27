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


if __name__ == "__main__":
    unittest.main()
