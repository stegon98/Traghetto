"""Password nel Portachiavi di macOS tramite Security.framework.

Non usiamo il comando `security add-generic-password -w`, che metterebbe la password
tra gli argomenti del processo, visibili agli altri programmi.
"""

import ctypes
from ctypes import POINTER, byref, c_char_p, c_int32, c_uint32, c_void_p

SERVICE = b"io.github.traghetto.Password"
NOT_FOUND = -25300


class KeychainError(OSError):
    pass


class Keychain:
    def __init__(self, security=None, foundation=None):
        frameworks = "/System/Library/Frameworks/"
        self.security = security or ctypes.CDLL(frameworks + "Security.framework/Security")
        self.foundation = foundation or ctypes.CDLL(
            frameworks + "CoreFoundation.framework/CoreFoundation")
        if security is None:
            self._declare()

    def _declare(self):
        signatures = {
            "SecKeychainFindGenericPassword": [
                c_void_p, c_uint32, c_char_p, c_uint32, c_char_p,
                POINTER(c_uint32), POINTER(c_void_p), POINTER(c_void_p)],
            "SecKeychainAddGenericPassword": [
                c_void_p, c_uint32, c_char_p, c_uint32, c_char_p,
                c_uint32, c_char_p, POINTER(c_void_p)],
            "SecKeychainItemModifyAttributesAndData": [c_void_p, c_void_p, c_uint32, c_char_p],
            "SecKeychainItemDelete": [c_void_p],
            "SecKeychainItemFreeContent": [c_void_p, c_void_p],
        }
        for name, argtypes in signatures.items():
            function = getattr(self.security, name)
            function.argtypes, function.restype = argtypes, c_int32
        self.foundation.CFRelease.argtypes = [c_void_p]
        self.foundation.CFRelease.restype = None

    def _check(self, status):
        if status:
            raise KeychainError(f"Portachiavi di macOS: errore {status}")

    def _find(self, account):
        """Ritorna (password, elemento) oppure (None, None)."""
        length, data, item = c_uint32(0), c_void_p(), c_void_p()
        status = self.security.SecKeychainFindGenericPassword(
            None, len(SERVICE), SERVICE, len(account), account,
            byref(length), byref(data), byref(item))
        if status == NOT_FOUND:
            return None, None
        self._check(status)
        try:
            password = ctypes.string_at(data, length.value).decode("utf-8", "replace")
        finally:
            self.security.SecKeychainItemFreeContent(None, data)
        return password, item

    def load(self, account):
        password, item = self._find(account.encode())
        if item:
            self.foundation.CFRelease(item)
        return password

    def store(self, account, password):
        account, secret = account.encode(), password.encode("utf-8")
        _, item = self._find(account)
        if item:
            try:
                self._check(self.security.SecKeychainItemModifyAttributesAndData(
                    item, None, len(secret), secret))
            finally:
                self.foundation.CFRelease(item)
        else:
            self._check(self.security.SecKeychainAddGenericPassword(
                None, len(SERVICE), SERVICE, len(account), account,
                len(secret), secret, None))

    def delete(self, account):
        _, item = self._find(account.encode())
        if item:
            try:
                self._check(self.security.SecKeychainItemDelete(item))
            finally:
                self.foundation.CFRelease(item)
