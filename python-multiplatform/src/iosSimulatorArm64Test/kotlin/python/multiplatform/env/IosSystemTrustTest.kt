package python.multiplatform.env

import kotlinx.cinterop.ExperimentalForeignApi
import kotlinx.cinterop.toKString
import platform.posix.getenv
import python.multiplatform.ffi.Python3
import python.multiplatform.ffi.PythonTestFixture
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.fail

/**
 * #550: `ssl.create_default_context()` on iOS verifies through Security.framework
 * (`SecTrustEvaluateWithError`), the owner's choice (2026-11-30), not through a CA file.
 *
 * Why this cannot pass by reading the host: on the simulator an app sees the host Mac's
 * `/etc/ssl`, but SecTrust asks the simulator's own trustd, whose store is the simulator device's.
 * `prepareIosTrustFixture` (build.gradle.kts) makes a private root for this run, adds it to the
 * simulator device only (`simctl keychain add-root-cert`) and signs a `localhost` leaf with it. The
 * root exists nowhere on the host, and OpenSSL's paths are pointed at nothing below, so an OpenSSL
 * verification has no root at all: only the Security.framework path can accept the server.
 */
class IosSystemTrustTest {

    @OptIn(ExperimentalForeignApi::class)
    private fun fixtureDir(): String =
        getenv("PMP_TLS_FIXTURE")?.toKString()?.takeIf { it.isNotBlank() }
            // A failure, not a skip: a skip would report success having checked nothing.
            ?: fail("PMP_TLS_FIXTURE is not set; run through :python-multiplatform:iosSimulatorArm64Test, whose prepareIosTrustFixture makes it")

    @Test
    fun anHttpsRequestVerifiesThroughTheSystemTrustStoreWithoutAnyCaFile() = PythonTestFixture.withInterpreter {
        val dir = fixtureDir()
        Python3.exec(
            """
            import os, socket, ssl, threading

            # OpenSSL's default paths (/etc/ssl/cert.pem, /etc/ssl/certs) are the host's on the
            # simulator; point them at nothing so that no CA file can be the reason this passes.
            os.environ["SSL_CERT_FILE"] = "/nonexistent/pmp-550/cert.pem"
            os.environ["SSL_CERT_DIR"] = "/nonexistent/pmp-550/certs"

            _server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            _server_ctx.load_cert_chain("$dir/leaf.pem", "$dir/leaf.key")
            _listener = socket.create_server(("127.0.0.1", 0))
            _port = _listener.getsockname()[1]

            def _serve():
                conn, _ = _listener.accept()
                try:
                    with _server_ctx.wrap_socket(conn, server_side=True) as tls:
                        tls.recv(1024)
                        tls.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: 2\r\n\r\nok")
                except Exception:
                    pass

            threading.Thread(target=_serve, daemon=True).start()

            try:
                _ctx = ssl.create_default_context()
                with socket.create_connection(("127.0.0.1", _port), timeout=10) as raw:
                    with _ctx.wrap_socket(raw, server_hostname="localhost") as tls:
                        tls.sendall(b"GET / HTTP/1.0\r\nHost: localhost\r\n\r\n")
                        _pmp_550 = tls.recv(1024).split(b"\r\n")[0].decode()
            except Exception as e:
                _pmp_550 = f"{type(e).__name__}: {e}"
            finally:
                _listener.close()
            """.trimIndent(),
        )
        assertEquals("HTTP/1.0 200 OK", PythonTestFixture.eval("_pmp_550").toString())
    }
}
