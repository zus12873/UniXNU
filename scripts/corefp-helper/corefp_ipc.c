// SPDX-License-Identifier: BSD-2-Clause-Patent
// Framed Unix-domain socket IPC protocol and stateful session dispatcher for unixnu-corefp-helper.

#include "corefp_ipc.h"
#include "bionic_shim.h"
#include "elf_loader.h"
#include "x18_trampoline.h"

#include <errno.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

#define COREFP_MAX_SESSIONS 64u
#define COREFP_OUT_BUF_SIZE (64u * 1024u)

typedef enum {
    SESSION_NONE = 0,
    SESSION_NAC = 1,
    SESSION_FPS = 2,
} session_kind_t;

typedef struct {
    uint32_t id;
    session_kind_t kind;
    uint64_t guest_ctx;
    bool active;
} corefp_session_t;

struct corefp_ipc_server {
    corefp_elf_module_t *mod;
    char lib_path[PATH_MAX];
    char last_error[256];

    // Resolved guest ELF entrypoints (all invoked strictly through corefp_x18_call*).
    void *fn_nac_init;
    void *fn_nac_key_est;
    void *fn_nac_sign;
    void *fn_nac_dispose;
    void *fn_nac_free;
    bool nac_apple_abi;

    void *fn_fps_spc;
    void *fn_fps_ckc;
    void *fn_fps_dispose;

    corefp_session_t sessions[COREFP_MAX_SESSIONS];
    uint32_t next_session_id;
};

static int write_all(int fd, const uint8_t *buf, size_t len) {
    size_t off = 0;
    while (off < len) {
        ssize_t n = write(fd, buf + off, len - off);
        if (n < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (n == 0) return -1;
        off += (size_t)n;
    }
    return 0;
}

static int read_all(int fd, uint8_t *buf, size_t len) {
    size_t off = 0;
    while (off < len) {
        ssize_t n = read(fd, buf + off, len - off);
        if (n < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (n == 0) return -1;
        off += (size_t)n;
    }
    return 0;
}

int corefp_ipc_write_frame(int fd, const corefp_ipc_header_t *hdr, const uint8_t *payload) {
    if (fd < 0 || !hdr || hdr->payload_len > COREFP_IPC_MAX_PAYLOAD) {
        return -1;
    }
    if (hdr->payload_len > 0 && !payload) {
        return -1;
    }
    if (write_all(fd, (const uint8_t *)hdr, sizeof(*hdr)) != 0) {
        return -1;
    }
    if (hdr->payload_len > 0 && write_all(fd, payload, hdr->payload_len) != 0) {
        return -1;
    }
    return 0;
}

int corefp_ipc_read_frame(int fd, corefp_ipc_header_t *out_hdr, uint8_t **out_payload) {
    if (fd < 0 || !out_hdr || !out_payload) {
        return -1;
    }
    *out_payload = NULL;
    corefp_ipc_header_t hdr;
    if (read_all(fd, (uint8_t *)&hdr, sizeof(hdr)) != 0) {
        return -1;
    }
    if (hdr.magic != COREFP_IPC_MAGIC || hdr.version != COREFP_IPC_VERSION ||
        hdr.payload_len > COREFP_IPC_MAX_PAYLOAD) {
        return -1;
    }
    uint8_t *buf = NULL;
    if (hdr.payload_len > 0) {
        buf = (uint8_t *)malloc(hdr.payload_len + 1u);
        if (!buf) {
            return -1;
        }
        if (read_all(fd, buf, hdr.payload_len) != 0) {
            free(buf);
            return -1;
        }
        buf[hdr.payload_len] = '\0';
    }
    *out_hdr = hdr;
    *out_payload = buf;
    return 0;
}

static void clear_sessions(corefp_ipc_server_t *srv) {
    for (size_t i = 0; i < COREFP_MAX_SESSIONS; ++i) {
        if (!srv->sessions[i].active) continue;
        if (srv->sessions[i].kind == SESSION_NAC && srv->fn_nac_dispose && srv->sessions[i].guest_ctx != 0) {
            (void)corefp_x18_call1(srv->fn_nac_dispose, srv->sessions[i].guest_ctx);
        } else if (srv->sessions[i].kind == SESSION_FPS && srv->fn_fps_dispose && srv->sessions[i].guest_ctx != 0) {
            (void)corefp_x18_call1(srv->fn_fps_dispose, srv->sessions[i].guest_ctx);
        }
        memset(&srv->sessions[i], 0, sizeof(srv->sessions[i]));
    }
}

static corefp_session_t *alloc_session(corefp_ipc_server_t *srv, session_kind_t kind, uint64_t guest_ctx) {
    for (size_t i = 0; i < COREFP_MAX_SESSIONS; ++i) {
        if (!srv->sessions[i].active) {
            uint32_t id = ++srv->next_session_id;
            if (id == 0) id = ++srv->next_session_id;
            srv->sessions[i].id = id;
            srv->sessions[i].kind = kind;
            srv->sessions[i].guest_ctx = guest_ctx;
            srv->sessions[i].active = true;
            return &srv->sessions[i];
        }
    }
    return NULL;
}

static corefp_session_t *find_session(corefp_ipc_server_t *srv, uint32_t id, session_kind_t kind) {
    if (id == 0) return NULL;
    for (size_t i = 0; i < COREFP_MAX_SESSIONS; ++i) {
        if (srv->sessions[i].active && srv->sessions[i].id == id && srv->sessions[i].kind == kind) {
            return &srv->sessions[i];
        }
    }
    return NULL;
}

static void unload_current_module(corefp_ipc_server_t *srv) {
    clear_sessions(srv);
    if (srv->mod) {
        corefp_elf_unload(srv->mod);
        srv->mod = NULL;
    }
    srv->lib_path[0] = '\0';
    srv->fn_nac_init = NULL;
    srv->fn_nac_key_est = NULL;
    srv->fn_nac_sign = NULL;
    srv->fn_nac_dispose = NULL;
    srv->fn_nac_free = NULL;
    srv->nac_apple_abi = false;
    srv->fn_fps_spc = NULL;
    srv->fn_fps_ckc = NULL;
    srv->fn_fps_dispose = NULL;
}

corefp_ipc_server_t *corefp_ipc_server_create(const char *adi_root) {
    corefp_bionic_init();
    if (adi_root && adi_root[0] != '\0') {
        if (corefp_bionic_set_adi_root(adi_root) != 0) {
            return NULL;
        }
    }
    corefp_ipc_server_t *srv = (corefp_ipc_server_t *)calloc(1, sizeof(*srv));
    return srv;
}

void corefp_ipc_server_destroy(corefp_ipc_server_t *srv) {
    if (!srv) return;
    unload_current_module(srv);
    free(srv);
    corefp_bionic_cleanup_sync_objects();
}

uint32_t corefp_ipc_server_load_lib(corefp_ipc_server_t *srv,
                                    const char *lib_path,
                                    char *err_buf,
                                    size_t err_buf_size) {
    if (!srv || !lib_path || lib_path[0] == '\0' || strlen(lib_path) >= PATH_MAX) {
        if (err_buf && err_buf_size > 0) snprintf(err_buf, err_buf_size, "invalid_lib_path");
        return COREFP_STATUS_INVALID_ARG;
    }

    struct stat st;
    if (stat(lib_path, &st) != 0) {
        if (errno == ENOENT) {
            if (err_buf && err_buf_size > 0) snprintf(err_buf, err_buf_size, "not_configured");
            snprintf(srv->last_error, sizeof(srv->last_error), "not_configured");
            return COREFP_STATUS_NOT_CONFIGURED;
        }
        if (err_buf && err_buf_size > 0) snprintf(err_buf, err_buf_size, "stat failed: errno=%d", errno);
        return COREFP_STATUS_LOAD_FAILED;
    }

    char load_err[256] = {0};
    corefp_elf_module_t *mod = NULL;
    int rc = corefp_elf_load_from_file(lib_path, corefp_bionic_resolve_symbol, NULL, &mod, load_err, sizeof(load_err));
    if (rc != COREFP_ELF_OK) {
        snprintf(srv->last_error, sizeof(srv->last_error), "%s: %s", corefp_elf_error_string(rc), load_err);
        if (err_buf && err_buf_size > 0) snprintf(err_buf, err_buf_size, "%s", srv->last_error);
        return COREFP_STATUS_LOAD_FAILED;
    }

    unload_current_module(srv);
    srv->mod = mod;
    strlcpy(srv->lib_path, lib_path, sizeof(srv->lib_path));
    srv->last_error[0] = '\0';

    // Resolve clean-room wrapper exports first; fall back to Apple-named NAC exports if present.
    srv->fn_nac_init = corefp_elf_lookup_symbol(mod, "unixnu_nac_init");
    srv->fn_nac_key_est = corefp_elf_lookup_symbol(mod, "unixnu_nac_key_est");
    srv->fn_nac_sign = corefp_elf_lookup_symbol(mod, "unixnu_nac_sign");
    srv->fn_nac_dispose = corefp_elf_lookup_symbol(mod, "unixnu_nac_dispose");
    srv->nac_apple_abi = false;

    if (!srv->fn_nac_init) {
        void *apple_init = corefp_elf_lookup_symbol(mod, "NACInit");
        if (apple_init) {
            srv->fn_nac_init = apple_init;
            srv->fn_nac_key_est = corefp_elf_lookup_symbol(mod, "NACKeyEstablishment");
            srv->fn_nac_sign = corefp_elf_lookup_symbol(mod, "NACSign");
            srv->fn_nac_dispose = corefp_elf_lookup_symbol(mod, "NACDispose");
            srv->fn_nac_free = corefp_elf_lookup_symbol(mod, "NACFree");
            srv->nac_apple_abi = true;
        }
    }

    srv->fn_fps_spc = corefp_elf_lookup_symbol(mod, "unixnu_fps_spc");
    srv->fn_fps_ckc = corefp_elf_lookup_symbol(mod, "unixnu_fps_ckc");
    srv->fn_fps_dispose = corefp_elf_lookup_symbol(mod, "unixnu_fps_dispose");

    if (err_buf && err_buf_size > 0) {
        snprintf(err_buf, err_buf_size, "loaded");
    }
    return COREFP_STATUS_OK;
}

static void json_escape(const char *src, char *dst, size_t dst_sz) {
    size_t out = 0;
    if (!src) src = "";
    for (size_t i = 0; src[i] != '\0' && out + 2 < dst_sz; ++i) {
        char c = src[i];
        if (c == '"' || c == '\\') {
            dst[out++] = '\\';
            dst[out++] = c;
        } else if ((unsigned char)c >= 0x20u && (unsigned char)c < 0x7fu) {
            dst[out++] = c;
        }
    }
    if (dst_sz > 0) dst[out] = '\0';
}

static void handle_request(corefp_ipc_server_t *srv,
                           const corefp_ipc_header_t *req,
                           const uint8_t *req_payload,
                           corefp_ipc_header_t *resp,
                           uint8_t **resp_payload) {
    memset(resp, 0, sizeof(*resp));
    resp->magic = COREFP_IPC_MAGIC;
    resp->version = COREFP_IPC_VERSION;
    resp->opcode = req->opcode;
    resp->session_id = req->session_id;
    *resp_payload = NULL;

    switch (req->opcode) {
        case COREFP_OP_PING: {
            const uint8_t *src = (req->payload_len > 0 && req_payload) ? req_payload : (const uint8_t *)"PONG";
            uint32_t len = (req->payload_len > 0 && req_payload) ? req->payload_len : 4u;
            uint8_t *copy = (uint8_t *)malloc(len);
            if (!copy) {
                resp->status = COREFP_STATUS_INTERNAL_ERROR;
                return;
            }
            memcpy(copy, src, len);
            resp->status = COREFP_STATUS_OK;
            resp->payload_len = len;
            *resp_payload = copy;
            return;
        }

        case COREFP_OP_STATUS: {
            char esc_lib[PATH_MAX * 2];
            char esc_adi[PATH_MAX * 2];
            json_escape(srv->lib_path, esc_lib, sizeof(esc_lib));
            json_escape(corefp_bionic_get_adi_root(), esc_adi, sizeof(esc_adi));
            size_t cap = 1024 + strlen(esc_lib) + strlen(esc_adi);
            char *json = (char *)malloc(cap);
            if (!json) {
                resp->status = COREFP_STATUS_INTERNAL_ERROR;
                return;
            }
            int n = snprintf(
                json, cap,
                "{\"state\":\"%s\",\"arch\":\"arm64\",\"lib_loaded\":%s,\"lib_path\":\"%s\","
                "\"adi_root\":\"%s\",\"exports\":{\"nac_init\":%s,\"nac_key_est\":%s,"
                "\"nac_sign\":%s,\"fps_spc\":%s,\"fps_ckc\":%s}}",
                srv->mod ? "ready" : "not_configured",
                srv->mod ? "true" : "false",
                esc_lib,
                esc_adi,
                srv->fn_nac_init ? "true" : "false",
                srv->fn_nac_key_est ? "true" : "false",
                srv->fn_nac_sign ? "true" : "false",
                srv->fn_fps_spc ? "true" : "false",
                srv->fn_fps_ckc ? "true" : "false");
            if (n < 0 || (size_t)n >= cap) {
                free(json);
                resp->status = COREFP_STATUS_INTERNAL_ERROR;
                return;
            }
            resp->status = COREFP_STATUS_OK;
            resp->payload_len = (uint32_t)n;
            *resp_payload = (uint8_t *)json;
            return;
        }

        case COREFP_OP_LOAD_LIB: {
            if (!req_payload || req->payload_len == 0 || req->payload_len >= PATH_MAX) {
                resp->status = COREFP_STATUS_INVALID_ARG;
                return;
            }
            // Reject embedded NUL bytes inside path.
            size_t slen = strnlen((const char *)req_payload, req->payload_len);
            if (slen == 0 || (slen < req->payload_len && slen + 1 < req->payload_len)) {
                resp->status = COREFP_STATUS_INVALID_ARG;
                return;
            }
            char path_buf[PATH_MAX];
            memcpy(path_buf, req_payload, slen);
            path_buf[slen] = '\0';

            char err_msg[256] = {0};
            uint32_t st = corefp_ipc_server_load_lib(srv, path_buf, err_msg, sizeof(err_msg));
            resp->status = st;
            size_t mlen = strlen(err_msg);
            if (mlen > 0) {
                uint8_t *msg = (uint8_t *)malloc(mlen);
                if (msg) {
                    memcpy(msg, err_msg, mlen);
                    resp->payload_len = (uint32_t)mlen;
                    *resp_payload = msg;
                }
            }
            return;
        }

        case COREFP_OP_NAC_INIT: {
            if (!srv->mod) {
                const char *msg = "not_configured";
                uint8_t *buf = (uint8_t *)strdup(msg);
                resp->status = COREFP_STATUS_NOT_CONFIGURED;
                if (buf) {
                    resp->payload_len = (uint32_t)strlen(msg);
                    *resp_payload = buf;
                }
                return;
            }
            if (!srv->fn_nac_init) {
                resp->status = COREFP_STATUS_UNSUPPORTED;
                return;
            }
            uint64_t guest_ctx = 0;
            uint8_t *out_buf = NULL;
            uint32_t out_len = 0;
            int32_t rc = -1;

            if (!srv->nac_apple_abi) {
                out_buf = (uint8_t *)malloc(COREFP_OUT_BUF_SIZE);
                if (!out_buf) {
                    resp->status = COREFP_STATUS_INTERNAL_ERROR;
                    return;
                }
                out_len = COREFP_OUT_BUF_SIZE;
                rc = (int32_t)corefp_x18_call5(srv->fn_nac_init,
                                               (uintptr_t)req_payload,
                                               (uint64_t)req->payload_len,
                                               (uintptr_t)&guest_ctx,
                                               (uintptr_t)out_buf,
                                               (uintptr_t)&out_len);
                if (rc != 0 || out_len > COREFP_OUT_BUF_SIZE) {
                    free(out_buf);
                    resp->status = COREFP_STATUS_CRYPTO_FAILED;
                    return;
                }
            } else {
                void *apple_ctx = NULL;
                uint8_t *apple_req = NULL;
                uint32_t apple_len = 0;
                rc = (int32_t)corefp_x18_call5(srv->fn_nac_init,
                                               (uintptr_t)req_payload,
                                               (uint64_t)req->payload_len,
                                               (uintptr_t)&apple_ctx,
                                               (uintptr_t)&apple_req,
                                               (uintptr_t)&apple_len);
                if (rc != 0 || apple_len > COREFP_IPC_MAX_PAYLOAD || (apple_len > 0 && !apple_req)) {
                    if (apple_req && srv->fn_nac_free) (void)corefp_x18_call1(srv->fn_nac_free, (uintptr_t)apple_req);
                    if (apple_ctx && srv->fn_nac_dispose) (void)corefp_x18_call1(srv->fn_nac_dispose, (uintptr_t)apple_ctx);
                    resp->status = COREFP_STATUS_CRYPTO_FAILED;
                    return;
                }
                guest_ctx = (uintptr_t)apple_ctx;
                if (apple_len > 0) {
                    out_buf = (uint8_t *)malloc(apple_len);
                    if (!out_buf) {
                        if (srv->fn_nac_free) (void)corefp_x18_call1(srv->fn_nac_free, (uintptr_t)apple_req);
                        if (srv->fn_nac_dispose) (void)corefp_x18_call1(srv->fn_nac_dispose, guest_ctx);
                        resp->status = COREFP_STATUS_INTERNAL_ERROR;
                        return;
                    }
                    memcpy(out_buf, apple_req, apple_len);
                    out_len = apple_len;
                }
                if (apple_req && srv->fn_nac_free) {
                    (void)corefp_x18_call1(srv->fn_nac_free, (uintptr_t)apple_req);
                }
            }

            corefp_session_t *sess = alloc_session(srv, SESSION_NAC, guest_ctx);
            if (!sess) {
                if (srv->fn_nac_dispose && guest_ctx != 0) {
                    (void)corefp_x18_call1(srv->fn_nac_dispose, guest_ctx);
                }
                free(out_buf);
                resp->status = COREFP_STATUS_INTERNAL_ERROR;
                return;
            }
            resp->status = COREFP_STATUS_OK;
            resp->session_id = sess->id;
            resp->payload_len = out_len;
            *resp_payload = (out_len > 0) ? out_buf : NULL;
            if (out_len == 0) free(out_buf);
            return;
        }

        case COREFP_OP_NAC_KEY_EST: {
            if (!srv->mod) {
                const char *msg = "not_configured";
                uint8_t *buf = (uint8_t *)strdup(msg);
                resp->status = COREFP_STATUS_NOT_CONFIGURED;
                if (buf) {
                    resp->payload_len = (uint32_t)strlen(msg);
                    *resp_payload = buf;
                }
                return;
            }
            if (!srv->fn_nac_key_est) {
                resp->status = COREFP_STATUS_UNSUPPORTED;
                return;
            }
            corefp_session_t *sess = find_session(srv, req->session_id, SESSION_NAC);
            if (!sess) {
                resp->status = COREFP_STATUS_NO_SESSION;
                return;
            }
            int32_t rc = (int32_t)corefp_x18_call3(srv->fn_nac_key_est,
                                                   sess->guest_ctx,
                                                   (uintptr_t)req_payload,
                                                   (uint64_t)req->payload_len);
            resp->status = (rc == 0) ? COREFP_STATUS_OK : COREFP_STATUS_CRYPTO_FAILED;
            return;
        }

        case COREFP_OP_NAC_SIGN: {
            if (!srv->mod) {
                const char *msg = "not_configured";
                uint8_t *buf = (uint8_t *)strdup(msg);
                resp->status = COREFP_STATUS_NOT_CONFIGURED;
                if (buf) {
                    resp->payload_len = (uint32_t)strlen(msg);
                    *resp_payload = buf;
                }
                return;
            }
            if (!srv->fn_nac_sign) {
                resp->status = COREFP_STATUS_UNSUPPORTED;
                return;
            }
            corefp_session_t *sess = find_session(srv, req->session_id, SESSION_NAC);
            if (!sess) {
                resp->status = COREFP_STATUS_NO_SESSION;
                return;
            }
            uint8_t *out_buf = NULL;
            uint32_t out_len = 0;
            if (!srv->nac_apple_abi) {
                out_buf = (uint8_t *)malloc(COREFP_OUT_BUF_SIZE);
                if (!out_buf) {
                    resp->status = COREFP_STATUS_INTERNAL_ERROR;
                    return;
                }
                out_len = COREFP_OUT_BUF_SIZE;
                int32_t rc = (int32_t)corefp_x18_call5(srv->fn_nac_sign,
                                                       sess->guest_ctx,
                                                       (uintptr_t)req_payload,
                                                       (uint64_t)req->payload_len,
                                                       (uintptr_t)out_buf,
                                                       (uintptr_t)&out_len);
                if (rc != 0 || out_len > COREFP_OUT_BUF_SIZE) {
                    free(out_buf);
                    resp->status = COREFP_STATUS_CRYPTO_FAILED;
                    return;
                }
            } else {
                uint8_t *apple_sig = NULL;
                uint32_t apple_len = 0;
                int32_t rc = (int32_t)corefp_x18_call5(srv->fn_nac_sign,
                                                       sess->guest_ctx,
                                                       (uintptr_t)req_payload,
                                                       (uint64_t)req->payload_len,
                                                       (uintptr_t)&apple_sig,
                                                       (uintptr_t)&apple_len);
                if (rc != 0 || apple_len > COREFP_IPC_MAX_PAYLOAD || (apple_len > 0 && !apple_sig)) {
                    if (apple_sig && srv->fn_nac_free) (void)corefp_x18_call1(srv->fn_nac_free, (uintptr_t)apple_sig);
                    resp->status = COREFP_STATUS_CRYPTO_FAILED;
                    return;
                }
                if (apple_len > 0) {
                    out_buf = (uint8_t *)malloc(apple_len);
                    if (!out_buf) {
                        if (srv->fn_nac_free) (void)corefp_x18_call1(srv->fn_nac_free, (uintptr_t)apple_sig);
                        resp->status = COREFP_STATUS_INTERNAL_ERROR;
                        return;
                    }
                    memcpy(out_buf, apple_sig, apple_len);
                    out_len = apple_len;
                }
                if (apple_sig && srv->fn_nac_free) {
                    (void)corefp_x18_call1(srv->fn_nac_free, (uintptr_t)apple_sig);
                }
            }
            resp->status = COREFP_STATUS_OK;
            resp->payload_len = out_len;
            *resp_payload = (out_len > 0) ? out_buf : NULL;
            if (out_len == 0) free(out_buf);
            return;
        }

        case COREFP_OP_FPS_SPC: {
            if (!srv->mod) {
                const char *msg = "not_configured";
                uint8_t *buf = (uint8_t *)strdup(msg);
                resp->status = COREFP_STATUS_NOT_CONFIGURED;
                if (buf) {
                    resp->payload_len = (uint32_t)strlen(msg);
                    *resp_payload = buf;
                }
                return;
            }
            if (!srv->fn_fps_spc) {
                resp->status = COREFP_STATUS_UNSUPPORTED;
                return;
            }
            uint64_t guest_ctx = 0;
            uint8_t *out_buf = (uint8_t *)malloc(COREFP_OUT_BUF_SIZE);
            if (!out_buf) {
                resp->status = COREFP_STATUS_INTERNAL_ERROR;
                return;
            }
            uint32_t out_len = COREFP_OUT_BUF_SIZE;
            int32_t rc = (int32_t)corefp_x18_call5(srv->fn_fps_spc,
                                                   (uintptr_t)req_payload,
                                                   (uint64_t)req->payload_len,
                                                   (uintptr_t)&guest_ctx,
                                                   (uintptr_t)out_buf,
                                                   (uintptr_t)&out_len);
            if (rc != 0 || out_len > COREFP_OUT_BUF_SIZE) {
                free(out_buf);
                resp->status = COREFP_STATUS_CRYPTO_FAILED;
                return;
            }
            corefp_session_t *sess = alloc_session(srv, SESSION_FPS, guest_ctx);
            if (!sess) {
                if (srv->fn_fps_dispose && guest_ctx != 0) {
                    (void)corefp_x18_call1(srv->fn_fps_dispose, guest_ctx);
                }
                free(out_buf);
                resp->status = COREFP_STATUS_INTERNAL_ERROR;
                return;
            }
            resp->status = COREFP_STATUS_OK;
            resp->session_id = sess->id;
            resp->payload_len = out_len;
            *resp_payload = (out_len > 0) ? out_buf : NULL;
            if (out_len == 0) free(out_buf);
            return;
        }

        case COREFP_OP_FPS_CKC: {
            if (!srv->mod) {
                const char *msg = "not_configured";
                uint8_t *buf = (uint8_t *)strdup(msg);
                resp->status = COREFP_STATUS_NOT_CONFIGURED;
                if (buf) {
                    resp->payload_len = (uint32_t)strlen(msg);
                    *resp_payload = buf;
                }
                return;
            }
            if (!srv->fn_fps_ckc) {
                resp->status = COREFP_STATUS_UNSUPPORTED;
                return;
            }
            corefp_session_t *sess = find_session(srv, req->session_id, SESSION_FPS);
            if (!sess) {
                resp->status = COREFP_STATUS_NO_SESSION;
                return;
            }
            uint8_t *out_buf = (uint8_t *)malloc(COREFP_OUT_BUF_SIZE);
            if (!out_buf) {
                resp->status = COREFP_STATUS_INTERNAL_ERROR;
                return;
            }
            uint32_t out_len = COREFP_OUT_BUF_SIZE;
            int32_t rc = (int32_t)corefp_x18_call5(srv->fn_fps_ckc,
                                                   sess->guest_ctx,
                                                   (uintptr_t)req_payload,
                                                   (uint64_t)req->payload_len,
                                                   (uintptr_t)out_buf,
                                                   (uintptr_t)&out_len);
            if (rc != 0 || out_len > COREFP_OUT_BUF_SIZE) {
                free(out_buf);
                resp->status = COREFP_STATUS_CRYPTO_FAILED;
                return;
            }
            resp->status = COREFP_STATUS_OK;
            resp->payload_len = out_len;
            *resp_payload = (out_len > 0) ? out_buf : NULL;
            if (out_len == 0) free(out_buf);
            return;
        }

        default:
            resp->status = COREFP_STATUS_UNSUPPORTED;
            return;
    }
}

int corefp_ipc_server_run(corefp_ipc_server_t *srv,
                          const char *socket_path,
                          uint32_t max_requests,
                          volatile int *stop_flag) {
    if (!srv || !socket_path || socket_path[0] == '\0') {
        return -1;
    }
    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    if (strlen(socket_path) >= sizeof(addr.sun_path)) {
        return -1;
    }

    int listen_fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (listen_fd < 0) {
        return -1;
    }
    (void)unlink(socket_path);
    addr.sun_family = AF_UNIX;
    strlcpy(addr.sun_path, socket_path, sizeof(addr.sun_path));

    if (bind(listen_fd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        close(listen_fd);
        return -1;
    }
    (void)chmod(socket_path, 0600);
    if (listen(listen_fd, 16) != 0) {
        close(listen_fd);
        (void)unlink(socket_path);
        return -1;
    }

    uint32_t handled = 0;
    while ((!stop_flag || *stop_flag == 0) && (max_requests == 0 || handled < max_requests)) {
        struct pollfd pfd;
        pfd.fd = listen_fd;
        pfd.events = POLLIN;
        pfd.revents = 0;
        int prc = poll(&pfd, 1, 200);
        if (prc < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (prc == 0) {
            continue;
        }
        int client_fd = accept(listen_fd, NULL, NULL);
        if (client_fd < 0) {
            if (errno == EINTR) continue;
            break;
        }
        int one = 1;
        (void)setsockopt(client_fd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one));

        // Serve one or more framed requests on this connection until EOF or max_requests.
        while ((!stop_flag || *stop_flag == 0) && (max_requests == 0 || handled < max_requests)) {
            corefp_ipc_header_t req;
            uint8_t *req_payload = NULL;
            if (corefp_ipc_read_frame(client_fd, &req, &req_payload) != 0) {
                break;
            }
            corefp_ipc_header_t resp;
            uint8_t *resp_payload = NULL;
            handle_request(srv, &req, req_payload, &resp, &resp_payload);
            free(req_payload);
            int wrc = corefp_ipc_write_frame(client_fd, &resp, resp_payload);
            free(resp_payload);
            handled++;
            if (wrc != 0) {
                break;
            }
        }
        close(client_fd);
    }

    close(listen_fd);
    (void)unlink(socket_path);
    return 0;
}

int corefp_ipc_client_call(const char *socket_path,
                           uint16_t opcode,
                           uint32_t session_id,
                           const uint8_t *req_payload,
                           uint32_t req_len,
                           corefp_ipc_header_t *out_resp_hdr,
                           uint8_t **out_resp_payload) {
    if (!socket_path || !out_resp_hdr || !out_resp_payload) {
        return -1;
    }
    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    if (strlen(socket_path) >= sizeof(addr.sun_path)) {
        return -1;
    }
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) {
        return -1;
    }
    int one = 1;
    (void)setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one));

    addr.sun_family = AF_UNIX;
    strlcpy(addr.sun_path, socket_path, sizeof(addr.sun_path));
    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        close(fd);
        return -1;
    }

    corefp_ipc_header_t req;
    memset(&req, 0, sizeof(req));
    req.magic = COREFP_IPC_MAGIC;
    req.version = COREFP_IPC_VERSION;
    req.opcode = opcode;
    req.session_id = session_id;
    req.payload_len = req_len;

    int rc = corefp_ipc_write_frame(fd, &req, req_payload);
    if (rc == 0) {
        rc = corefp_ipc_read_frame(fd, out_resp_hdr, out_resp_payload);
    }
    close(fd);
    return rc;
}
