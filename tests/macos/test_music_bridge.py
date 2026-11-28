#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Host and arm64e build + end-to-end behavioral tests for MusicBridge.mm."""
from __future__ import annotations

import importlib.util
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse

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

        // 3. Foreign animated-artwork AVPlayer/AVQueuePlayer BEFORE primary AVQueuePlayer starts:
        //    must NOT poison observedPlayer (which would cause paused restore to send play=YES),
        //    must NOT mute desired volume (setMuted:YES / setVolume:0.0), and must NOT send stop!
        NSURL *localWavURL = [NSURL fileURLWithPath:localWav];
        AVQueuePlayer *foreignQueueBefore = [AVQueuePlayer queuePlayerWithItems:@[
            [AVPlayerItem playerItemWithURL:localWavURL]
        ]];
        AVPlayer *foreignPlainBefore = [AVPlayer playerWithPlayerItem:[AVPlayerItem playerItemWithURL:localWavURL]];
        [foreignQueueBefore setMuted:YES];
        [foreignQueueBefore setVolume:0.0f];
        [foreignQueueBefore play];
        [foreignQueueBefore setRate:1.0f];
        [foreignPlainBefore setMuted:YES];
        [foreignPlainBefore setVolume:0.0f];
        [foreignPlainBefore play];
        [foreignPlainBefore setRate:1.0f];
        spinRunLoop(0.15);
        [foreignPlainBefore setRate:0.0f];
        [foreignPlainBefore pause];
        [foreignPlainBefore replaceCurrentItemWithPlayerItem:nil];
        spinRunLoop(0.10);

        // 4. Paused restore on launch (_didBecomeActivePlayerItem while paused, even with foreignQueueBefore
        //    still playing at rate=1.0) must NOT auto-play until [qp play]!
        AVQueuePlayer *qp = [AVQueuePlayer queuePlayerWithItems:@[streamItem.playerItem]];
        [streamItem _didBecomeActivePlayerItem];
        spinRunLoop(0.25);

        // Tearing down the pre-existing foreign artwork player right after load_play must NOT send stop.
        [foreignQueueBefore setRate:0.0f];
        [foreignQueueBefore pause];
        [foreignQueueBefore replaceCurrentItemWithPlayerItem:nil];
        spinRunLoop(0.20);

        [qp play];
        spinRunLoop(0.35);

        MPCPlaybackEngine *eng = [[MPCPlaybackEngine alloc] init];
        [eng setRelativeVolume:0.65f];
        spinRunLoop(0.20);

        // 5. Foreign animated-artwork AVPlayer & AVQueuePlayer DURING active bridged playback:
        //    setMuted:YES, setVolume:0.0, play, setRate:1.0, setRate:0.0, pause, replaceCurrentItemWithPlayerItem:nil
        //    must send ZERO stop or volume:0 commands, and primary qp must remain active for seeks!
        AVQueuePlayer *foreignQueueDuring = [AVQueuePlayer queuePlayerWithItems:@[
            [AVPlayerItem playerItemWithURL:localWavURL]
        ]];
        AVPlayer *foreignPlainDuring = [AVPlayer playerWithPlayerItem:[AVPlayerItem playerItemWithURL:localWavURL]];
        [foreignQueueDuring setMuted:YES];
        [foreignQueueDuring setVolume:0.0f];
        [foreignQueueDuring play];
        [foreignQueueDuring setRate:1.0f];
        [foreignPlainDuring setMuted:YES];
        [foreignPlainDuring setVolume:0.0f];
        [foreignPlainDuring play];
        [foreignPlainDuring setRate:1.0f];
        spinRunLoop(0.20);
        [foreignQueueDuring setRate:0.0f];
        [foreignQueueDuring pause];
        [foreignQueueDuring replaceCurrentItemWithPlayerItem:nil];
        [foreignPlainDuring setRate:0.0f];
        [foreignPlainDuring pause];
        [foreignPlainDuring replaceCurrentItemWithPlayerItem:nil];
        spinRunLoop(0.25);

        [qp seekToTime:CMTimeMakeWithSeconds(1.4, 1000) completionHandler:^(BOOL finished) { (void)finished; }];
        spinRunLoop(0.35);

        // 6. Primary AVQueuePlayer stop paths STILL send stop:
        //    (a) Replacing active item on primary qp with a plain unbridged AVPlayerItem while playing -> stop #1
        AVPlayerItem *plainPrimaryUnbridged = [AVPlayerItem playerItemWithURL:localWavURL];
        [streamItem _didResignActivePlayerItem];
        [qp replaceCurrentItemWithPlayerItem:plainPrimaryUnbridged];
        [qp setVolume:0.0f];  // unbridged item volume=0 on primary must not clobber desired bridged volume (0.65)
        spinRunLoop(0.30);

        //    (b) Starting a second bridged item on primary qp, pausing, then clearing currentItem (nil) -> stop #2
        ITMPAVItem *streamItem2 = [[ITMPAVItem alloc] init];
        streamItem2.storeSubscriptionAdamID = 1591180619;
        streamItem2.durationFromExternalMetadata = 3.0;
        streamItem2.isHLSAsset = YES;
        streamItem2.sourceURLString = @"https://aod-ssl.itunes.apple.com/encrypted/master2.m3u8";
        [streamItem2 createAVAsset];
        [streamItem2 createAVPlayerItem];
        [qp replaceCurrentItemWithPlayerItem:streamItem2.playerItem];
        [streamItem2 _didBecomeActivePlayerItem];
        [qp play];
        spinRunLoop(0.35);
        [qp pause];
        spinRunLoop(0.25);
        [streamItem2 _didResignActivePlayerItem];
        [qp replaceCurrentItemWithPlayerItem:nil];
        spinRunLoop(0.30);

        //    (c) Switching from a third bridged item on primary qp to local unbridged ITMPAVItem -> stop #3
        ITMPAVItem *streamItem3 = [[ITMPAVItem alloc] init];
        streamItem3.storeSubscriptionAdamID = 1690729808;
        streamItem3.durationFromExternalMetadata = 3.0;
        streamItem3.isHLSAsset = YES;
        streamItem3.sourceURLString = @"https://aod-ssl.itunes.apple.com/encrypted/master3.m3u8";
        [streamItem3 createAVAsset];
        [streamItem3 createAVPlayerItem];
        [qp replaceCurrentItemWithPlayerItem:streamItem3.playerItem];
        [streamItem3 _didBecomeActivePlayerItem];
        [qp play];
        spinRunLoop(0.35);
        [streamItem3 _didResignActivePlayerItem];
        [qp replaceCurrentItemWithPlayerItem:localItem.playerItem];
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

struct UniXNUClockSyncStateC {
    double lead;
    int flags;  // bit 0: leadCheckPending, bit 1: followUpAllowed, bit 2: postPlaySyncPending
    double graceUntil;
    double cooldownUntil;
    double playingSince;
    double driftSince;
    int driftSign;
};

struct UniXNUBufferHoldStateC {
    int active;
    double targetStart;
    double sinceMono;
    double lastPinMono;
};

extern "C" void unixnu_music_bridge_clock_sync_init_for_testing(UniXNUClockSyncStateC *state);
extern "C" int unixnu_music_bridge_clock_sync_step_v2_for_testing(
    UniXNUClockSyncStateC *state, double localTime, double chromeTime, double sampleAgeSec,
    int chromePlaying, int idMatch, double nowMono, double *target);
extern "C" int unixnu_music_bridge_buffer_hold_step_for_testing(
    UniXNUBufferHoldStateC *state, int wantPlaying, int chromePlayingThisTrack, int trackEnded,
    double localTime, double nowMono, double *pinTarget);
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
    double minFreshGap;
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
    return SimResult{seeks, local - 60.0, 999.0};
}

static SimResult simulate_v2(double initialOffset, double stall, bool quantize, bool armPostPlay) {
    UniXNUClockSyncStateC st {};
    unixnu_music_bridge_clock_sync_init_for_testing(&st);
    if (armPostPlay) {
        st.flags |= 4;
    }
    double local = initialOffset, stallUntil = -1.0;
    double snapVal = 0.0, snapAt = 0.0, nextSnap = 0.0, nextPoll = 0.25;
    unsigned seed = 1;
    int seeks = 0;
    double lastFreshSeek = -100.0;
    double minFreshGap = 999.0;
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
            int wasFollowUp = ((st.flags & 1) != 0 && (st.flags & 2) != 0) ? 1 : 0;
            if (unixnu_music_bridge_clock_sync_step_v2_for_testing(&st, local, snapVal, t - snapAt, 1, 1, t, &target)) {
                ++seeks;
                int isFresh = (st.flags & 2) != 0;  // fresh realignments arm followUpAllowed (bit 1)
                if (isFresh && !wasFollowUp) {
                    if (lastFreshSeek >= 0.0) {
                        double gap = t - lastFreshSeek;
                        if (gap < minFreshGap) {
                            minFreshGap = gap;
                        }
                    }
                    lastFreshSeek = t;
                }
                local = target;
                stallUntil = t + stall;
            }
        }
    }
    return SimResult{seeks, local - 60.0, minFreshGap};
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

        // v2 clock sync simulations:
        // (a) Live-log +0.85 s startup offset + 0.55 s seek stall with postPlaySyncPending -> 1 seek, <80 ms residual.
        SimResult v2Live = simulate_v2(0.85, 0.55, false, true);
        SimResult v2Q = simulate_v2(0.0, 0.0, true, false);
        SimResult v2Heavy = simulate_v2(0.85, 1.2, false, true);
        SimResult v2Extreme = simulate_v2(2.0, 1.8, false, true);
        printf("v2 live=%d(%.3f) quant=%d heavy=%d(%.3f) extreme=%d(gap=%.2f)\n",
               v2Live.seeks, v2Live.finalOffset, v2Q.seeks, v2Heavy.seeks, v2Heavy.finalOffset,
               v2Extreme.seeks, v2Extreme.minFreshGap);
        assert(v2Live.seeks == 1 && fabs(v2Live.finalOffset) < 0.08);
        assert(v2Q.seeks == 0);
        assert(v2Heavy.seeks <= 2 && fabs(v2Heavy.finalOffset) < 0.25);
        assert(v2Extreme.minFreshGap >= 5.9);

        // (b) chromePlaying 0 -> 1 arms bit 2 (postPlaySyncPending), waits >= 0.8 s settle, aligns once if |res| > 0.18 s.
        double target = -1.0;
        UniXNUClockSyncStateC pp {};
        unixnu_music_bridge_clock_sync_init_for_testing(&pp);
        assert(unixnu_music_bridge_clock_sync_step_v2_for_testing(&pp, 10.0, 10.0, 0.0, 0, 1, 100.0, &target) == 0);
        assert((pp.flags & 4) != 0);
        // Entering playing at t=101.0 sets playingSince; within 0.8 s settle, does not fire yet.
        assert(unixnu_music_bridge_clock_sync_step_v2_for_testing(&pp, 10.85, 10.0, 0.0, 1, 1, 101.0, &target) == 0);
        assert((pp.flags & 4) != 0);
        assert(unixnu_music_bridge_clock_sync_step_v2_for_testing(&pp, 11.45, 10.6, 0.0, 1, 1, 101.6, &target) == 0);
        assert((pp.flags & 4) != 0);
        // At t=101.85 (>= 0.8 s), |residual| = 0.85 > 0.18 -> aligns once and clears bit 2.
        assert(unixnu_music_bridge_clock_sync_step_v2_for_testing(&pp, 11.70, 10.85, 0.0, 1, 1, 101.85, &target) == 1);
        assert((pp.flags & 4) == 0);
        assert(fabs(target - (10.85 + pp.lead)) < 1e-9);
        // When |residual| <= 0.18 s after settle, post-play sync clears bit 2 without seeking.
        UniXNUClockSyncStateC ppSmall {};
        unixnu_music_bridge_clock_sync_init_for_testing(&ppSmall);
        ppSmall.flags |= 4;
        assert(unixnu_music_bridge_clock_sync_step_v2_for_testing(&ppSmall, 10.10, 10.0, 0.0, 1, 1, 200.0, &target) == 0);
        assert(unixnu_music_bridge_clock_sync_step_v2_for_testing(&ppSmall, 10.95, 10.8, 0.0, 1, 1, 200.85, &target) == 0);
        assert((ppSmall.flags & 4) == 0);

        // (c) Steady-state 0.45 s threshold (0.40 s no seek, 0.50 s sustained >= 0.65 s seeks, > 1.0 s immediate).
        UniXNUClockSyncStateC ss {};
        unixnu_music_bridge_clock_sync_init_for_testing(&ss);
        assert(unixnu_music_bridge_clock_sync_step_v2_for_testing(&ss, 20.40, 20.0, 0.0, 1, 1, 300.0, &target) == 0);
        assert(unixnu_music_bridge_clock_sync_step_v2_for_testing(&ss, 21.40, 21.0, 0.0, 1, 1, 301.0, &target) == 0);
        // 0.50 s drift: starts timer at t=302.0, still below 0.65 s at t=302.5, fires at t=302.7.
        assert(unixnu_music_bridge_clock_sync_step_v2_for_testing(&ss, 22.50, 22.0, 0.0, 1, 1, 302.0, &target) == 0);
        assert(unixnu_music_bridge_clock_sync_step_v2_for_testing(&ss, 23.00, 22.5, 0.0, 1, 1, 302.5, &target) == 0);
        assert(unixnu_music_bridge_clock_sync_step_v2_for_testing(&ss, 23.20, 22.7, 0.0, 1, 1, 302.7, &target) == 1);
        // Cooldown blocks another fresh steady-state seek for 6.0 s (until 308.7), even with large drift.
        assert(unixnu_music_bridge_clock_sync_step_v2_for_testing(&ss, 25.20, 25.20, 0.0, 1, 1, 304.8, &target) == 0);
        assert(unixnu_music_bridge_clock_sync_step_v2_for_testing(&ss, 29.00, 27.00, 0.0, 1, 1, 307.0, &target) == 0);
        assert(unixnu_music_bridge_clock_sync_step_v2_for_testing(&ss, 31.00, 29.00, 0.0, 1, 1, 308.8, &target) == 1);

        // (d) Buffer hold state machine (0.5 s settle, 0.8 s min interval, > targetStart + 0.6 s pins, 20 s timeout).
        UniXNUBufferHoldStateC bh {1, 42.5, 500.0, -1.0};
        double pin = -1.0;
        // Within 0.5 s settle -> no pin even if localTime moved past +0.6 s.
        assert(unixnu_music_bridge_buffer_hold_step_for_testing(&bh, 1, 0, 0, 43.4, 500.4, &pin) == 0);
        assert(bh.active == 1);
        // Past settle, <= targetStart + 0.6 s -> no pin.
        assert(unixnu_music_bridge_buffer_hold_step_for_testing(&bh, 1, 0, 0, 43.05, 500.6, &pin) == 0);
        // Past settle, > targetStart + 0.6 s (including large runaway) -> pins back to non-zero targetStart.
        assert(unixnu_music_bridge_buffer_hold_step_for_testing(&bh, 1, 0, 0, 55.0, 500.8, &pin) == 1);
        assert(fabs(pin - 42.5) < 1e-9);
        // Min pin interval 0.8 s blocks immediate re-pin, allows at +0.85 s.
        assert(unixnu_music_bridge_buffer_hold_step_for_testing(&bh, 1, 0, 0, 43.5, 501.3, &pin) == 0);
        assert(unixnu_music_bridge_buffer_hold_step_for_testing(&bh, 1, 0, 0, 43.5, 501.65, &pin) == 1);
        assert(fabs(pin - 42.5) < 1e-9);
        // Disarms cleanly on chromePlayingThisTrack=1, wantPlaying=0, trackEnded=1, and >= 20 s timeout.
        UniXNUBufferHoldStateC bhPlay = bh;
        assert(unixnu_music_bridge_buffer_hold_step_for_testing(&bhPlay, 1, 1, 0, 44.0, 503.0, &pin) == 0 && bhPlay.active == 0);
        UniXNUBufferHoldStateC bhPause = bh;
        assert(unixnu_music_bridge_buffer_hold_step_for_testing(&bhPause, 0, 0, 0, 44.0, 503.0, &pin) == 0 && bhPause.active == 0);
        UniXNUBufferHoldStateC bhEnd = bh;
        assert(unixnu_music_bridge_buffer_hold_step_for_testing(&bhEnd, 1, 0, 1, 44.0, 503.0, &pin) == 0 && bhEnd.active == 0);
        UniXNUBufferHoldStateC bhTimeout = bh;
        assert(unixnu_music_bridge_buffer_hold_step_for_testing(&bhTimeout, 1, 0, 0, 44.0, 520.0, &pin) == 0 && bhTimeout.active == 0);

        double lead = unixnu_music_bridge_initial_seek_lead_for_testing(), grace = 0.0;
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
                final_vol = cdp.volume
            self.assertIn("load:1440857781@0.0:paused", cmds, f"expected initial paused load in {cmds}")
            self.assertNotIn("load:1440857781@0.0:playing", cmds, f"foreign artwork player poisoned paused restore: {cmds}")
            self.assertIn("play", cmds, f"expected play after [qp play] in {cmds}")
            self.assertFalse(any(c.startswith("load:999888777") for c in cmds), f"local item should not bridge: {cmds}")
            self.assertIn("vol:0.65", cmds)
            self.assertFalse(any(c.startswith("vol:0.0") for c in cmds), f"foreign artwork mute leaked to sidecar: {cmds}")
            self.assertAlmostEqual(final_vol, 0.65, places=2, msg=f"unbridged setVolume:0 clobbered volume: {cmds}")
            self.assertIn("seek:1.4", cmds, f"active bridged playback lost before seek (foreign stop?): {cmds}")
            seek_idx = cmds.index("seek:1.4")
            self.assertNotIn("stop", cmds[:seek_idx], f"spurious stop before/during foreign artwork playback: {cmds}")
            load2_idx = next((i for i, c in enumerate(cmds) if c.startswith("load:1591180619@")), -1)
            load3_idx = next((i for i, c in enumerate(cmds) if c.startswith("load:1690729808@")), -1)
            self.assertGreater(load2_idx, seek_idx, f"expected second bridged track load in {cmds}")
            self.assertGreater(load3_idx, load2_idx, f"expected third bridged track load in {cmds}")
            # Stop #1: replacing primary item with plain unbridged item (between seek:1.4 and load2)
            self.assertEqual(
                [c for c in cmds[seek_idx + 1 : load2_idx] if c == "stop"],
                ["stop"],
                f"primary replace-with-unbridged should send exactly 1 stop: {cmds}",
            )
            # Track 2: pause on primary, then Stop #2 on replaceCurrentItemWithPlayerItem:nil (between load2 and load3)
            self.assertIn("pause", cmds[load2_idx:load3_idx], f"expected pause on track 2 in {cmds}")
            self.assertEqual(
                [c for c in cmds[load2_idx:load3_idx] if c == "stop"],
                ["stop"],
                f"primary replace-with-nil should send exactly 1 stop: {cmds}",
            )
            # Track 3: Stop #3 on switching primary qp to local unbridged ITMPAVItem + Stop #4 from atexit()
            self.assertEqual(
                [c for c in cmds[load3_idx:] if c == "stop"],
                ["stop", "stop"],
                f"expected local-ITMP stop + atexit termination stop after load3: {cmds}",
            )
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
            self.assertIn("v2 live=1(", out.stdout, out.stdout)
            self.assertIn("quant=0", out.stdout, out.stdout)

    def test_client_pid_wire_protocol_termination_stop_and_delayed_warmup(self):
        wire_harness_mm = r"""
#import <AVFoundation/AVFoundation.h>
#import <CoreMedia/CoreMedia.h>
#import <Foundation/Foundation.h>
#include <assert.h>
#include <stdio.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

extern "C" void unixnu_music_bridge_install_for_testing(void);

@interface ITAVAsset : NSObject
@property (nonatomic, copy) NSString *assetURL;
@property (nonatomic, strong) AVURLAsset *avAsset;
- (void)loadAVAsset;
@end
@implementation ITAVAsset
- (AVURLAsset *)avAsset { if (!_avAsset) { [self loadAVAsset]; } return _avAsset; }
- (void)loadAVAsset {}
@end

@interface ITMPAVItem : NSObject
@property (nonatomic, assign) int64_t storeSubscriptionAdamID;
@property (nonatomic, assign) double durationFromExternalMetadata;
@property (nonatomic, assign) BOOL isHLSAsset;
@property (nonatomic, copy) NSString *sourceURLString;
@property (nonatomic, strong) ITAVAsset *itavAsset;
@property (nonatomic, strong) AVURLAsset *asset;
@property (nonatomic, strong) AVPlayerItem *playerItem;
- (void)createAVAsset;
- (void)createAVPlayerItem;
- (void)_didBecomeActivePlayerItem;
@end
@implementation ITMPAVItem
- (void)createAVAsset {
    self.itavAsset = [[ITAVAsset alloc] init];
    self.itavAsset.assetURL = self.sourceURLString;
    self.asset = [self.itavAsset avAsset];
}
- (void)createAVPlayerItem {
    self.playerItem = [AVPlayerItem playerItemWithAsset:self.asset];
}
- (void)_didBecomeActivePlayerItem {}
@end

static double monoSec(void) {
    struct timespec ts {};
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec * 1e-9;
}

static void spinRunLoop(double seconds) {
    [[NSRunLoop currentRunLoop] runUntilDate:[NSDate dateWithTimeIntervalSinceNow:seconds]];
}

int main(int argc, char **argv) {
    @autoreleasepool {
        assert(argc >= 2);
        const char *mode = argv[1];
        unixnu_music_bridge_install_for_testing();
        printf("PID=%d\n", (int)getpid());
        fflush(stdout);

        if (strcmp(mode, "wire") == 0) {
            ITMPAVItem *item = [[ITMPAVItem alloc] init];
            item.storeSubscriptionAdamID = 1440857781;
            item.durationFromExternalMetadata = 10.0;
            item.isHLSAsset = YES;
            item.sourceURLString = @"https://aod-ssl.itunes.apple.com/encrypted/master.m3u8";
            [item createAVAsset];
            [item createAVPlayerItem];
            AVQueuePlayer *qp = [AVQueuePlayer queuePlayerWithItems:@[item.playerItem]];
            [item _didBecomeActivePlayerItem];
            [qp play];
            spinRunLoop(0.65);

            double t0 = monoSec();
            [[NSNotificationCenter defaultCenter] postNotificationName:@"NSApplicationWillTerminateNotification" object:nil];
            double dt = monoSec() - t0;
            assert(dt < 0.55);
            return 0;
        }
        if (strcmp(mode, "term_down") == 0) {
            double t0 = monoSec();
            [[NSNotificationCenter defaultCenter] postNotificationName:@"NSApplicationWillTerminateNotification" object:nil];
            double dt = monoSec() - t0;
            assert(dt < 0.65);
            return 0;
        }
        if (strcmp(mode, "warmup") == 0) {
            assert(argc == 3);
            const char *doneFlag = argv[2];
            [[NSNotificationCenter defaultCenter] postNotificationName:@"NSApplicationDidFinishLaunchingNotification" object:nil];
            double deadline = monoSec() + 10.0;
            while (monoSec() < deadline) {
                if (access(doneFlag, R_OK) == 0) {
                    return 0;
                }
                spinRunLoop(0.1);
            }
            assert(access(doneFlag, R_OK) == 0);
            return 0;
        }
        return 2;
    }
}
"""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            harness_src = base / "wire_term_harness.mm"
            harness_bin = base / "wire_term_harness"
            harness_src.write_text(wire_harness_mm, encoding="utf-8")
            _compile_harness(harness_src, harness_bin)

            token = "test-wire-token-1234"
            rec_lock = threading.Lock()
            state_queries: list[str] = []
            posted_cmds: list[dict] = []
            warmup_done_flag = base / "warmup_done.flag"

            class RecorderHandler(BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def log_message(self, fmt, *args):
                    return

                def _reply(self, code: int, obj: dict):
                    body = (json.dumps(obj) + "\n").encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_GET(self):  # noqa: N802
                    if self.headers.get("X-UniXNU-Token") != token:
                        self._reply(403, {"ok": False})
                        return
                    parsed = urllib.parse.urlsplit(self.path)
                    if parsed.path != "/v1/state":
                        self._reply(404, {"ok": False})
                        return
                    with rec_lock:
                        state_queries.append(parsed.query)
                    self._reply(200, {
                        "ok": True,
                        "chrome_ready": True,
                        "authorized": True,
                        "now_playing_id": "1440857781",
                        "playback_state": "playing",
                        "current_time": 0.5,
                        "time_sampled_at": time.time(),
                    })

                def do_POST(self):  # noqa: N802
                    if self.headers.get("X-UniXNU-Token") != token:
                        self._reply(403, {"ok": False})
                        return
                    ln = int(self.headers.get("Content-Length", "0"))
                    payload = json.loads(self.rfile.read(ln).decode("utf-8"))
                    with rec_lock:
                        posted_cmds.append(payload)
                    if payload.get("cmd") == "warmup":
                        warmup_done_flag.write_text("1\n", encoding="utf-8")
                    self._reply(200, {"ok": True, "queued": payload.get("cmd")})

            httpd = ThreadingHTTPServer(("127.0.0.1", 0), RecorderHandler)
            rec_port = int(httpd.server_address[1])
            srv_thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            srv_thread.start()
            try:
                # 1. Wire protocol + synchronous termination stop
                state_dir = base / "state_wire"
                state_dir.mkdir()
                (state_dir / "ipc.port").write_text(f"{rec_port}\n", encoding="utf-8")
                (state_dir / "ipc.token").write_text(f"{token}\n", encoding="utf-8")
                env = dict(os.environ)
                env["UNIXNU_MUSIC_SIDECAR_DIR"] = str(state_dir)
                out = subprocess.run([str(harness_bin), "wire"], env=env, check=True, timeout=15.0, capture_output=True, text=True)
                harness_pid = int(out.stdout.strip().split("PID=", 1)[1].splitlines()[0])

                with rec_lock:
                    cmds = list(posted_cmds)
                    queries = list(state_queries)
                self.assertTrue(cmds, "expected /v1/command requests")
                self.assertTrue(all(c.get("client_pid") == harness_pid for c in cmds), f"missing/wrong client_pid in {cmds}")
                self.assertTrue(any(c.get("cmd") == "load_play" for c in cmds), cmds)
                self.assertEqual(cmds[-1].get("cmd"), "stop", cmds)
                self.assertTrue(queries, "expected /v1/state polls")
                self.assertTrue(all(f"client_pid={harness_pid}" in q for q in queries), queries)

                # 2. Termination against an unreachable sidecar returns <= 0.65 s and never spawns sidecar
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.bind(("127.0.0.1", 0))
                    closed_port = s.getsockname()[1]
                down_dir = base / "state_down"
                down_dir.mkdir()
                (down_dir / "ipc.port").write_text(f"{closed_port}\n", encoding="utf-8")
                (down_dir / "ipc.token").write_text(f"{token}\n", encoding="utf-8")
                canary = base / "launchctl_should_not_run.txt"
                fake_lc = base / "fake_launchctl_down"
                fake_lc.write_text(f'#!/bin/sh\necho ran > "{canary}"\n', encoding="utf-8")
                fake_lc.chmod(0o755)
                dummy_plist = base / "agent.plist"
                dummy_plist.write_text("<plist/>", encoding="utf-8")
                env_down = dict(os.environ)
                env_down["UNIXNU_MUSIC_SIDECAR_DIR"] = str(down_dir)
                env_down["UNIXNU_MUSIC_LAUNCHCTL"] = str(fake_lc)
                env_down["UNIXNU_MUSIC_SIDECAR_AGENT_PLIST"] = str(dummy_plist)
                subprocess.run([str(harness_bin), "term_down"], env=env_down, check=True, timeout=10.0)
                self.assertFalse(canary.exists(), "termination stop must not spawn sidecar")

                # 3. Delayed cold-start warmup: ipc.token appears 2.6 s after kickstart (> old 2.0 s limit)
                with rec_lock:
                    posted_cmds.clear()
                cold_dir = base / "state_cold"
                cold_dir.mkdir()
                kick_flag = base / "kickstarted.flag"
                fake_lc_warm = base / "fake_launchctl_warm"
                fake_lc_warm.write_text(f'#!/bin/sh\necho 1 > "{kick_flag}"\nexit 0\n', encoding="utf-8")
                fake_lc_warm.chmod(0o755)

                def publish_after_cold_start():
                    deadline = time.monotonic() + 6.0
                    while time.monotonic() < deadline and not kick_flag.exists():
                        time.sleep(0.05)
                    if kick_flag.exists():
                        time.sleep(2.6)
                        (cold_dir / "ipc.port").write_text(f"{rec_port}\n", encoding="utf-8")
                        (cold_dir / "ipc.token").write_text(f"{token}\n", encoding="utf-8")

                pub_thread = threading.Thread(target=publish_after_cold_start, daemon=True)
                pub_thread.start()
                env_cold = dict(os.environ)
                env_cold["UNIXNU_MUSIC_SIDECAR_DIR"] = str(cold_dir)
                env_cold["UNIXNU_MUSIC_LAUNCHCTL"] = str(fake_lc_warm)
                env_cold["UNIXNU_MUSIC_SIDECAR_AGENT_PLIST"] = str(dummy_plist)
                out_w = subprocess.run(
                    [str(harness_bin), "warmup", str(warmup_done_flag)],
                    env=env_cold,
                    check=True,
                    timeout=15.0,
                    capture_output=True,
                    text=True,
                )
                pub_thread.join(timeout=2.0)
                warm_pid = int(out_w.stdout.strip().split("PID=", 1)[1].splitlines()[0])
                with rec_lock:
                    warm_cmds = list(posted_cmds)
                self.assertTrue(
                    any(c.get("cmd") == "warmup" and c.get("client_pid") == warm_pid for c in warm_cmds),
                    f"expected delayed warmup with client_pid={warm_pid}, got {warm_cmds}",
                )
            finally:
                httpd.shutdown()
                httpd.server_close()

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
