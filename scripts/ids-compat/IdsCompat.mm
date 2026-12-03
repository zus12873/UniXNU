// SPDX-License-Identifier: BSD-2-Clause-Patent
// Owner runtime compatibility dylib for Apple's signed identityservicesd on macOS
// boards without Apple SEP hardware. Provides a software-backed Security.framework
// P-256 fallback inside MessageProtection's SecKeyP256Private when SEP key generation
// returns nil, enabling NGMFullDeviceIdentity, NGMFullPrekey, SigningKey, and DHKey
// creation, serialization, signing, and ECDH key agreement.

#import <CoreFoundation/CoreFoundation.h>
#import <Foundation/Foundation.h>
#import <Security/Security.h>
#import <dispatch/dispatch.h>
#import <mach-o/dyld.h>
#import <objc/message.h>
#import <objc/runtime.h>
#import <os/log.h>

#include <dlfcn.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#include <atomic>

namespace {

constexpr size_t kSwP256MagicSize = 8;
constexpr size_t kX963PrivateKeySize = 97;  // 0x04 || X[32] || Y[32] || d[32]
constexpr size_t kSwP256BlobSize = kSwP256MagicSize + kX963PrivateKeySize;
constexpr uint8_t kSwP256Magic[kSwP256MagicSize] = {'U', 'X', 'S', 'W', 'P', '2', '5', '6'};
// NIST P-256 (p - 1) / 2 in big-endian: Apple's compact P-256 point representation encodes only the 32-byte X
// coordinate and always recovers the canonical root Y <= (p - 1) / 2. Generating keys whose public point satisfies
// Y <= (p - 1) / 2 guarantees signatures verify after SecKeyP256Public dataRepresentation -> initWithData:error:.
constexpr uint8_t kP256HalfP[32] = {
    0x7f, 0xff, 0xff, 0xff, 0x80, 0x00, 0x00, 0x00, 0x80, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
    0x00, 0x00, 0x00, 0x00, 0x7f, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
};

using GenerateFn = id (*)(id, SEL);
using GenerateWithACFn = id (*)(id, SEL, id);
typedef NS_RETURNS_RETAINED id (*InitWithDataFn)(__attribute__((ns_consumed)) id, SEL, NSData *, NSError **);
typedef NS_RETURNS_RETAINED id (*InitWithSecKeyFn)(__attribute__((ns_consumed)) id, SEL, SecKeyRef);
using GetPrivRefFn = id (*)(id, SEL, NSError **);
using KeychainDataFn = NSData *(*)(id, SEL);

Class g_privCls = Nil;
Class g_pubCls = Nil;
Ivar g_ivarPrivateKey = nullptr;
Ivar g_ivarPrivateKeyBlob = nullptr;
Ivar g_ivarPublicKey = nullptr;

GenerateFn g_origGenerate = nullptr;
GenerateWithACFn g_origGenerateWithAC = nullptr;
GenerateWithACFn g_origCompactWithAC = nullptr;
InitWithDataFn g_origInitWithData = nullptr;
GetPrivRefFn g_origGetPrivateKeyRef = nullptr;
KeychainDataFn g_origKeychainData = nullptr;

std::atomic<bool> g_hooksInstalled{false};
std::atomic<bool> g_forceSoftwareFallback{false};
std::atomic<uint32_t> g_swKeysGenerated{0};
std::atomic<uint32_t> g_swKeysImported{0};

os_log_t compatLog(void) {
    static os_log_t log = nullptr;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        log = os_log_create("org.unixnu.ids-compat", "p256");
    });
    return log;
}

bool isSoftwareP256Blob(NSData *data) {
    if (!data || ![data isKindOfClass:[NSData class]] || data.length != kSwP256BlobSize) {
        return false;
    }
    const auto *bytes = static_cast<const uint8_t *>(data.bytes);
    return bytes != nullptr && memcmp(bytes, kSwP256Magic, kSwP256MagicSize) == 0 &&
           bytes[kSwP256MagicSize] == 0x04;
}

SecKeyRef createSoftwareP256Key(NSData *__autoreleasing *outBlob, NSError *__autoreleasing *outError) {
    NSDictionary *attrs = @{
        (__bridge id)kSecAttrKeyType : (__bridge id)kSecAttrKeyTypeECSECPrimeRandom,
        (__bridge id)kSecAttrKeySizeInBits : @256,
    };
    for (int attempt = 0; attempt < 64; ++attempt) {
        CFErrorRef cfErr = nullptr;
        SecKeyRef priv = SecKeyCreateRandomKey((__bridge CFDictionaryRef)attrs, &cfErr);
        if (!priv) {
            if (outError && cfErr) {
                *outError = (__bridge_transfer NSError *)cfErr;
            } else if (cfErr) {
                CFRelease(cfErr);
            }
            return nullptr;
        }
        CFDataRef extRep = SecKeyCopyExternalRepresentation(priv, &cfErr);
        if (!extRep) {
            CFRelease(priv);
            if (outError && cfErr) {
                *outError = (__bridge_transfer NSError *)cfErr;
            } else if (cfErr) {
                CFRelease(cfErr);
            }
            return nullptr;
        }
        NSData *raw = (__bridge_transfer NSData *)extRep;
        if (raw.length != kX963PrivateKeySize) {
            CFRelease(priv);
            continue;
        }
        const auto *rawBytes = static_cast<const uint8_t *>(raw.bytes);
        if (rawBytes[0] != 0x04 || memcmp(rawBytes + 33, kP256HalfP, sizeof(kP256HalfP)) > 0) {
            CFRelease(priv);
            continue;
        }
        NSMutableData *blob = [NSMutableData dataWithCapacity:kSwP256BlobSize];
        [blob appendBytes:kSwP256Magic length:kSwP256MagicSize];
        [blob appendData:raw];
        if (outBlob) {
            *outBlob = [blob copy];
        }
        return priv;
    }
    if (outError) {
        *outError = [NSError errorWithDomain:@"org.unixnu.ids-compat" code:1 userInfo:nil];
    }
    return nullptr;
}

SecKeyRef importSoftwareP256Key(NSData *blob, NSError *__autoreleasing *outError) {
    if (!isSoftwareP256Blob(blob)) {
        if (outError) {
            *outError = [NSError errorWithDomain:@"org.unixnu.ids-compat" code:2 userInfo:nil];
        }
        return nullptr;
    }
    NSData *raw = [blob subdataWithRange:NSMakeRange(kSwP256MagicSize, kX963PrivateKeySize)];
    NSDictionary *attrs = @{
        (__bridge id)kSecAttrKeyType : (__bridge id)kSecAttrKeyTypeECSECPrimeRandom,
        (__bridge id)kSecAttrKeyClass : (__bridge id)kSecAttrKeyClassPrivate,
        (__bridge id)kSecAttrKeySizeInBits : @256,
    };
    CFErrorRef cfErr = nullptr;
    SecKeyRef priv = SecKeyCreateWithData((__bridge CFDataRef)raw, (__bridge CFDictionaryRef)attrs, &cfErr);
    if (!priv) {
        if (outError && cfErr) {
            *outError = (__bridge_transfer NSError *)cfErr;
        } else if (cfErr) {
            CFRelease(cfErr);
        }
        return nullptr;
    }
    return priv;
}

id createPublicKeyWrapper(NSData *blob, SecKeyRef privRef) {
    if (!g_pubCls) {
        return nil;
    }
    // Prefer -initWithData:error: with the 32-byte compact X coordinate (blob[8] is 0x04, blob[9..41] is X[32]).
    // Because createSoftwareP256Key enforces Y <= (p - 1) / 2, SecKeyP256Public reconstructs the exact (X, Y)
    // public point and manages _publicKeyRef and _serializedKey lifetimes itself.
    if (isSoftwareP256Blob(blob)) {
        NSData *xCoord = [blob subdataWithRange:NSMakeRange(kSwP256MagicSize + 1, 32)];
        SEL initDataSel = @selector(initWithData:error:);
        if ([g_pubCls instancesRespondToSelector:initDataSel]) {
            NSError *pubErr = nil;
            auto initFn = reinterpret_cast<InitWithDataFn>(objc_msgSend);
            id pubObj = initFn([g_pubCls alloc], initDataSel, xCoord, &pubErr);
            if (pubObj) {
                return pubObj;
            }
        }
    }
    if (!privRef) {
        return nil;
    }
    SecKeyRef pubRef = SecKeyCopyPublicKey(privRef);
    if (!pubRef) {
        return nil;
    }
    id pubObj = nil;
    SEL initRefSel = @selector(initWithSecKeyRef:);
    if ([g_pubCls instancesRespondToSelector:initRefSel]) {
        // SecKeyP256Public -initWithSecKeyRef: takes ownership of pubRef without retaining it.
        auto initRefFn = reinterpret_cast<InitWithSecKeyFn>(objc_msgSend);
        pubObj = initRefFn([g_pubCls alloc], initRefSel, pubRef);
    }
    if (!pubObj) {
        CFRelease(pubRef);
    }
    return pubObj;
}

bool populateSoftwareInstance(id instance, SecKeyRef privRef, NSData *blob) {
    if (!instance || !privRef || !isSoftwareP256Blob(blob)) {
        return false;
    }
    id pubObj = createPublicKeyWrapper(blob, privRef);
    if (!pubObj) {
        return false;
    }
    object_setIvar(instance, g_ivarPrivateKey, (__bridge id)privRef);
    object_setIvar(instance, g_ivarPrivateKeyBlob, [blob copy]);
    object_setIvar(instance, g_ivarPublicKey, pubObj);
    return true;
}

id makeSoftwareP256Instance(Class cls) {
    NSData *blob = nil;
    NSError *err = nil;
    SecKeyRef privRef = createSoftwareP256Key(&blob, &err);
    if (!privRef) {
        os_log_error(compatLog(), "software P-256 generation failed: %{public}ld",
                     static_cast<long>(err ? err.code : -1));
        return nil;
    }
    id instance = [[cls alloc] init];
    bool ok = populateSoftwareInstance(instance, privRef, blob);
    CFRelease(privRef);
    if (!ok) {
        os_log_error(compatLog(), "software P-256 wrapper initialization failed");
        return nil;
    }
    uint32_t count = g_swKeysGenerated.fetch_add(1, std::memory_order_relaxed) + 1;
    if (count == 1) {
        os_log_info(compatLog(), "generated software P-256 key fallback for SecKeyP256Private");
    }
    return instance;
}

id swizzled_generate(id self, SEL _cmd) {
    if (!g_forceSoftwareFallback.load(std::memory_order_relaxed) && g_origGenerate) {
        id orig = g_origGenerate(self, _cmd);
        if (orig) {
            return orig;
        }
    }
    return makeSoftwareP256Instance(static_cast<Class>(self));
}

id swizzled_generateWithAC(id self, SEL _cmd, id accessControl) {
    if (!g_forceSoftwareFallback.load(std::memory_order_relaxed) && g_origGenerateWithAC) {
        id orig = g_origGenerateWithAC(self, _cmd, accessControl);
        if (orig) {
            return orig;
        }
    }
    return makeSoftwareP256Instance(static_cast<Class>(self));
}

id swizzled_compactWithAC(id self, SEL _cmd, id accessControl) {
    if (!g_forceSoftwareFallback.load(std::memory_order_relaxed) && g_origCompactWithAC) {
        id orig = g_origCompactWithAC(self, _cmd, accessControl);
        if (orig) {
            return orig;
        }
    }
    // +compactPrivateKeyWithAccessControl: returns the serialized private key NSData blob (passed to -initWithData:error:).
    NSData *blob = nil;
    NSError *err = nil;
    SecKeyRef privRef = createSoftwareP256Key(&blob, &err);
    if (!privRef) {
        os_log_error(compatLog(), "software compact P-256 generation failed: %{public}ld",
                     static_cast<long>(err ? err.code : -1));
        return nil;
    }
    CFRelease(privRef);
    uint32_t count = g_swKeysGenerated.fetch_add(1, std::memory_order_relaxed) + 1;
    if (count == 1) {
        os_log_info(compatLog(), "generated software P-256 key fallback for SecKeyP256Private");
    }
    return blob;
}

id swizzled_initWithData(__attribute__((ns_consumed)) id self, SEL _cmd, NSData *data, NSError **error) NS_RETURNS_RETAINED {
    if (isSoftwareP256Blob(data)) {
        if (!self) {
            return nil;
        }
        NSError *importErr = nil;
        SecKeyRef privRef = importSoftwareP256Key(data, &importErr);
        if (!privRef) {
            if (error) {
                *error = importErr;
            }
            return nil;
        }
        bool ok = populateSoftwareInstance(self, privRef, data);
        CFRelease(privRef);
        if (!ok) {
            if (error) {
                *error = [NSError errorWithDomain:@"org.unixnu.ids-compat" code:3 userInfo:nil];
            }
            return nil;
        }
        g_swKeysImported.fetch_add(1, std::memory_order_relaxed);
        return self;
    }
    if (g_origInitWithData) {
        return g_origInitWithData(self, _cmd, data, error);
    }
    return nil;
}

id swizzled_getPrivateKeyRef(id self, SEL _cmd, NSError **error) {
    id blobObj = object_getIvar(self, g_ivarPrivateKeyBlob);
    if ([blobObj isKindOfClass:[NSData class]] && isSoftwareP256Blob(static_cast<NSData *>(blobObj))) {
        id privObj = object_getIvar(self, g_ivarPrivateKey);
        if (privObj) {
            return privObj;
        }
        NSError *importErr = nil;
        SecKeyRef privRef = importSoftwareP256Key(static_cast<NSData *>(blobObj), &importErr);
        if (!privRef) {
            if (error) {
                *error = importErr;
            }
            return nil;
        }
        object_setIvar(self, g_ivarPrivateKey, (__bridge id)privRef);
        id retained = (__bridge_transfer id)privRef;
        return retained;
    }
    return g_origGetPrivateKeyRef ? g_origGetPrivateKeyRef(self, _cmd, error) : nil;
}

NSData *swizzled_keychainData(id self, SEL _cmd) {
    id blobObj = object_getIvar(self, g_ivarPrivateKeyBlob);
    if ([blobObj isKindOfClass:[NSData class]] && isSoftwareP256Blob(static_cast<NSData *>(blobObj))) {
        return static_cast<NSData *>(blobObj);
    }
    return g_origKeychainData ? g_origKeychainData(self, _cmd) : nil;
}

template <typename Fn>
bool swizzleMethod(Class cls, SEL sel, Fn replacement, Fn *outOriginal) {
    Method m = class_getInstanceMethod(cls, sel);
    if (!m) {
        return false;
    }
    IMP prev = method_setImplementation(m, reinterpret_cast<IMP>(replacement));
    if (outOriginal) {
        *outOriginal = reinterpret_cast<Fn>(prev);
    }
    return prev != nullptr;
}

bool installIdsCompatHooks(void) {
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        Class privCls = objc_getClass("SecKeyP256Private");
        if (!privCls) {
            (void)dlopen("/System/Library/PrivateFrameworks/MessageProtection.framework/MessageProtection",
                         RTLD_LAZY | RTLD_LOCAL);
            privCls = objc_getClass("SecKeyP256Private");
        }
        Class pubCls = objc_getClass("SecKeyP256Public");
        if (!privCls || !pubCls) {
            os_log_error(compatLog(), "MessageProtection P-256 classes unavailable");
            return;
        }
        Ivar ivarPriv = class_getInstanceVariable(privCls, "_privateKey");
        Ivar ivarBlob = class_getInstanceVariable(privCls, "_privateKeyBlob");
        Ivar ivarPub = class_getInstanceVariable(privCls, "_publicKey");
        if (!ivarPriv || !ivarBlob || !ivarPub) {
            os_log_error(compatLog(), "SecKeyP256Private ivar layout mismatch");
            return;
        }
        g_privCls = privCls;
        g_pubCls = pubCls;
        g_ivarPrivateKey = ivarPriv;
        g_ivarPrivateKeyBlob = ivarBlob;
        g_ivarPublicKey = ivarPub;

        Class metaCls = object_getClass(privCls);
        bool ok = true;
        ok = swizzleMethod(metaCls, @selector(generate), swizzled_generate, &g_origGenerate) && ok;
        ok = swizzleMethod(metaCls, @selector(generateWithAccessControl:), swizzled_generateWithAC,
                           &g_origGenerateWithAC) && ok;
        // compactPrivateKeyWithAccessControl: is used by NGMFullPrekey +newCompactPrivateKey.
        (void)swizzleMethod(metaCls, @selector(compactPrivateKeyWithAccessControl:), swizzled_compactWithAC,
                            &g_origCompactWithAC);
        ok = swizzleMethod(privCls, @selector(initWithData:error:), swizzled_initWithData, &g_origInitWithData) && ok;
        ok = swizzleMethod(privCls, @selector(getPrivateKeyRefWithError:), swizzled_getPrivateKeyRef,
                           &g_origGetPrivateKeyRef) && ok;
        (void)swizzleMethod(privCls, @selector(keychainData), swizzled_keychainData, &g_origKeychainData);
        if (ok) {
            g_hooksInstalled.store(true, std::memory_order_release);
            os_log_info(compatLog(), "installed SecKeyP256Private software fallback");
        } else {
            os_log_error(compatLog(), "failed to install one or more SecKeyP256Private hooks");
        }
    });
    return g_hooksInstalled.load(std::memory_order_acquire);
}

bool isIdentityServicesProcess(void) {
    const char *force = getenv("UNIXNU_IDS_COMPAT_FORCE");
    if (force && strcmp(force, "1") == 0) {
        return true;
    }
    CFBundleRef mainBundle = CFBundleGetMainBundle();
    CFStringRef bundleID = mainBundle ? CFBundleGetIdentifier(mainBundle) : nullptr;
    if (bundleID && CFEqual(bundleID, CFSTR("com.apple.identityservicesd"))) {
        return true;
    }
    char pathBuf[1024];
    uint32_t size = sizeof(pathBuf);
    if (_NSGetExecutablePath(pathBuf, &size) == 0) {
        static const char kSuffix[] = "/identityservicesd";
        size_t len = strlen(pathBuf);
        size_t slen = sizeof(kSuffix) - 1;
        if (len >= slen && strcmp(pathBuf + len - slen, kSuffix) == 0) {
            return true;
        }
    }
    return false;
}

void unixnu_ids_compat_entry(void) {
    const char *keepEnv = getenv("UNIXNU_IDS_COMPAT_KEEP_ENV");
    if (!keepEnv || strcmp(keepEnv, "1") != 0) {
        unsetenv("DYLD_INSERT_LIBRARIES");
    }
    const char *disabled = getenv("UNIXNU_IDS_COMPAT_DISABLE");
    if (disabled && strcmp(disabled, "1") == 0) {
        return;
    }
    const char *forceSw = getenv("UNIXNU_IDS_COMPAT_FORCE_SW");
    if (forceSw && strcmp(forceSw, "1") == 0) {
        g_forceSoftwareFallback.store(true, std::memory_order_relaxed);
    }
    if (!isIdentityServicesProcess()) {
        return;
    }
    (void)installIdsCompatHooks();
}

}  // namespace

extern "C" __attribute__((visibility("default"))) int unixnu_ids_compat_install_for_testing(int force_software) {
    g_forceSoftwareFallback.store(force_software != 0, std::memory_order_relaxed);
    return installIdsCompatHooks() ? 1 : 0;
}

extern "C" __attribute__((visibility("default"))) uint32_t unixnu_ids_compat_generated_count_for_testing(void) {
    return g_swKeysGenerated.load(std::memory_order_relaxed);
}

extern "C" __attribute__((visibility("default"))) uint32_t unixnu_ids_compat_imported_count_for_testing(void) {
    return g_swKeysImported.load(std::memory_order_relaxed);
}

@interface UniXNUIdsCompatBootstrap : NSObject
@end

@implementation UniXNUIdsCompatBootstrap
+ (void)load {
    unixnu_ids_compat_entry();
}
@end
