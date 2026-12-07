// SPDX-License-Identifier: BSD-2-Clause-Patent
// In-process native FairPlay Streaming (Phase B) playback controller for MusicBridge.
// Uses unixnu-corefp-helper (Android libCoreLSKD.so KD* IPC) for SPC/CKC/sample decryption
// and macOS AVSampleBufferAudioRenderer + AVSampleBufferRenderSynchronizer for native CoreAudio output.

#pragma once

#include "MusicEmeController.hpp"

#ifdef __OBJC__
#import <objc/objc.h>
#endif

#include <atomic>
#include <condition_variable>
#include <cstdint>
#include <deque>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

namespace unixnu::music {

struct FairPlayConfig {
    std::string corefpSocketPath = "/private/var/run/unixnu-corefp-helper.sock";
    std::string logPath;
    // "auto" (default: prefer highest-bitrate stereo AAC, fallback ALAC), "aac", or "lossless" (prefer stereo ALAC).
    std::string qualityPreference = "auto";
    std::string testCertUrl;
    std::string testKsmHttpUrl;
    double bufferAheadSec = 24.0;
    double httpTimeoutSec = 15.0;
    bool disableAudioOutputForTesting = false;
};

struct FairPlayTrackRequest {
    std::string adamId;
    std::string hlsUrl;
    std::string certUrl;
    std::string ksmUrl;
    int64_t keyServerProtocolType = 0;
    bool isStoreKeyServer = true;
    double durationSec = 0.0;
    double startTimeSec = 0.0;
    bool play = true;
    double volume = 1.0;
#ifdef __OBJC__
    id storeRequestContext = nullptr;
#endif
};

// ---------------------------------------------------------------------------
// Pure HLS m3u8 + fMP4 parser types (exposed for deterministic host unit tests)
// ---------------------------------------------------------------------------

struct M3u8Variant {
    std::string url;
    std::string codecs;
    std::string channels;
    std::string name;
    std::string groupId;
    uint64_t bandwidth = 0;
    bool isDefault = false;
    bool isAudioMedia = false;
};

struct M3u8ByteRange {
    bool valid = false;
    uint64_t offset = 0;
    uint64_t length = 0;
};

struct M3u8KeyInfo {
    std::string method;
    std::string uri;
    std::string keyFormat;
    std::string keyFormatVersions;
    std::vector<uint8_t> iv;
};

struct M3u8InitMap {
    bool valid = false;
    std::string url;
    M3u8ByteRange range;
};

struct M3u8Segment {
    std::string url;
    M3u8ByteRange range;
    double durationSec = 0.0;
    double startSec = 0.0;
    M3u8InitMap initMap;
    M3u8KeyInfo key;
};

struct M3u8Playlist {
    bool isMaster = false;
    std::vector<M3u8Variant> variants;
    std::vector<M3u8Segment> segments;
    double totalDurationSec = 0.0;
};

M3u8Playlist parseM3u8Playlist(const std::string &text, const std::string &baseUrl);
int selectBestM3u8Variant(const std::vector<M3u8Variant> &variants, const std::string &qualityPref);

struct Fmp4InitInfo {
    uint32_t origFormat = 0;       // FourCC, e.g. 'mp4a' or 'alac'
    uint32_t schemeType = 0;       // FourCC, e.g. 'cbc2', 'cbcs', or 0 (clear)
    uint32_t mdhdTimescale = 44100;
    uint32_t trexDefaultDuration = 0;
    uint32_t trexDefaultSize = 0;
    uint16_t audioChannels = 2;
    uint32_t audioSampleRate = 44100;
    uint8_t defaultIvSize = 0;
    uint8_t defaultCryptBlocks = 0;
    uint8_t defaultSkipBlocks = 0;
    std::vector<uint8_t> defaultConstantIv;
    std::vector<uint8_t> esdsCookie; // raw ES_Descriptor bytes (starting at tag 0x03)
    std::vector<uint8_t> alacCookie; // raw 24-byte ALACSpecificConfig
};

struct Fmp4Sample {
    size_t offset = 0;
    uint32_t size = 0;
    uint32_t durationTicks = 0;
    int64_t ptsTicks = 0;
};

struct Fmp4SegmentInfo {
    bool hasTfdt = false;
    uint64_t firstTfdtTicks = 0;
    std::vector<Fmp4Sample> samples;
};

bool parseFmp4InitSegment(const uint8_t *data, size_t len, Fmp4InitInfo *out);
bool parseFmp4MediaSegment(const uint8_t *data, size_t len, const Fmp4InitInfo &initInfo, Fmp4SegmentInfo *out);

// Probe unixnu-corefp-helper Unix socket via OP_STATUS to check whether kd_fps_decrypt is ready.
bool probeCoreFpFairPlayAvailable(const std::string &socketPath, double timeoutSec = 0.8);

class MusicFairPlayController {
public:
    explicit MusicFairPlayController(FairPlayConfig config);
    ~MusicFairPlayController();

    MusicFairPlayController(const MusicFairPlayController &) = delete;
    MusicFairPlayController &operator=(const MusicFairPlayController &) = delete;

    void setAppFinishedLaunching(bool launched);
    bool appFinishedLaunching() const noexcept { return appFinishedLaunching_.load(std::memory_order_acquire); }

    void warmup();
    void loadPlay(const FairPlayTrackRequest &req);
    void play();
    void pause();
    void seek(double timeSec);
    void setVolume(double volume);
    void stop();

    EmeStateSnapshot getState() const;
    void shutdownSyncForTermination() noexcept;
    void shutdown();

    // Testing counters:
    uint64_t decryptedSamplesCountForTesting() const noexcept {
        return decryptedSamplesCount_.load(std::memory_order_acquire);
    }
    uint64_t enqueuedSamplesCountForTesting() const noexcept {
        return enqueuedSamplesCount_.load(std::memory_order_acquire);
    }
    std::string lastCodecForTesting() const;

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;

    FairPlayConfig config_;
    std::atomic<bool> appFinishedLaunching_{false};
    std::atomic<uint64_t> decryptedSamplesCount_{0};
    std::atomic<uint64_t> enqueuedSamplesCount_{0};
};

} // namespace unixnu::music
