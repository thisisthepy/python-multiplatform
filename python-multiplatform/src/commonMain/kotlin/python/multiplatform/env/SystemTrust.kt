package python.multiplatform.env

import python.multiplatform.ffi.Python3

/**
 * #550: on iOS, `ssl.create_default_context()` verifies server certificates through
 * Security.framework (`SecTrustEvaluateWithError`) instead of a CA file (owner, 2026-11-30).
 *
 * iOS has no CA file an app could read (the simulator sees the host Mac's `/etc/ssl`, a device has
 * none) and no public API that exports the system anchors as PEM, so OpenSSL alone cannot verify.
 * The context this returns turns OpenSSL's own verification off and, once the handshake is done,
 * hands the peer's chain to SecTrust with an SSL policy for the server name: the same decision an
 * iOS app's URLSession makes, against the same store (the device's, or the simulator device's own).
 *
 * Only a default context is replaced: one made with `cafile`, `capath` or `cadata` keeps OpenSSL's
 * verification, and so does an `SSLContext` built by hand. A context from here that is later given
 * CAs through `load_verify_locations` still verifies through SecTrust only.
 *
 * Runs Python on every platform and does nothing outside `sys.platform == "ios"`.
 */
internal object SystemTrust {

    private var installed = false

    fun installOnce() {
        if (installed) return
        Python3.exec(SOURCE)
        installed = true
    }

    private val SOURCE = """
        def _pmp_install_system_trust():
            import sys
            if sys.platform != "ios":
                return
            import ctypes, ssl

            cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
            sec = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
            vp = ctypes.c_void_p
            cf.CFDataCreate.restype = vp
            cf.CFDataCreate.argtypes = [vp, ctypes.c_char_p, ctypes.c_long]
            cf.CFArrayCreateMutable.restype = vp
            cf.CFArrayCreateMutable.argtypes = [vp, ctypes.c_long, vp]
            cf.CFArrayAppendValue.argtypes = [vp, vp]
            cf.CFStringCreateWithCString.restype = vp
            cf.CFStringCreateWithCString.argtypes = [vp, ctypes.c_char_p, ctypes.c_uint32]
            cf.CFRelease.argtypes = [vp]
            cf.CFErrorCopyDescription.restype = vp
            cf.CFErrorCopyDescription.argtypes = [vp]
            cf.CFStringGetCString.restype = ctypes.c_bool
            cf.CFStringGetCString.argtypes = [vp, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
            sec.SecCertificateCreateWithData.restype = vp
            sec.SecCertificateCreateWithData.argtypes = [vp, vp]
            sec.SecPolicyCreateSSL.restype = vp
            sec.SecPolicyCreateSSL.argtypes = [ctypes.c_bool, vp]
            sec.SecTrustCreateWithCertificates.restype = ctypes.c_int32
            sec.SecTrustCreateWithCertificates.argtypes = [vp, vp, ctypes.POINTER(vp)]
            sec.SecTrustEvaluateWithError.restype = ctypes.c_bool
            sec.SecTrustEvaluateWithError.argtypes = [vp, ctypes.POINTER(vp)]
            array_callbacks = ctypes.addressof(ctypes.c_void_p.in_dll(cf, "kCFTypeArrayCallBacks"))
            utf8 = 0x08000100

            def evaluate(chain, server_hostname):
                # Returns None when trusted, else SecTrust's reason.
                owned = []
                try:
                    certs = cf.CFArrayCreateMutable(None, len(chain), array_callbacks)
                    owned.append(certs)
                    for der in chain:
                        data = cf.CFDataCreate(None, der, len(der))
                        owned.append(data)
                        cert = sec.SecCertificateCreateWithData(None, data)
                        if not cert:
                            return "the server sent a certificate Security.framework cannot read"
                        owned.append(cert)
                        cf.CFArrayAppendValue(certs, cert)
                    host = None
                    if server_hostname:
                        host = cf.CFStringCreateWithCString(None, server_hostname.encode(), utf8)
                        owned.append(host)
                    policy = sec.SecPolicyCreateSSL(True, host)
                    owned.append(policy)
                    trust = vp()
                    status = sec.SecTrustCreateWithCertificates(certs, policy, ctypes.byref(trust))
                    if status != 0:
                        return f"SecTrustCreateWithCertificates returned {status}"
                    owned.append(trust)
                    error = vp()
                    if sec.SecTrustEvaluateWithError(trust, ctypes.byref(error)):
                        return None
                    reason = "SecTrustEvaluateWithError refused the chain"
                    if error:
                        owned.append(error)
                        text = cf.CFErrorCopyDescription(error)
                        if text:
                            owned.append(text)
                            buf = ctypes.create_string_buffer(1024)
                            if cf.CFStringGetCString(text, buf, len(buf), utf8):
                                reason = buf.value.decode(errors="replace")
                    return reason
                finally:
                    for ref in reversed(owned):
                        if ref:
                            cf.CFRelease(ref)

            def verify(tls):
                ctx = tls.context
                if not isinstance(ctx, SystemTrustContext) or ctx._pmp_verify_mode == ssl.CERT_NONE:
                    return
                chain = tls.get_unverified_chain() or []
                if not chain:
                    if ctx._pmp_verify_mode == ssl.CERT_REQUIRED:
                        raise ssl.SSLCertVerificationError("the server sent no certificate")
                    return
                chain = [c if isinstance(c, bytes) else c.public_bytes(ssl._ssl.ENCODING_DER) for c in chain]
                host = tls.server_hostname if ctx._pmp_check_hostname else None
                reason = evaluate(chain, host)
                if reason is not None:
                    error = ssl.SSLCertVerificationError(1, f"[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: {reason} (Security.framework)")
                    error.reason = "CERTIFICATE_VERIFY_FAILED"
                    error.verify_message = reason
                    raise error

            class SystemTrustSocket(ssl.SSLSocket):
                def do_handshake(self, *args, **kwargs):
                    super().do_handshake(*args, **kwargs)
                    try:
                        verify(self)
                    except BaseException:
                        self.close()
                        raise

            class SystemTrustObject(ssl.SSLObject):
                def do_handshake(self):
                    super().do_handshake()
                    verify(self)

            class SystemTrustContext(ssl.SSLContext):
                # OpenSSL's own check is off (CERT_NONE, no hostname); the values a caller sets are
                # kept here and enforced by verify() after the handshake.
                sslsocket_class = SystemTrustSocket
                sslobject_class = SystemTrustObject

                def __init__(self, *args, **kwargs):
                    self._pmp_check_hostname = True
                    self._pmp_verify_mode = ssl.CERT_REQUIRED
                    ssl.SSLContext.check_hostname.__set__(self, False)
                    ssl.SSLContext.verify_mode.__set__(self, ssl.CERT_NONE)

                @property
                def check_hostname(self):
                    return self._pmp_check_hostname

                @check_hostname.setter
                def check_hostname(self, value):
                    self._pmp_check_hostname = bool(value)
                    if value and self._pmp_verify_mode == ssl.CERT_NONE:
                        self._pmp_verify_mode = ssl.CERT_REQUIRED

                @property
                def verify_mode(self):
                    return self._pmp_verify_mode

                @verify_mode.setter
                def verify_mode(self, value):
                    value = ssl.VerifyMode(value)
                    if value == ssl.CERT_NONE and self._pmp_check_hostname:
                        raise ValueError("Cannot set verify_mode to CERT_NONE when check_hostname is enabled.")
                    self._pmp_verify_mode = value

            original = ssl.create_default_context

            def create_default_context(purpose=ssl.Purpose.SERVER_AUTH, *, cafile=None, capath=None, cadata=None):
                if purpose != ssl.Purpose.SERVER_AUTH or cafile or capath or cadata:
                    return original(purpose, cafile=cafile, capath=capath, cadata=cadata)
                ctx = SystemTrustContext(ssl.PROTOCOL_TLS_CLIENT)
                # The original also loads the default CA paths, which on iOS hold nothing an app can
                # use; SSLKEYLOGFILE is the one other thing it honours.
                keylog = __import__("os").environ.get("SSLKEYLOGFILE")
                if keylog and not __import__("sys").flags.ignore_environment:
                    ctx.keylog_filename = keylog
                return ctx

            create_default_context.__doc__ = original.__doc__
            ssl.create_default_context = create_default_context
            ssl._create_default_https_context = create_default_context
            ssl.SystemTrustContext = SystemTrustContext

        _pmp_install_system_trust()
        del _pmp_install_system_trust
    """.trimIndent()
}
