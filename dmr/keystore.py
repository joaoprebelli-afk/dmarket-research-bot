"""The ONLY source of DMarket credentials.

Two ways in, both typed by the user at a hidden console prompt (never echoed, never in chat, files,
env vars, arguments, SQLite or logs):

- one-shot commands (`collect-once`, `account-once`): keys live in memory for one process only;
- the continuous bot (`python bot.py`): on first start the keys are validated and saved to the
  Windows Credential Manager (DPAPI-protected, per Windows user) under config.CREDENTIAL_TARGET;
  later starts read them silently. `python bot.py --forget-keys` deletes them.

Residual risk, accepted by the user for unattended operation: any program running as the same
Windows user can read that Credential Manager entry. tests/test_static.py enforces that no other
module imports getpass/ctypes, touches the Credential Manager, or constructs a signer.
"""
import getpass
import sys

from . import config
from .gateway import DMarketSigner


class KeyEntryRefused(SystemExit):
    pass


def require_interactive(what: str, stdin=None) -> None:
    stream = stdin or sys.stdin
    if not stream.isatty():
        raise KeyEntryRefused(f"{what} must be run interactively by a person in their own terminal")


def _prompt_keys(prompt=None, require_tty: bool = True) -> tuple[str, str, DMarketSigner]:
    if require_tty:
        require_interactive("entering DMarket keys")
    prompt = prompt or getpass.getpass
    pub = prompt("DMarket PUBLIC key (hidden): ").strip()
    sec = prompt("DMarket SECRET key (hidden): ").strip()
    try:
        return pub, sec, DMarketSigner(pub, sec)
    except ValueError as e:
        raise KeyEntryRefused(f"key check failed: {e}") from None


def prompt_signer(prompt=None, require_tty: bool = True) -> DMarketSigner:
    """One-shot commands: keys are used for this process only and never stored."""
    pub, sec, signer = _prompt_keys(prompt, require_tty)
    del pub, sec
    return signer


class WindowsCredentialStore:
    """Generic credential in the Windows Credential Manager, via advapi32 (standard library ctypes)."""

    _NOT_FOUND = 1168
    _CRED_TYPE_GENERIC = 1
    _CRED_PERSIST_LOCAL_MACHINE = 2

    def __init__(self, target: str = config.CREDENTIAL_TARGET):
        if sys.platform != "win32":
            raise OSError("the Windows Credential Manager is only available on Windows")
        import ctypes
        from ctypes import wintypes

        class FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

        class CREDENTIALW(ctypes.Structure):
            _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                        ("Comment", wintypes.LPWSTR), ("LastWritten", FILETIME),
                        ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                        ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD),
                        ("Attributes", ctypes.c_void_p), ("TargetAlias", wintypes.LPWSTR),
                        ("UserName", wintypes.LPWSTR)]

        api = ctypes.WinDLL("advapi32", use_last_error=True)
        api.CredWriteW.argtypes = [ctypes.POINTER(CREDENTIALW), wintypes.DWORD]
        api.CredWriteW.restype = wintypes.BOOL
        api.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.POINTER(ctypes.POINTER(CREDENTIALW))]
        api.CredReadW.restype = wintypes.BOOL
        api.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
        api.CredDeleteW.restype = wintypes.BOOL
        api.CredFree.argtypes = [ctypes.c_void_p]
        self._ct, self._api, self._CRED = ctypes, api, CREDENTIALW
        self.target = target

    def __repr__(self) -> str:
        return f"WindowsCredentialStore({self.target!r})"

    def read(self) -> tuple[str, str] | None:
        ct = self._ct
        pcred = ct.POINTER(self._CRED)()
        if not self._api.CredReadW(self.target, self._CRED_TYPE_GENERIC, 0, ct.byref(pcred)):
            err = ct.get_last_error()
            if err == self._NOT_FOUND:
                return None
            raise OSError(f"Credential Manager read failed (error {err})")
        try:
            c = pcred.contents
            blob = ct.string_at(c.CredentialBlob, c.CredentialBlobSize)
        finally:
            self._api.CredFree(pcred)
        pub, sep, sec = blob.decode("ascii", "strict").partition(":")
        if not sep:
            raise OSError("stored credential has an unexpected format")
        return pub, sec

    def write(self, pub: str, sec: str) -> None:
        ct = self._ct
        blob = f"{pub}:{sec}".encode("ascii")
        buf = (ct.c_ubyte * len(blob)).from_buffer_copy(blob)
        cred = self._CRED()
        cred.Type = self._CRED_TYPE_GENERIC
        cred.TargetName = self.target
        cred.Comment = "DMarket API keys for dmr-research (read-only research bot)"
        cred.CredentialBlobSize = len(blob)
        cred.CredentialBlob = ct.cast(buf, ct.POINTER(ct.c_ubyte))
        cred.Persist = self._CRED_PERSIST_LOCAL_MACHINE
        cred.UserName = "dmarket-api"
        if not self._api.CredWriteW(ct.byref(cred), 0):
            raise OSError(f"Credential Manager write failed (error {ct.get_last_error()})")

    def delete(self) -> bool:
        if self._api.CredDeleteW(self.target, self._CRED_TYPE_GENERIC, 0):
            return True
        err = self._ct.get_last_error()
        if err == self._NOT_FOUND:
            return False
        raise OSError(f"Credential Manager delete failed (error {err})")


def load_signer(store=None, prompt=None, require_tty: bool = True, out=print) -> DMarketSigner:
    """Continuous bot: use stored keys; on first start, prompt once, validate, then store."""
    store = store or WindowsCredentialStore()
    stored = store.read()
    if stored is not None:
        try:
            return DMarketSigner(*stored)
        except ValueError:
            raise KeyEntryRefused("stored DMarket keys are invalid; run `python bot.py --forget-keys` "
                                  "and start the bot again to re-enter them") from None
        finally:
            del stored
    out("No saved DMarket keys. Enter them once; they will be saved to the Windows Credential Manager.")
    pub, sec, signer = _prompt_keys(prompt, require_tty)
    try:
        store.write(pub, sec)
    finally:
        del pub, sec
    out(f"Keys saved to the Windows Credential Manager as '{store.target}'. "
        "Remove them any time with: python bot.py --forget-keys")
    return signer


def forget_keys(store=None) -> bool:
    return (store or WindowsCredentialStore()).delete()
