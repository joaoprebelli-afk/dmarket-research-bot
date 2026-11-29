"""Persistent key storage for the continuous bot. Throwaway keys only; the real entry is never touched."""
import sys
import uuid

import pytest
from nacl.signing import SigningKey

from dmr import config, keystore
from dmr.keystore import KeyEntryRefused, load_signer


def keys():
    sk = SigningKey.generate()
    return sk.verify_key.encode().hex(), bytes(sk).hex()


class FakeStore:
    target = "fake"

    def __init__(self, stored=None):
        self.stored, self.writes = stored, 0

    def read(self):
        return self.stored

    def write(self, pub, sec):
        self.stored, self.writes = (pub, sec), self.writes + 1

    def delete(self):
        had, self.stored = self.stored is not None, None
        return had


def test_first_start_prompts_once_and_stores():
    pub, sec = keys()
    store, asked, msgs = FakeStore(), [], []
    answers = iter([pub, sec])
    signer = load_signer(store, prompt=lambda m: asked.append(m) or next(answers), require_tty=False,
                         out=msgs.append)
    assert len(asked) == 2 and store.writes == 1 and store.stored == (pub, sec)
    assert "redacted" in repr(signer)
    assert all(pub not in m and sec not in m for m in msgs)


def test_later_starts_use_stored_keys_without_prompt():
    store = FakeStore(keys())
    load_signer(store, prompt=lambda m: pytest.fail("must not prompt"), require_tty=True)
    assert store.writes == 0


def test_invalid_stored_keys_refused_without_echo():
    pub, _ = keys()
    _, other_sec = keys()
    with pytest.raises(KeyEntryRefused) as e:
        load_signer(FakeStore((pub, other_sec)), require_tty=False)
    assert pub not in str(e.value) and other_sec not in str(e.value) and "--forget-keys" in str(e.value)


def test_wrong_pair_at_first_start_is_not_stored():
    pub, _ = keys()
    _, sec = keys()
    store = FakeStore()
    answers = iter([pub, sec])
    with pytest.raises(KeyEntryRefused, match="does not match"):
        load_signer(store, prompt=lambda m: next(answers), require_tty=False, out=lambda m: None)
    assert store.stored is None


def test_no_saved_keys_and_no_terminal_refuses(monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with pytest.raises(KeyEntryRefused, match="interactively"):
        load_signer(FakeStore(), out=lambda m: None)


def test_forget_keys():
    store = FakeStore(keys())
    assert keystore.forget_keys(store) is True and store.stored is None
    assert keystore.forget_keys(store) is False


def test_real_target_name_is_project_specific():
    assert config.CREDENTIAL_TARGET == "dmr-research/dmarket"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Credential Manager only")
def test_windows_credential_manager_roundtrip_with_throwaway_entry():
    """Writes a throwaway key under a unique test target, reads it back, deletes it."""
    target = f"dmr-research/selftest-{uuid.uuid4().hex}"
    assert target != config.CREDENTIAL_TARGET
    store = keystore.WindowsCredentialStore(target)
    pub, sec = keys()
    try:
        assert store.read() is None
        store.write(pub, sec)
        assert store.read() == (pub, sec)
        assert target in repr(store) and sec not in repr(store)
        load_signer(store, prompt=lambda m: pytest.fail("must not prompt"))
    finally:
        store.delete()
    assert store.read() is None and store.delete() is False
