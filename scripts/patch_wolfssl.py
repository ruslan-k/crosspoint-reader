from pathlib import Path
import sys


# The SDK previously ignored wolfSSL_CTX_load_verify_buffer()'s result.
# With a user-supplied AI provider this hid malformed/unloadable CA bundles,
# making every failure look like ASN_NO_SIGNER_E (-188). Log only TLS hostname,
# status and PEM length: never the API key, book text or HTTP headers.
SECURECLIENT_LOAD_OLD = """    wolfSSL_CTX_load_verify_buffer(ctx, reinterpret_cast<const unsigned char*>(_rootCA),
                                   strlen(_rootCA), WOLFSSL_FILETYPE_PEM);"""
SECURECLIENT_LOAD_NEW = """    /* CrossPoint: validated CA loading for AI provider diagnostics. */
    const int certLoadStatus = wolfSSL_CTX_load_verify_buffer(ctx, reinterpret_cast<const unsigned char*>(_rootCA),
                                                              strlen(_rootCA), WOLFSSL_FILETYPE_PEM);
    if (Serial) Serial.printf("[SecureClient] CA load: host=%s result=%d pem_bytes=%u\\n", host, certLoadStatus,
                              static_cast<unsigned>(strlen(_rootCA)));
    if (certLoadStatus != WOLFSSL_SUCCESS) {
      stop();
      return 0;
    }"""


def patch_secure_client_source(source: str) -> str:
    if SECURECLIENT_LOAD_NEW in source:
        return source  # Idempotent for incremental builds.
    count = source.count(SECURECLIENT_LOAD_OLD)
    if count != 1:
        raise RuntimeError(f"Unsupported pinned FreeInk SecureClient.cpp (CA load matches={count})")
    return source.replace(SECURECLIENT_LOAD_OLD, SECURECLIENT_LOAD_NEW)


if "--self-test" in sys.argv:
    probe = "before\\n" + SECURECLIENT_LOAD_OLD + "\\nafter"
    patched = patch_secure_client_source(probe)
    assert "CA load: host=%s result=%d" in patched
    assert patch_secure_client_source(patched) == patched
    try:
        patch_secure_client_source("unknown SDK")
        raise AssertionError("mismatch must fail closed")
    except RuntimeError:
        pass
    print("SecureClient CA load diagnostic patch checks passed")
    raise SystemExit(0)


Import("env")


PROJECT_DIR = Path(env.subst("$PROJECT_DIR"))
MARKER = "/* CrossPoint wolfSSL compatibility overrides */"
OVERRIDES = f"""

{MARKER}
#undef NO_DH
#ifndef HAVE_FFDHE_2048
#define HAVE_FFDHE_2048
#endif
/* MEMFIX-PORT: 8192 handles up to RSA-4096 keys (the public-CA maximum,
   ISRG Root X1 included) with half the per-bignum heap of 16384: with
   WOLFSSL_SMALL_STACK each fast-math temp is FP_MAX_BITS/8 * 2 bytes on the
   heap, and TLS cert verification allocates dozens at once. */
#undef FP_MAX_BITS
#define FP_MAX_BITS 8192
/* Arduino-wolfSSL always defines DEBUG_WOLFSSL, but SecureClient turns the
   trace on only in FREEINK_WOLFSSL_DEBUG builds. Drop it otherwise so the trace
   code and strings are not linked. Set the flag for all sources (build_flags),
   not just SecureNet, to keep the trace. */
#ifndef FREEINK_WOLFSSL_DEBUG
#undef DEBUG_WOLFSSL
#endif
"""


def patch_user_settings(path: Path) -> None:
    text = path.read_text()
    if MARKER in text:
        text = text.split(MARKER, 1)[0].rstrip()
    path.write_text(text + OVERRIDES + "\n")
    print(f"Patched wolfSSL settings: {path.relative_to(PROJECT_DIR)}")


for settings in PROJECT_DIR.glob(".pio/libdeps/*/Arduino-wolfSSL/src/user_settings.h"):
    patch_user_settings(settings)

# Apply a narrowly scoped downstream SDK patch during the pre-build step.
# The submodule SHA remains pinned; the patch is local to the build tree.
secure_client_file = PROJECT_DIR / "freeink-sdk/libs/network/SecureNet/src/SecureClient.cpp"
if secure_client_file.is_file():
    contents = secure_client_file.read_text(encoding="utf-8")
    amended = patch_secure_client_source(contents)
    if amended != contents:
        secure_client_file.write_text(amended, encoding="utf-8")
        print("Patched SecureClient CA loading diagnostics")
else:
    raise RuntimeError("Missing pinned FreeInk SDK SecureClient.cpp submodule")


# SecureClient::reserveFullRecord() grows the input buffer once per download
# connection. Stock wolfSSL frees it again after every record, so these patches
# keep a reserved buffer until wolfSSL_free(), and free an empty buffer before
# growing it so a 16KB record does not need both blocks at once.
SHRINK_BEFORE = """    if (!forcedFree && (usedLength > STATIC_BUFFER_LEN ||
            ssl->buffers.clearOutputBuffer.length > 0))
        return;
"""

SHRINK_AFTER = SHRINK_BEFORE + """
#ifdef FREEINK_WOLFSSL_RETAIN_INPUT_BUFFER
    /* Keep only SecureClient's reservation; must equal kFullRecordCapacity. */
    if (!forcedFree && usedLength == 0 &&
            ssl->buffers.inputBuffer.bufferSize == MAX_RECORD_SIZE + 256 + 64) {
        ForceZero(ssl->buffers.inputBuffer.buffer,
            ssl->buffers.inputBuffer.length);
        ssl->buffers.inputBuffer.idx = 0;
        ssl->buffers.inputBuffer.length = 0;
        return;
    }
#endif
"""

GROW_BEFORE = """    if (usedLength < 0 || size < 0) {
        WOLFSSL_MSG("GrowInputBuffer() called with negative number");
        return BAD_FUNC_ARG;
    }
"""

GROW_AFTER = GROW_BEFORE + """
#ifdef FREEINK_WOLFSSL_RELEASE_EMPTY_INPUT_BUFFER
    /* Free a fully read buffer first, so the old and new blocks do not coexist. */
    if (usedLength == 0 && ssl->buffers.inputBuffer.dynamicFlag &&
            ssl->buffers.inputBuffer.idx == ssl->buffers.inputBuffer.length)
        ShrinkInputBuffer(ssl, FORCED_FREE);
#endif
"""

# The retained size above must match the SDK's reservation size.
SDK_CAPACITY = "constexpr int kFullRecordCapacity = (1 << 14) + 256 + 64;"
SDK_CLIENT = PROJECT_DIR / "freeink-sdk/libs/network/SecureNet/src/SecureClient.cpp"


def patch_internal(env, node):
    upstream = Path(node.srcnode().get_abspath()).resolve()
    library = upstream.parents[2]
    if upstream.parent.parent.name != "src" or upstream.parent.name != "src" or library.name != "Arduino-wolfSSL":
        return node
    source = upstream.read_text(encoding="utf-8")
    version = (library / "library.properties").read_text(encoding="utf-8")
    if "\nversion=5.7.2\n" not in version or source.count(SHRINK_BEFORE) != 1 or source.count(GROW_BEFORE) != 1:
        raise RuntimeError("Review the wolfSSL input buffer patch for this wolfSSL version")
    if SDK_CAPACITY not in SDK_CLIENT.read_text(encoding="utf-8"):
        raise RuntimeError("Review the wolfSSL input buffer patch for this SDK's kFullRecordCapacity")

    patched = source.replace(SHRINK_BEFORE, SHRINK_AFTER).replace(GROW_BEFORE, GROW_AFTER)
    target = Path(env.subst("$BUILD_DIR")) / "patched/wolfssl_internal.c"
    if not target.is_file() or target.read_text(encoding="utf-8") != patched:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(patched, encoding="utf-8")
        print(f"Patched wolfSSL input buffer: {target}")
    return env.File(str(target))


env.AddBuildMiddleware(patch_internal, "*internal.c")
