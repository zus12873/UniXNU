// SPDX-License-Identifier: BSD-2-Clause-Patent
// Owner runtime bridge for stock macOS Music.app on boards without Apple SEP hardware.
// Replaces FairPlay-encrypted catalog HLS assets on ITMPAVItem with local DRM-free silent
// PCM assets of matching duration so native lyrics, queue, and Now Playing clocks run
// natively while actual audio playback is synchronized with unixnu-music-sidecar (Widevine L3).

#import <AVFoundation/AVFoundation.h>
#import <CoreFoundation/CoreFoundation.h>
#import <CoreMedia/CoreMedia.h>
#import <Foundation/Foundation.h>
#import <dispatch/dispatch.h>
#import <objc/message.h>
#import <objc/runtime.h>

#include <arpa/inet.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <netinet/in.h>
#include <os/lock.h>
#include <os/log.h>
#include <spawn.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/wait.h>
#include <unistd.h>

#include <algorithm>
#include <atomic>
#include <string>
#include <vector>

extern char **environ;

namespace {

const void *kBridgedAdamIDKey = &kBridgedAdamIDKey;
const void *kBridgedDurationKey = &kBridgedDurationKey;

thread_local __unsafe_unretained NSURL *tl_silentAssetOverrideURL = nil;
thread_local bool tl_forceUnbridged = false;
thread_local int tl_internalSeekDepth = 0;

struct ScopedSilentOverride {
    NSURL *held;
    __unsafe_unretained NSURL *prev;
    explicit ScopedSilentOverride(NSURL *url) : held(url), prev(tl_silentAssetOverrideURL) {
        tl_silentAssetOverrideURL = held;
        tl_forceUnbridged = false;
    }
    ~ScopedSilentOverride() {
        tl_silentAssetOverrideURL = prev;
    }
};

struct ScopedInternalSeek {
    ScopedInternalSeek() { ++tl_internalSeekDepth; }
    ~ScopedInternalSeek() { --tl_internalSeekDepth; }
};

struct UnfairLockGuard {
    os_unfair_lock *lk;
    explicit UnfairLockGuard(os_unfair_lock &l) : lk(&l) { os_unfair_lock_lock(lk); }
    ~UnfairLockGuard() { os_unfair_lock_unlock(lk); }
};

os_unfair_lock g_lock = OS_UNFAIR_LOCK_INIT;
int64_t g_activeAdamID = 0;
float g_desiredVolume = 1.0f;
bool g_lastSentPlaying = false;
bool g_hasSentPlayState = false;
double g_targetStartSec = 0.0;
double g_seekGraceUntilMono = 0.0;
double g_lastLoadSentMono = 0.0;
// Guarded by g_lock: play-state reconciliation (see playStateAction).
double g_playMismatchSinceMono = 0.0;
double g_lastPlayStateResendMono = 0.0;
double g_lastSidecarSpawnMono = 0.0;
pid_t g_spawnedSidecarPid = 0;
// Set once AppKit posts NSApplicationDidFinishLaunchingNotification, i.e. after Music checked in with
// LaunchServices and claimed the application serial number (ASN) talagentd reserved for it.
std::atomic<bool> g_appFinishedLaunching{false};
__unsafe_unretained dispatch_queue_t g_ipcQueue = nil;
__unsafe_unretained dispatch_queue_t g_pollQueue = nil;
__unsafe_unretained dispatch_source_t g_pollTimer = nil;

struct WeakState {
    __weak AVPlayerItem *activePlayerItem = nil;
    __weak AVPlayer *observedPlayer = nil;
};

WeakState &weakStateLocked() {
    static WeakState *s = new WeakState();
    return *s;
}

// Lyric clock alignment. The sidecar reports the media element clock and the wall-clock time it was sampled
// (time_sampled_at), so its playhead is extrapolated by the sample's age. Realigning means seeking Music's silent
// player, and on hardware that seek stalls the player for ~0.55 s (rate 0 until SeekDidComplete, then the rate is
// restored) and makes the lyrics view jump. With a tolerance near that stall every realignment caused the next
// one, about every 1.25 s, so the lyrics kept bouncing between lines. Realign only beyond kClockResyncThreshold,
// let the seek settle for kClockResyncGrace, and seek ahead by a lead learned from how far the last seek fell short.
constexpr double kClockResyncThreshold = 1.0;
constexpr double kClockResyncGrace = 2.0;
constexpr double kMaxSampleAge = 1.5;
constexpr double kSeekLeadInitial = 0.5;
constexpr double kSeekLeadMax = 1.2;
// After a realignment, one follow-up seek with the freshly learned lead is allowed when the first look still finds
// the clocks this far apart (e.g. a 1.2 s stall under load against the initial 0.5 s lead). Never more than one,
// so a wrong lead cannot restart the loop.
constexpr double kClockFollowUpThreshold = 0.3;
// A load the sidecar lost (relaunched Chrome, failed setQueue) is requested again at most this often.
constexpr double kLoadResendInterval = 10.0;
// Music plays but the sidecar's page is paused on the same track (or the reverse) for this long: a play or pause
// was lost on the way (e.g. it arrived while a load settled). Resend it, at most every kPlayStateResendInterval.
constexpr double kPlayStateMismatchSeconds = 3.0;
constexpr double kPlayStateResendInterval = 5.0;

struct ClockSyncState {
    double lead = kSeekLeadInitial;
    bool leadCheckPending = false;
    bool followUpAllowed = false;
    double graceUntil = 0.0;
};

// One look at the clocks. Returns true with *target when the silent player should be sought there; updates the
// grace period and, on the first look after a realignment, the learned seek lead.
bool clockSyncStep(ClockSyncState &st, double localTime, double chromeTime, double sampleAgeSec, bool chromePlaying,
                   bool idMatch, double nowMono, double *target) {
    if (!chromePlaying || !idMatch || nowMono < st.graceUntil) {
        return false;
    }
    if (!isfinite(localTime) || !isfinite(chromeTime) || chromeTime < 0.0 || !isfinite(sampleAgeSec) ||
        sampleAgeSec < 0.0 || sampleAgeSec > kMaxSampleAge) {
        return false;
    }
    double expected = chromeTime + sampleAgeSec;
    double residual = localTime - expected;
    bool followUp = false;
    if (st.leadCheckPending) {
        st.lead = std::min(kSeekLeadMax, std::max(0.0, st.lead - residual));
        st.leadCheckPending = false;
        followUp = st.followUpAllowed && fabs(residual) > kClockFollowUpThreshold;
        st.followUpAllowed = false;
    }
    if (!followUp && fabs(residual) <= kClockResyncThreshold) {
        return false;
    }
    if (!followUp) {
        st.followUpAllowed = true;  // a fresh realignment may be refined once
    }
    *target = expected + st.lead;
    st.graceUntil = nowMono + kClockResyncGrace;
    st.leadCheckPending = true;
    return true;
}

enum class PlayStateAction { None = 0, Play = 1, Pause = 2 };
enum class SidecarPlayState { Other = 0, Playing = 1, Paused = 2 };

PlayStateAction playStateAction(bool wantPlaying, bool idMatch, bool sidecarLoading, SidecarPlayState state,
                                double mismatchSeconds, double secondsSinceLastResend) {
    if (!idMatch || sidecarLoading || mismatchSeconds < kPlayStateMismatchSeconds ||
        secondsSinceLastResend < kPlayStateResendInterval) {
        return PlayStateAction::None;
    }
    if (wantPlaying && state == SidecarPlayState::Paused) {
        return PlayStateAction::Play;
    }
    if (!wantPlaying && state == SidecarPlayState::Playing) {
        return PlayStateAction::Pause;
    }
    return PlayStateAction::None;
}

// Guarded by g_lock.
ClockSyncState &clockSyncLocked() {
    static ClockSyncState *s = new ClockSyncState();
    return *s;
}

os_log_t bridgeLog() {
    static os_log_t log = os_log_create("org.unixnu.music-bridge", "sync");
    return log;
}

// Seconds since the sidecar sampled its clock; an older sidecar without time_sampled_at counts as fresh.
double sampleAgeSeconds(double sampledAt, double nowWall) {
    return sampledAt > 0.0 ? nowWall - sampledAt : 0.0;
}

bool shouldResendLoad(bool authorized, bool idMatch, bool sidecarLoading, bool wantPlaying, double secondsSinceLastLoad) {
    return authorized && !idMatch && !sidecarLoading && wantPlaying && secondsSinceLastLoad >= kLoadResendInterval;
}

double monotonicSeconds() {
    struct timespec ts {};
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return static_cast<double>(ts.tv_sec) + static_cast<double>(ts.tv_nsec) * 1e-9;
}

NSString *sidecarStateDir() {
    const char *env = getenv("UNIXNU_MUSIC_SIDECAR_DIR");
    if (env && env[0] != '\0') {
        return [NSString stringWithUTF8String:env];
    }
    return [NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/UniXNUMusicSidecar"];
}

bool readTrimmedFile(NSString *path, std::string &out) {
    NSData *data = [NSData dataWithContentsOfFile:path];
    if (!data || data.length == 0 || data.length > 4096) {
        return false;
    }
    std::string s(static_cast<const char *>(data.bytes), data.length);
    while (!s.empty() && (s.back() == '\n' || s.back() == '\r' || s.back() == ' ' || s.back() == '\t')) {
        s.pop_back();
    }
    if (s.empty()) {
        return false;
    }
    out = std::move(s);
    return true;
}

const char *envOrDefault(const char *name, const char *fallback) {
    const char *v = getenv(name);
    return (v && v[0] != '\0') ? v : fallback;
}

// Minimal environment for helper processes. Music's own environment carries LaunchServices / XPC
// identity (__CFBundleIdentifier=com.apple.Music, XPC_SERVICE_NAME=application.com.apple.Music.*)
// that must not leak into the sidecar or the Chrome it starts.
struct ScrubbedEnv {
    std::vector<std::string> storage;
    std::vector<char *> ptrs;

    ScrubbedEnv() {
        static const char *const kKeep[] = {
            "HOME", "USER", "LOGNAME", "SHELL", "PATH", "TMPDIR",
            "LANG", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "__CF_USER_TEXT_ENCODING",
            "APPLE_MUSIC_WEB_URL",
        };
        bool hasPath = false;
        for (char **e = environ; e && *e; ++e) {
            const char *entry = *e;
            const char *eq = strchr(entry, '=');
            if (!eq) {
                continue;
            }
            size_t klen = static_cast<size_t>(eq - entry);
            bool keep = (klen > 13 && strncmp(entry, "UNIXNU_MUSIC_", 13) == 0);
            for (const char *k : kKeep) {
                if (strlen(k) == klen && strncmp(entry, k, klen) == 0) {
                    keep = true;
                    break;
                }
            }
            if (!keep) {
                continue;
            }
            if (klen == 4 && strncmp(entry, "PATH", 4) == 0) {
                hasPath = true;
            }
            storage.emplace_back(entry);
        }
        if (!hasPath) {
            storage.emplace_back("PATH=/usr/bin:/bin:/usr/sbin:/sbin");
        }
        for (std::string &s : storage) {
            ptrs.push_back(s.data());
        }
        ptrs.push_back(nullptr);
    }
};

pid_t spawnQuiet(const char *path, char *const argv[], char *const envp[]) {
    posix_spawn_file_actions_t actions;
    posix_spawn_file_actions_init(&actions);
    posix_spawn_file_actions_addopen(&actions, STDIN_FILENO, "/dev/null", O_RDONLY, 0);
    posix_spawn_file_actions_addopen(&actions, STDOUT_FILENO, "/dev/null", O_WRONLY, 0);
    posix_spawn_file_actions_addopen(&actions, STDERR_FILENO, "/dev/null", O_WRONLY, 0);
    posix_spawnattr_t attr;
    posix_spawnattr_init(&attr);
    posix_spawnattr_setflags(&attr, POSIX_SPAWN_SETSIGDEF);
    pid_t pid = 0;
    int rc = posix_spawn(&pid, path, &actions, &attr, argv, envp);
    posix_spawnattr_destroy(&attr);
    posix_spawn_file_actions_destroy(&actions);
    return (rc == 0 && pid > 0) ? pid : -1;
}

// Ask launchd to start the sidecar LaunchAgent. The sidecar (and the Chrome it launches) then run in
// their own launchd job instead of Music's, so LaunchServices can never match their check-in to the
// application serial number reserved for Music during login window restoration (talagentd).
bool kickstartSidecarAgent(const ScrubbedEnv &env) {
    const char *launchctl = envOrDefault("UNIXNU_MUSIC_LAUNCHCTL", "/bin/launchctl");
    const char *plist = envOrDefault("UNIXNU_MUSIC_SIDECAR_AGENT_PLIST", "/Library/LaunchAgents/org.unixnu.music-sidecar.plist");
    if (access(launchctl, X_OK) != 0 || access(plist, R_OK) != 0) {
        return false;
    }
    char target[64];
    snprintf(target, sizeof(target), "gui/%u/org.unixnu.music-sidecar", static_cast<unsigned>(getuid()));
    char *argv[] = {const_cast<char *>(launchctl), const_cast<char *>("kickstart"), target, nullptr};
    pid_t pid = spawnQuiet(launchctl, argv, env.ptrs.data());
    if (pid <= 0) {
        return false;
    }
    int status = 0;
    pid_t w = 0;
    do {
        w = waitpid(pid, &status, 0);
    } while (w < 0 && errno == EINTR);
    return w == pid && WIFEXITED(status) && WEXITSTATUS(status) == 0;
}

void maybeSpawnSidecar() {
    double now = monotonicSeconds();
    pid_t prevPid = 0;
    {
        UnfairLockGuard guard(g_lock);
        prevPid = g_spawnedSidecarPid;
        if (now - g_lastSidecarSpawnMono < 5.0) {
            return;
        }
    }
    if (prevPid > 0) {
        int status = 0;
        if (waitpid(prevPid, &status, WNOHANG) == prevPid) {
            UnfairLockGuard guard(g_lock);
            if (g_spawnedSidecarPid == prevPid) {
                g_spawnedSidecarPid = 0;
            }
        }
    }
    ScrubbedEnv env;
    if (kickstartSidecarAgent(env)) {
        UnfairLockGuard guard(g_lock);
        g_lastSidecarSpawnMono = now;
        return;
    }
    // A direct child stays in Music's launchd job: only start one after Music has checked in with
    // LaunchServices, otherwise the child's Chrome can claim Music's pending ASN and talagentd leaves
    // the restored window placeholder on screen.
    if (!g_appFinishedLaunching.load(std::memory_order_acquire)) {
        return;
    }
    {
        UnfairLockGuard guard(g_lock);
        g_lastSidecarSpawnMono = now;
    }
    const char *script = getenv("UNIXNU_MUSIC_SIDECAR_SCRIPT");
    if (!script || script[0] == '\0') {
        script = "/private/var/ngpu/bin/unixnu-music-sidecar";
    }
    if (access(script, R_OK) != 0) {
        return;
    }
    // Never invoke /usr/bin/python3 (libxcselect stub), which pops up an interactive
    // Command Line Developer Tools prompt when CLT is absent.
    const char *candidates[] = {
        getenv("UNIXNU_MUSIC_PYTHON3"),
        "/Library/Developer/CommandLineTools/usr/bin/python3",
        "/opt/homebrew/bin/python3",
        "/usr/local/bin/python3",
    };
    const char *python = nullptr;
    for (const char *cand : candidates) {
        if (cand && cand[0] != '\0' && access(cand, X_OK) == 0) {
            python = cand;
            break;
        }
    }
    if (!python) {
        return;
    }
    char *argv[] = {const_cast<char *>(python), const_cast<char *>(script), nullptr};
    pid_t pid = spawnQuiet(python, argv, env.ptrs.data());
    if (pid > 0) {
        UnfairLockGuard guard(g_lock);
        g_spawnedSidecarPid = pid;
    }
}

bool sendHttpLoopback(const char *method, const char *path, const std::string &body, std::string &responseOut,
                      bool isPoll = false) {
    NSString *dir = sidecarStateDir();
    std::string token;
    // A freshly (kick)started sidecar needs a moment to bind and publish ipc.port / ipc.token, so a
    // command retries for up to ~2 s after one start request; the state poll never waits or starts.
    const int maxAttempts = isPoll ? 1 : 8;
    bool startRequested = false;
    for (int attempt = 0; attempt < maxAttempts; ++attempt) {
        if (attempt > 0) {
            usleep(250000);
        }
        int port = 29741;
        std::string portStr;
        if (const char *envPort = getenv("UNIXNU_MUSIC_SIDECAR_PORT"); envPort && envPort[0] != '\0') {
            int parsed = atoi(envPort);
            if (parsed > 0 && parsed < 65536) {
                port = parsed;
            }
        } else if (readTrimmedFile([dir stringByAppendingPathComponent:@"ipc.port"], portStr)) {
            int parsed = atoi(portStr.c_str());
            if (parsed > 0 && parsed < 65536) {
                port = parsed;
            }
        }
        if (!readTrimmedFile([dir stringByAppendingPathComponent:@"ipc.token"], token)) {
            if (isPoll) {
                return false;
            }
            if (!startRequested) {
                startRequested = true;
                maybeSpawnSidecar();
            }
            continue;
        }
        int fd = socket(AF_INET, SOCK_STREAM, 0);
        if (fd < 0) {
            return false;
        }
        int one = 1;
        setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one));
        struct timeval tv {};
        tv.tv_sec = isPoll ? 0 : 1;
        tv.tv_usec = isPoll ? 250000 : 500000;
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));

        struct sockaddr_in addr {};
        addr.sin_family = AF_INET;
        addr.sin_port = htons(static_cast<uint16_t>(port));
        addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);

        if (connect(fd, reinterpret_cast<struct sockaddr *>(&addr), sizeof(addr)) != 0) {
            int err = errno;
            close(fd);
            if (!isPoll && (err == ECONNREFUSED || err == ETIMEDOUT)) {
                if (!startRequested) {
                    startRequested = true;
                    maybeSpawnSidecar();
                }
                continue;
            }
            return false;
        }

        std::string req = std::string(method) + " " + path + " HTTP/1.1\r\n"
                        + "Host: 127.0.0.1:" + std::to_string(port) + "\r\n"
                        + "Connection: close\r\n"
                        + "X-UniXNU-Token: " + token + "\r\n";
        if (!body.empty()) {
            req += "Content-Type: application/json\r\n";
            req += "Content-Length: " + std::to_string(body.size()) + "\r\n";
        }
        req += "\r\n";
        req += body;

        size_t sent = 0;
        bool writeOk = true;
        while (sent < req.size()) {
            ssize_t n = send(fd, req.data() + sent, req.size() - sent, 0);
            if (n <= 0) {
                writeOk = false;
                break;
            }
            sent += static_cast<size_t>(n);
        }
        std::string raw;
        if (writeOk) {
            char buf[4096];
            while (raw.size() < 65536) {
                ssize_t n = recv(fd, buf, sizeof(buf), 0);
                if (n <= 0) {
                    break;
                }
                raw.append(buf, static_cast<size_t>(n));
            }
        }
        close(fd);
        size_t sep = raw.find("\r\n\r\n");
        if (sep == std::string::npos) {
            return false;
        }
        std::string statusLine = raw.substr(0, raw.find("\r\n"));
        if (statusLine.find(" 200 ") == std::string::npos) {
            return false;
        }
        responseOut = raw.substr(sep + 4);
        return true;
    }
    return false;
}

void postSidecarCommandAsync(NSDictionary *payload) {
    if (!g_ipcQueue || !payload) {
        return;
    }
    NSError *err = nil;
    NSData *json = [NSJSONSerialization dataWithJSONObject:payload options:0 error:&err];
    if (!json || err) {
        return;
    }
    std::string body(static_cast<const char *>(json.bytes), json.length);
    dispatch_async(g_ipcQueue, ^{
        std::string ignored;
        (void)sendHttpLoopback("POST", "/v1/command", body, ignored);
    });
}

void pruneSilenceCacheDir(const std::string &dirPath) {
    DIR *d = opendir(dirPath.c_str());
    if (!d) {
        return;
    }
    struct Entry {
        std::string path;
        time_t mtime;
    };
    std::vector<Entry> entries;
    while (struct dirent *ent = readdir(d)) {
        if (strncmp(ent->d_name, "silence_", 8) != 0) {
            continue;
        }
        std::string full = dirPath + "/" + ent->d_name;
        struct stat st {};
        if (lstat(full.c_str(), &st) == 0 && S_ISREG(st.st_mode)) {
            entries.push_back({full, st.st_mtime});
        }
    }
    closedir(d);
    if (entries.size() <= 16) {
        return;
    }
    std::sort(entries.begin(), entries.end(), [](const Entry &a, const Entry &b) {
        return a.mtime < b.mtime;
    });
    for (size_t i = 0; i + 16 < entries.size(); ++i) {
        unlink(entries[i].path.c_str());
    }
}

NSURL *ensureSilentWavForDuration(double seconds) {
    if (!isfinite(seconds) || seconds <= 0.5) {
        seconds = 240.0;
    } else if (seconds > 14400.0) {
        seconds = 14400.0;
    }
    uint32_t tenths = static_cast<uint32_t>(llround(seconds * 10.0));
    if (tenths < 5) {
        tenths = 5;
    }
    constexpr uint32_t kSampleRate = 8000;
    uint32_t dataBytes = tenths * (kSampleRate / 10);
    uint32_t totalBytes = 44 + dataBytes;

    std::string dirPath = std::string("/tmp/unixnu-music-silence-") + std::to_string(getuid());
    mkdir(dirPath.c_str(), 0700);
    struct stat dirSt {};
    if (lstat(dirPath.c_str(), &dirSt) != 0 || !S_ISDIR(dirSt.st_mode) || dirSt.st_uid != getuid()) {
        return nil;
    }
    chmod(dirPath.c_str(), 0700);

    std::string wavPath = dirPath + "/silence_" + std::to_string(tenths) + ".wav";
    struct stat fileSt {};
    if (lstat(wavPath.c_str(), &fileSt) == 0 && S_ISREG(fileSt.st_mode) &&
        static_cast<uint64_t>(fileSt.st_size) == totalBytes) {
        return [NSURL fileURLWithPath:[NSString stringWithUTF8String:wavPath.c_str()]];
    }

    std::string tmpTpl = dirPath + "/.tmp_XXXXXX";
    std::vector<char> tplBuf(tmpTpl.begin(), tmpTpl.end());
    tplBuf.push_back('\0');
    int fd = mkstemp(tplBuf.data());
    if (fd < 0) {
        return nil;
    }
    fchmod(fd, 0600);

    uint8_t header[44];
    uint32_t riffChunkSize = 36 + dataBytes;
    uint32_t fmtSize = 16;
    uint16_t audioFmt = 1; // PCM
    uint16_t numChannels = 1;
    uint32_t byteRate = kSampleRate;
    uint16_t blockAlign = 1;
    uint16_t bitsPerSample = 8;
    memcpy(header + 0, "RIFF", 4);
    memcpy(header + 4, &riffChunkSize, 4);
    memcpy(header + 8, "WAVEfmt ", 8);
    memcpy(header + 16, &fmtSize, 4);
    memcpy(header + 20, &audioFmt, 2);
    memcpy(header + 22, &numChannels, 2);
    memcpy(header + 24, &kSampleRate, 4);
    memcpy(header + 28, &byteRate, 4);
    memcpy(header + 32, &blockAlign, 2);
    memcpy(header + 34, &bitsPerSample, 2);
    memcpy(header + 36, "data", 4);
    memcpy(header + 40, &dataBytes, 4);

    bool ok = (write(fd, header, sizeof(header)) == sizeof(header));
    std::vector<uint8_t> chunk(std::min<uint32_t>(dataBytes, 65536u), 0x80u);
    uint32_t remaining = dataBytes;
    while (ok && remaining > 0) {
        uint32_t piece = std::min<uint32_t>(remaining, static_cast<uint32_t>(chunk.size()));
        ssize_t w = write(fd, chunk.data(), piece);
        if (w != static_cast<ssize_t>(piece)) {
            ok = false;
            break;
        }
        remaining -= piece;
    }
    close(fd);
    if (!ok || rename(tplBuf.data(), wavPath.c_str()) != 0) {
        unlink(tplBuf.data());
        return nil;
    }
    pruneSilenceCacheDir(dirPath);
    return [NSURL fileURLWithPath:[NSString stringWithUTF8String:wavPath.c_str()]];
}

int64_t invokeInt64Selector(id obj, SEL sel) {
    if (!obj || ![obj respondsToSelector:sel]) {
        return 0;
    }
    using Fn = int64_t (*)(id, SEL);
    return reinterpret_cast<Fn>(objc_msgSend)(obj, sel);
}

double invokeDoubleSelector(id obj, SEL sel) {
    if (!obj || ![obj respondsToSelector:sel]) {
        return 0.0;
    }
    using Fn = double (*)(id, SEL);
    return reinterpret_cast<Fn>(objc_msgSend)(obj, sel);
}

BOOL invokeBoolSelector(id obj, SEL sel) {
    if (!obj || ![obj respondsToSelector:sel]) {
        return NO;
    }
    using Fn = BOOL (*)(id, SEL);
    return reinterpret_cast<Fn>(objc_msgSend)(obj, sel);
}

id invokeObjSelector(id obj, SEL sel) {
    if (!obj || ![obj respondsToSelector:sel]) {
        return nil;
    }
    using Fn = id (*)(id, SEL);
    return reinterpret_cast<Fn>(objc_msgSend)(obj, sel);
}

NSURL *coerceAssetURL(id raw) {
    if (!raw) {
        return nil;
    }
    if ([raw isKindOfClass:[NSURL class]]) {
        return static_cast<NSURL *>(raw);
    }
    if ([raw isKindOfClass:[NSString class]]) {
        NSString *str = static_cast<NSString *>(raw);
        if (str.length == 0) {
            return nil;
        }
        return [str hasPrefix:@"/"] ? [NSURL fileURLWithPath:str] : [NSURL URLWithString:str];
    }
    return nil;
}

bool isUnencryptedLocalURL(NSURL *url, BOOL isHLS) {
    if (!url || !url.isFileURL || isHLS) {
        return false;
    }
    NSString *ext = url.pathExtension.lowercaseString ?: @"";
    if ([ext isEqualToString:@"movpkg"] || [ext isEqualToString:@"m3u8"] || [ext isEqualToString:@"m4p"]) {
        return false;
    }
    return true;
}

int64_t resolveBridgedAdamID(id item) {
    if (!item) {
        return 0;
    }
    NSNumber *cached = objc_getAssociatedObject(item, kBridgedAdamIDKey);
    if (cached != nil) {
        return cached.longLongValue;
    }
    int64_t subID = invokeInt64Selector(item, sel_registerName("storeSubscriptionAdamID"));
    int64_t storeID = invokeInt64Selector(item, sel_registerName("storeItemInt64ID"));
    int64_t adamID = (subID > 0) ? subID : storeID;
    if (adamID <= 0) {
        objc_setAssociatedObject(item, kBridgedAdamIDKey, @(0), OBJC_ASSOCIATION_RETAIN_NONATOMIC);
        return 0;
    }
    BOOL isHLS = invokeBoolSelector(item, sel_registerName("isHLSAsset"));
    id itavAsset = invokeObjSelector(item, sel_registerName("itavAsset"));
    // Only memoize once itavAsset has been populated so a purchased DRM-free local file
    // whose itavAsset is still nil at createAVAsset entry is not permanently misclassified.
    if (itavAsset != nil) {
        NSURL *assetURL = coerceAssetURL(invokeObjSelector(itavAsset, sel_registerName("assetURL")));
        if (isUnencryptedLocalURL(assetURL, isHLS)) {
            objc_setAssociatedObject(item, kBridgedAdamIDKey, @(0), OBJC_ASSOCIATION_RETAIN_NONATOMIC);
            return 0;
        }
        objc_setAssociatedObject(item, kBridgedAdamIDKey, @(adamID), OBJC_ASSOCIATION_RETAIN_NONATOMIC);
    }
    return adamID;
}

// Original IMPs
using IMP_Void = void (*)(id, SEL);
using IMP_HLS = void (*)(id, SEL, id, id, BOOL);
using IMP_Seek = void (*)(id, SEL, CMTime, CMTime, CMTime, void (^)(BOOL));
using IMP_Float = void (*)(id, SEL, float);

IMP_Void g_orig_ITMP_createAVAsset = nullptr;
IMP_Void g_orig_ITMP_createAVPlayerItem = nullptr;
IMP_HLS g_orig_ITMP_setupForHLS = nullptr;
IMP_Void g_orig_ITMP_prepareProtected = nullptr;
IMP_Void g_orig_ITMP_didBecomeActive = nullptr;
IMP_Void g_orig_ITMP_didResignActive = nullptr;
IMP_Void g_orig_ITAVAsset_loadAVAsset = nullptr;
IMP_Seek g_orig_AVPlayerItem_seek = nullptr;
IMP_Float g_orig_AVPlayer_setRate = nullptr;
IMP_Void g_orig_AVPlayer_play = nullptr;
IMP_Void g_orig_AVPlayer_pause = nullptr;
IMP_Float g_orig_AVPlayer_setVolume = nullptr;
IMP_Float g_orig_ITMPC_setRelVol = nullptr;
IMP_Float g_orig_MPC_setRelVol = nullptr;

void swz_ITMP_setupForHLS(id self, SEL _cmd, id asset, id keyStore, BOOL offline) {
    if (!tl_forceUnbridged && resolveBridgedAdamID(self) > 0) {
        return;
    }
    g_orig_ITMP_setupForHLS(self, _cmd, asset, keyStore, offline);
}

void swz_ITMP_prepareProtected(id self, SEL _cmd) {
    if (!tl_forceUnbridged && resolveBridgedAdamID(self) > 0) {
        return;
    }
    g_orig_ITMP_prepareProtected(self, _cmd);
}

void swz_ITAVAsset_loadAVAsset(id self, SEL _cmd) {
    if (tl_silentAssetOverrideURL != nil) {
        NSURL *origURL = coerceAssetURL(invokeObjSelector(self, sel_registerName("assetURL")));
        if (origURL != nil && origURL.isFileURL) {
            NSString *ext = origURL.pathExtension.lowercaseString ?: @"";
            if (![ext isEqualToString:@"movpkg"] && ![ext isEqualToString:@"m3u8"] && ![ext isEqualToString:@"m4p"]) {
                tl_forceUnbridged = true;
                g_orig_ITAVAsset_loadAVAsset(self, _cmd);
                return;
            }
        }
        AVURLAsset *silentAsset = [AVURLAsset URLAssetWithURL:tl_silentAssetOverrideURL options:nil];
        if (silentAsset != nil && [self respondsToSelector:sel_registerName("setAvAsset:")]) {
            using SetFn = void (*)(id, SEL, id);
            reinterpret_cast<SetFn>(objc_msgSend)(self, sel_registerName("setAvAsset:"), silentAsset);
            return;
        }
    }
    g_orig_ITAVAsset_loadAVAsset(self, _cmd);
}

AVPlayerItem *extractPlayerItem(id item) {
    AVPlayerItem *pi = invokeObjSelector(item, sel_registerName("playerItem"));
    if (!pi) {
        id itavPI = invokeObjSelector(item, sel_registerName("itavPlayerItem"));
        pi = invokeObjSelector(itavPI, sel_registerName("avPlayerItem"));
    }
    return pi;
}

void swz_ITMP_createAVAsset(id self, SEL _cmd) {
    int64_t adamID = resolveBridgedAdamID(self);
    if (adamID <= 0) {
        g_orig_ITMP_createAVAsset(self, _cmd);
        return;
    }
    double dur = invokeDoubleSelector(self, sel_registerName("durationFromExternalMetadata"));
    if (dur <= 0.5) {
        dur = 240.0;
    }
    objc_setAssociatedObject(self, kBridgedDurationKey, @(dur), OBJC_ASSOCIATION_RETAIN_NONATOMIC);
    // Add 1.0s pad because durationFromExternalMetadata truncates totalTime_ms / 1000.
    NSURL *silentURL = ensureSilentWavForDuration(dur + 1.0);
    if (!silentURL) {
        g_orig_ITMP_createAVAsset(self, _cmd);
        return;
    }
    ScopedSilentOverride scope(silentURL);
    g_orig_ITMP_createAVAsset(self, _cmd);
    if (tl_forceUnbridged) {
        objc_setAssociatedObject(self, kBridgedAdamIDKey, @(0), OBJC_ASSOCIATION_RETAIN_NONATOMIC);
    } else {
        objc_setAssociatedObject(self, kBridgedAdamIDKey, @(adamID), OBJC_ASSOCIATION_RETAIN_NONATOMIC);
    }
}

void swz_ITMP_createAVPlayerItem(id self, SEL _cmd) {
    g_orig_ITMP_createAVPlayerItem(self, _cmd);
    int64_t adamID = resolveBridgedAdamID(self);
    if (adamID <= 0) {
        return;
    }
    AVPlayerItem *pi = extractPlayerItem(self);
    if (pi) {
        objc_setAssociatedObject(pi, kBridgedAdamIDKey, @(adamID), OBJC_ASSOCIATION_RETAIN_NONATOMIC);
        NSNumber *dur = objc_getAssociatedObject(self, kBridgedDurationKey);
        if (dur) {
            objc_setAssociatedObject(pi, kBridgedDurationKey, dur, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
        }
    }
}

void activateBridgedPlayerItem(AVPlayerItem *pi, int64_t adamID, bool wantPlay) {
    if (!pi || adamID <= 0) {
        return;
    }
    double startSec = CMTimeGetSeconds(pi.currentTime);
    if (!isfinite(startSec) || startSec < 0.0) {
        startSec = 0.0;
    }
    float vol = 1.0f;
    {
        UnfairLockGuard guard(g_lock);
        g_activeAdamID = adamID;
        weakStateLocked().activePlayerItem = pi;
        g_lastSentPlaying = wantPlay;
        g_hasSentPlayState = true;
        g_targetStartSec = startSec;
        g_seekGraceUntilMono = monotonicSeconds() + 0.9;
        g_lastLoadSentMono = monotonicSeconds();
        clockSyncLocked().leadCheckPending = false;  // a new start position, not a realignment to learn from
        vol = g_desiredVolume;
    }
    postSidecarCommandAsync(@{
        @"cmd": @"load_play",
        @"adam_id": [NSString stringWithFormat:@"%lld", static_cast<long long>(adamID)],
        @"start_time": @(startSec),
        @"play": @(wantPlay ? YES : NO),
        @"volume": @(vol),
    });
}

void swz_ITMP_didBecomeActive(id self, SEL _cmd) {
    g_orig_ITMP_didBecomeActive(self, _cmd);
    int64_t adamID = resolveBridgedAdamID(self);
    if (adamID <= 0) {
        bool shouldStop = false;
        {
            UnfairLockGuard guard(g_lock);
            if (g_activeAdamID != 0) {
                g_activeAdamID = 0;
                weakStateLocked().activePlayerItem = nil;
                g_hasSentPlayState = false;
                g_lastSentPlaying = false;
                shouldStop = true;
            }
        }
        if (shouldStop) {
            postSidecarCommandAsync(@{@"cmd": @"stop"});
        }
        return;
    }
    AVPlayerItem *pi = extractPlayerItem(self);
    if (pi) {
        objc_setAssociatedObject(pi, kBridgedAdamIDKey, @(adamID), OBJC_ASSOCIATION_RETAIN_NONATOMIC);
        bool alreadyActive = false;
        bool wantPlay = false;
        bool needToggle = false;
        {
            UnfairLockGuard guard(g_lock);
            AVPlayer *obs = weakStateLocked().observedPlayer;
            wantPlay = (obs != nil) && (obs.rate > 0.01f);
            if (g_activeAdamID == adamID && weakStateLocked().activePlayerItem == pi) {
                alreadyActive = true;
                if (!g_hasSentPlayState || g_lastSentPlaying != wantPlay) {
                    g_hasSentPlayState = true;
                    g_lastSentPlaying = wantPlay;
                    g_seekGraceUntilMono = monotonicSeconds() + 0.5;
                    needToggle = true;
                }
            }
        }
        if (!alreadyActive) {
            activateBridgedPlayerItem(pi, adamID, wantPlay);
        } else if (needToggle) {
            postSidecarCommandAsync(@{@"cmd": (wantPlay ? @"play" : @"pause")});
        }
    }
}

void swz_ITMP_didResignActive(id self, SEL _cmd) {
    g_orig_ITMP_didResignActive(self, _cmd);
    AVPlayerItem *pi = extractPlayerItem(self);
    UnfairLockGuard guard(g_lock);
    if (pi && pi == weakStateLocked().activePlayerItem) {
        weakStateLocked().activePlayerItem = nil;
    }
}

void notifyPlayerRate(AVPlayer *player, float newRate) {
    if (!player) {
        return;
    }
    bool playing = (newRate > 0.01f);
    AVPlayerItem *cur = player.currentItem;
    NSNumber *itemAdam = cur ? objc_getAssociatedObject(cur, kBridgedAdamIDKey) : nil;
    int64_t adamID = itemAdam ? itemAdam.longLongValue : 0;
    if (adamID <= 0) {
        bool shouldStop = false;
        {
            UnfairLockGuard guard(g_lock);
            weakStateLocked().observedPlayer = player;
            if (g_activeAdamID != 0 && (cur != nil || !playing || weakStateLocked().activePlayerItem == nil)) {
                g_activeAdamID = 0;
                weakStateLocked().activePlayerItem = nil;
                g_hasSentPlayState = false;
                g_lastSentPlaying = false;
                shouldStop = true;
            }
        }
        if (shouldStop) {
            postSidecarCommandAsync(@{@"cmd": @"stop"});
        }
        return;
    }
    bool needLoad = false;
    bool needToggle = false;
    {
        UnfairLockGuard guard(g_lock);
        weakStateLocked().observedPlayer = player;
        if (g_activeAdamID != adamID || weakStateLocked().activePlayerItem != cur) {
            needLoad = true;
        } else if (!g_hasSentPlayState || g_lastSentPlaying != playing) {
            g_hasSentPlayState = true;
            g_lastSentPlaying = playing;
            g_seekGraceUntilMono = monotonicSeconds() + 0.5;
            needToggle = true;
        }
    }
    if (needLoad) {
        activateBridgedPlayerItem(cur, adamID, playing);
    } else if (needToggle) {
        postSidecarCommandAsync(@{@"cmd": (playing ? @"play" : @"pause")});
    }
}

void swz_AVPlayer_setRate(id self, SEL _cmd, float rate) {
    g_orig_AVPlayer_setRate(self, _cmd, rate);
    notifyPlayerRate(static_cast<AVPlayer *>(self), rate);
}

void swz_AVPlayer_play(id self, SEL _cmd) {
    g_orig_AVPlayer_play(self, _cmd);
    notifyPlayerRate(static_cast<AVPlayer *>(self), 1.0f);
}

void swz_AVPlayer_pause(id self, SEL _cmd) {
    g_orig_AVPlayer_pause(self, _cmd);
    notifyPlayerRate(static_cast<AVPlayer *>(self), 0.0f);
}

void forwardVolume(float vol) {
    if (!isfinite(vol)) {
        return;
    }
    float clamped = std::max(0.0f, std::min(1.0f, vol));
    {
        UnfairLockGuard guard(g_lock);
        if (fabsf(g_desiredVolume - clamped) < 0.002f) {
            return;
        }
        g_desiredVolume = clamped;
        if (g_activeAdamID <= 0) {
            return;
        }
    }
    postSidecarCommandAsync(@{@"cmd": @"volume", @"volume": @(clamped)});
}

void swz_AVPlayer_setVolume(id self, SEL _cmd, float vol) {
    g_orig_AVPlayer_setVolume(self, _cmd, vol);
    AVPlayer *player = static_cast<AVPlayer *>(self);
    AVPlayerItem *cur = player.currentItem;
    if (cur && objc_getAssociatedObject(cur, kBridgedAdamIDKey) != nil) {
        forwardVolume(vol);
    }
}

void swz_ITMPC_setRelVol(id self, SEL _cmd, float vol) {
    g_orig_ITMPC_setRelVol(self, _cmd, vol);
    forwardVolume(vol);
}

void swz_MPC_setRelVol(id self, SEL _cmd, float vol) {
    g_orig_MPC_setRelVol(self, _cmd, vol);
    forwardVolume(vol);
}

void swz_AVPlayerItem_seek(id self, SEL _cmd, CMTime time, CMTime before, CMTime after, void (^comp)(BOOL)) {
    g_orig_AVPlayerItem_seek(self, _cmd, time, before, after, comp);
    if (tl_internalSeekDepth > 0) {
        return;
    }
    AVPlayerItem *pi = static_cast<AVPlayerItem *>(self);
    NSNumber *adamObj = objc_getAssociatedObject(pi, kBridgedAdamIDKey);
    if (!adamObj || adamObj.longLongValue <= 0) {
        return;
    }
    double sec = CMTimeGetSeconds(time);
    if (!isfinite(sec) || sec < 0.0) {
        return;
    }
    bool isActive = false;
    {
        UnfairLockGuard guard(g_lock);
        if (pi == weakStateLocked().activePlayerItem && g_activeAdamID == adamObj.longLongValue) {
            isActive = true;
            g_targetStartSec = sec;
            g_seekGraceUntilMono = monotonicSeconds() + 0.85;
            clockSyncLocked().leadCheckPending = false;
        }
    }
    if (isActive) {
        postSidecarCommandAsync(@{@"cmd": @"seek", @"time": @(sec)});
    }
}

void pollSidecarAndSyncClock() {
    int64_t activeAdam = 0;
    {
        UnfairLockGuard guard(g_lock);
        activeAdam = g_activeAdamID;
    }
    if (activeAdam <= 0) {
        return;
    }
    std::string raw;
    if (!sendHttpLoopback("GET", "/v1/state", "", raw, true)) {
        return;
    }
    NSData *data = [NSData dataWithBytes:raw.data() length:raw.size()];
    NSDictionary *st = [NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
    if (![st isKindOfClass:[NSDictionary class]]) {
        return;
    }
    BOOL chromeReady = [st[@"chrome_ready"] respondsToSelector:@selector(boolValue)] && [st[@"chrome_ready"] boolValue];
    BOOL authorized = [st[@"authorized"] respondsToSelector:@selector(boolValue)] && [st[@"authorized"] boolValue];
    NSString *nowPlayingID = [st[@"now_playing_id"] isKindOfClass:[NSString class]] ? st[@"now_playing_id"] : @"";
    NSString *playState = [st[@"playback_state"] isKindOfClass:[NSString class]] ? st[@"playback_state"] : @"none";
    double chromeTime = [st[@"current_time"] respondsToSelector:@selector(doubleValue)] ? [st[@"current_time"] doubleValue] : 0.0;
    double sampledAt = [st[@"time_sampled_at"] respondsToSelector:@selector(doubleValue)] ? [st[@"time_sampled_at"] doubleValue] : 0.0;
    NSString *expectedID = [NSString stringWithFormat:@"%lld", static_cast<long long>(activeAdam)];
    bool idMatch = [nowPlayingID isEqualToString:expectedID];
    bool sidecarLoading = [playState isEqualToString:@"loading"];

    // The sidecar lost the track (Chrome relaunched, the load failed, the sidecar restarted) while Music is
    // playing it: ask again from the current local position. This runs even while Chrome is not ready, since
    // the command itself makes the sidecar start Chrome.
    {
        bool wantPlaying = false;
        double sinceLoad = 0.0;
        {
            UnfairLockGuard guard(g_lock);
            wantPlaying = g_lastSentPlaying;
            sinceLoad = monotonicSeconds() - g_lastLoadSentMono;
        }
        if (shouldResendLoad(authorized, idMatch, sidecarLoading, wantPlaying, sinceLoad)) {
            dispatch_async(dispatch_get_main_queue(), ^{
                AVPlayerItem *pi = nil;
                {
                    // Re-check on the main queue: the user may have paused, or an earlier queued block
                    // already resent, since the poll looked.
                    UnfairLockGuard guard(g_lock);
                    if (g_activeAdamID != activeAdam || !g_lastSentPlaying ||
                        monotonicSeconds() - g_lastLoadSentMono < kLoadResendInterval) {
                        return;
                    }
                    pi = weakStateLocked().activePlayerItem;
                }
                if (pi) {
                    os_log(bridgeLog(), "resend load_play for %lld: sidecar reports another track", (long long)activeAdam);
                    activateBridgedPlayerItem(pi, activeAdam, true);
                }
            });
            return;
        }
    }
    if (!chromeReady || !authorized) {
        return;
    }

    // Music and the page disagree on play/pause for the same track: a play or pause was lost on the way.
    {
        SidecarPlayState sps = SidecarPlayState::Other;
        if ([playState isEqualToString:@"playing"]) {
            sps = SidecarPlayState::Playing;
        } else if ([playState isEqualToString:@"paused"] || [playState isEqualToString:@"stopped"]) {
            sps = SidecarPlayState::Paused;
        }
        double now = monotonicSeconds();
        PlayStateAction act = PlayStateAction::None;
        {
            UnfairLockGuard guard(g_lock);
            bool wantPlaying = g_lastSentPlaying;
            bool mismatch = g_hasSentPlayState && idMatch && !sidecarLoading &&
                            ((wantPlaying && sps == SidecarPlayState::Paused) ||
                             (!wantPlaying && sps == SidecarPlayState::Playing));
            if (!mismatch) {
                g_playMismatchSinceMono = 0.0;
            } else if (g_playMismatchSinceMono == 0.0) {
                g_playMismatchSinceMono = now;
            }
            double mismatchFor = mismatch ? now - g_playMismatchSinceMono : 0.0;
            act = playStateAction(wantPlaying, idMatch, sidecarLoading, sps, mismatchFor, now - g_lastPlayStateResendMono);
            if (act != PlayStateAction::None) {
                g_lastPlayStateResendMono = now;
                g_playMismatchSinceMono = 0.0;
            }
        }
        if (act == PlayStateAction::Play) {
            os_log(bridgeLog(), "resend play for %lld: Music plays but the sidecar page is paused", (long long)activeAdam);
            postSidecarCommandAsync(@{@"cmd": @"play"});
        } else if (act == PlayStateAction::Pause) {
            os_log(bridgeLog(), "resend pause for %lld: Music is paused but the sidecar page plays", (long long)activeAdam);
            postSidecarCommandAsync(@{@"cmd": @"pause"});
        }
    }

    dispatch_async(dispatch_get_main_queue(), ^{
        AVPlayerItem *pi = nil;
        double graceUntil = 0.0;
        double targetStart = 0.0;
        bool wantPlaying = false;
        {
            UnfairLockGuard guard(g_lock);
            if (g_activeAdamID != activeAdam) {
                return;
            }
            pi = weakStateLocked().activePlayerItem;
            graceUntil = g_seekGraceUntilMono;
            targetStart = g_targetStartSec;
            wantPlaying = g_lastSentPlaying;
        }
        double now = monotonicSeconds();
        if (!pi || !wantPlaying || now < graceUntil) {
            return;
        }
        double localTime = CMTimeGetSeconds(pi.currentTime);
        if (!isfinite(localTime)) {
            return;
        }
        // Hold lyric clock at targetStart while Chrome is buffering the requested position.
        bool buffering = (sidecarLoading ||
                          [playState isEqualToString:@"seeking"] ||
                          [playState isEqualToString:@"waiting"] ||
                          [playState isEqualToString:@"stalled"] ||
                          !idMatch);
        if (buffering && fabs(chromeTime - targetStart) < 0.25 &&
            fabs(localTime - targetStart) > 0.35 && fabs(localTime - targetStart) < 2.5) {
            ScopedInternalSeek guard;
            CMTime holdAt = CMTimeMakeWithSeconds(targetStart, 1000);
            [pi seekToTime:holdAt toleranceBefore:kCMTimeZero toleranceAfter:kCMTimeZero completionHandler:^(BOOL) {}];
            return;
        }
        double sampleAge = sampleAgeSeconds(sampledAt, [[NSDate date] timeIntervalSince1970]);
        double target = 0.0;
        double lead = 0.0;
        bool realign = false;
        {
            UnfairLockGuard guard(g_lock);
            ClockSyncState &cs = clockSyncLocked();
            cs.graceUntil = std::max(cs.graceUntil, g_seekGraceUntilMono);
            realign = clockSyncStep(cs, localTime, chromeTime, sampleAge, [playState isEqualToString:@"playing"], idMatch,
                                    now, &target);
            g_seekGraceUntilMono = std::max(g_seekGraceUntilMono, cs.graceUntil);
            lead = cs.lead;
        }
        if (realign) {
            os_log(bridgeLog(), "realign lyric clock %.3f -> %.3f (sidecar %.3f, age %.3f, lead %.3f)", localTime, target,
                   chromeTime, sampleAge, lead);
            ScopedInternalSeek guard;
            CMTime at = CMTimeMakeWithSeconds(target, 1000);
            [pi seekToTime:at toleranceBefore:kCMTimeZero toleranceAfter:kCMTimeZero completionHandler:^(BOOL) {}];
            return;
        }
        if (([playState isEqualToString:@"ended"] || [playState isEqualToString:@"completed"]) && idMatch) {
            CMTime dur = pi.duration;
            double durSec = CMTimeGetSeconds(dur);
            if (isfinite(durSec) && durSec > 1.0 && localTime > 1.0 && (durSec - localTime) > 0.15) {
                ScopedInternalSeek guard;
                [pi seekToTime:dur toleranceBefore:kCMTimeZero toleranceAfter:kCMTimeZero completionHandler:^(BOOL) {}];
            }
        }
    });
}

template <typename FnPtr>
bool hookMethod(Class cls, SEL sel, FnPtr replacement, FnPtr *origOut) {
    if (!cls) {
        return false;
    }
    Method m = class_getInstanceMethod(cls, sel);
    if (!m) {
        return false;
    }
    *origOut = reinterpret_cast<FnPtr>(method_setImplementation(m, reinterpret_cast<IMP>(replacement)));
    return (*origOut != nullptr);
}

void installMusicBridgeHooks() {
    static dispatch_once_t onceToken;
    dispatch_once(&onceToken, ^{
        static dispatch_queue_t sQueue;
        static dispatch_queue_t sPollQueue;
        static dispatch_source_t sTimer;
        sQueue = dispatch_queue_create("org.unixnu.music-bridge.ipc", DISPATCH_QUEUE_SERIAL);
        sPollQueue = dispatch_queue_create("org.unixnu.music-bridge.poll", DISPATCH_QUEUE_SERIAL);
        g_ipcQueue = sQueue;
        g_pollQueue = sPollQueue;

        Class itmpCls = objc_getClass("ITMPAVItem");
        Class itavAssetCls = objc_getClass("ITAVAsset");
        hookMethod(itmpCls, sel_registerName("setupForHLSStreaming:contentKeyStore:isOfflineHLS:"),
                   swz_ITMP_setupForHLS, &g_orig_ITMP_setupForHLS);
        hookMethod(itmpCls, sel_registerName("prepareProtectedContent"),
                   swz_ITMP_prepareProtected, &g_orig_ITMP_prepareProtected);
        hookMethod(itmpCls, sel_registerName("createAVAsset"),
                   swz_ITMP_createAVAsset, &g_orig_ITMP_createAVAsset);
        hookMethod(itmpCls, sel_registerName("createAVPlayerItem"),
                   swz_ITMP_createAVPlayerItem, &g_orig_ITMP_createAVPlayerItem);
        hookMethod(itmpCls, sel_registerName("_didBecomeActivePlayerItem"),
                   swz_ITMP_didBecomeActive, &g_orig_ITMP_didBecomeActive);
        hookMethod(itmpCls, sel_registerName("_didResignActivePlayerItem"),
                   swz_ITMP_didResignActive, &g_orig_ITMP_didResignActive);
        hookMethod(itavAssetCls, sel_registerName("loadAVAsset"),
                   swz_ITAVAsset_loadAVAsset, &g_orig_ITAVAsset_loadAVAsset);

        hookMethod([AVPlayerItem class],
                   @selector(seekToTime:toleranceBefore:toleranceAfter:completionHandler:),
                   swz_AVPlayerItem_seek, &g_orig_AVPlayerItem_seek);
        hookMethod([AVPlayer class], @selector(setRate:), swz_AVPlayer_setRate, &g_orig_AVPlayer_setRate);
        hookMethod([AVPlayer class], @selector(play), swz_AVPlayer_play, &g_orig_AVPlayer_play);
        hookMethod([AVPlayer class], @selector(pause), swz_AVPlayer_pause, &g_orig_AVPlayer_pause);
        hookMethod([AVPlayer class], @selector(setVolume:), swz_AVPlayer_setVolume, &g_orig_AVPlayer_setVolume);

        hookMethod(objc_getClass("ITMPCPlaybackEngine"), sel_registerName("setRelativeVolume:"),
                   swz_ITMPC_setRelVol, &g_orig_ITMPC_setRelVol);
        hookMethod(objc_getClass("MPCPlaybackEngine"), sel_registerName("setRelativeVolume:"),
                   swz_MPC_setRelVol, &g_orig_MPC_setRelVol);

        [[NSNotificationCenter defaultCenter]
            addObserverForName:AVPlayerRateDidChangeNotification
                        object:nil
                         queue:nil
                    usingBlock:^(NSNotification *note) {
                        if ([note.object isKindOfClass:[AVPlayer class]]) {
                            AVPlayer *p = static_cast<AVPlayer *>(note.object);
                            notifyPlayerRate(p, p.rate);
                        }
                    }];

        sTimer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, g_pollQueue);
        g_pollTimer = sTimer;
        dispatch_source_set_timer(g_pollTimer,
                                  dispatch_time(DISPATCH_TIME_NOW, 250 * NSEC_PER_MSEC),
                                  250 * NSEC_PER_MSEC,
                                  40 * NSEC_PER_MSEC);
        dispatch_source_set_event_handler(g_pollTimer, ^{
            pollSidecarAndSyncClock();
        });
        dispatch_resume(g_pollTimer);

        // Pre-warm the headless Chrome MusicKit instance only after Music finished launching: during
        // login window restoration talagentd waits for Music to check in and take over its restored
        // window placeholder, and nothing Music starts may compete for that check-in.
        [[NSNotificationCenter defaultCenter]
            addObserverForName:@"NSApplicationDidFinishLaunchingNotification"
                        object:nil
                         queue:nil
                    usingBlock:^(NSNotification *note) {
                        (void)note;
                        bool expected = false;
                        if (!g_appFinishedLaunching.compare_exchange_strong(expected, true, std::memory_order_acq_rel)) {
                            return;
                        }
                        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, static_cast<int64_t>(1500) * NSEC_PER_MSEC),
                                       dispatch_get_main_queue(), ^{
                                           postSidecarCommandAsync(@{@"cmd": @"warmup"});
                                       });
                    }];
    });
}

} // namespace

extern "C" __attribute__((visibility("default"))) void unixnu_music_bridge_install_for_testing(void) {
    installMusicBridgeHooks();
}

extern "C" __attribute__((visibility("default"))) int unixnu_music_bridge_clock_sync_step_for_testing(
    double *lead, int *leadCheckPending, double *graceUntil, double localTime, double chromeTime, double sampleAgeSec,
    int chromePlaying, int idMatch, double nowMono, double *target) {
    // *flags: bit 0 = a lead check is pending, bit 1 = one follow-up realignment is still allowed.
    ClockSyncState st;
    st.lead = *lead;
    st.leadCheckPending = (*leadCheckPending & 1) != 0;
    st.followUpAllowed = (*leadCheckPending & 2) != 0;
    st.graceUntil = *graceUntil;
    bool realign = clockSyncStep(st, localTime, chromeTime, sampleAgeSec, chromePlaying != 0, idMatch != 0, nowMono, target);
    *lead = st.lead;
    *leadCheckPending = (st.leadCheckPending ? 1 : 0) | (st.followUpAllowed ? 2 : 0);
    *graceUntil = st.graceUntil;
    return realign ? 1 : 0;
}

extern "C" __attribute__((visibility("default"))) double unixnu_music_bridge_initial_seek_lead_for_testing(void) {
    return kSeekLeadInitial;
}

extern "C" __attribute__((visibility("default"))) int unixnu_music_bridge_play_state_action_for_testing(
    int wantPlaying, int idMatch, int sidecarLoading, int chromeState, double mismatchSeconds,
    double secondsSinceLastResend) {
    return static_cast<int>(playStateAction(wantPlaying != 0, idMatch != 0, sidecarLoading != 0,
                                            static_cast<SidecarPlayState>(chromeState), mismatchSeconds,
                                            secondsSinceLastResend));
}

extern "C" __attribute__((visibility("default"))) int unixnu_music_bridge_should_resend_load_for_testing(
    int authorized, int idMatch, int sidecarLoading, int wantPlaying, double secondsSinceLastLoad) {
    return shouldResendLoad(authorized != 0, idMatch != 0, sidecarLoading != 0, wantPlaying != 0, secondsSinceLastLoad) ? 1
                                                                                                                       : 0;
}

extern "C" __attribute__((visibility("default"))) double unixnu_music_bridge_sample_age_for_testing(double sampledAt,
                                                                                                 double nowWall) {
    return sampleAgeSeconds(sampledAt, nowWall);
}

extern "C" __attribute__((visibility("default"))) void unixnu_music_bridge_spawn_sidecar_for_testing(void) {
    {
        UnfairLockGuard guard(g_lock);
        g_lastSidecarSpawnMono = 0.0;
    }
    maybeSpawnSidecar();
}

static void unixnu_music_bridge_entry(void) {
    const char *keepEnv = getenv("UNIXNU_MUSIC_BRIDGE_KEEP_ENV");
    if (!keepEnv || strcmp(keepEnv, "1") != 0) {
        unsetenv("DYLD_INSERT_LIBRARIES");
    }
    const char *disabled = getenv("UNIXNU_MUSIC_BRIDGE_DISABLE");
    if (disabled && strcmp(disabled, "1") == 0) {
        return;
    }
    const char *force = getenv("UNIXNU_MUSIC_BRIDGE_FORCE");
    bool isMusic = (force && strcmp(force, "1") == 0);
    if (!isMusic) {
        CFBundleRef mainBundle = CFBundleGetMainBundle();
        CFStringRef bundleID = mainBundle ? CFBundleGetIdentifier(mainBundle) : nullptr;
        if (bundleID && CFEqual(bundleID, CFSTR("com.apple.Music"))) {
            isMusic = true;
        }
    }
    if (!isMusic) {
        return;
    }
    installMusicBridgeHooks();
}

@interface UniXNUMusicBridgeBootstrap : NSObject
@end

@implementation UniXNUMusicBridgeBootstrap
+ (void)load {
    unixnu_music_bridge_entry();
}
@end
