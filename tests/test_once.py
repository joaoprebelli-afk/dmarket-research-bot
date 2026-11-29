"""F2/F3/F4: key-pair validation, hard limits, endpoint narrowing and prompt-only keys for collect-once.

All keys here are freshly generated throwaway keys. No network is used.
"""
import json
import sqlite3

import httpx
import pytest
from nacl.signing import SigningKey

from dmr import config
from dmr.collect import main, run_once
from dmr.gateway import BlockedRequest, BudgetExceeded, DMarketSigner, Gateway


def keypair():
    sk = SigningKey.generate()
    pub = sk.verify_key.encode().hex()
    return pub, bytes(sk).hex() + pub


def prompter(*answers):
    it = iter(answers)
    return lambda msg: next(it)


def ok_handler(request):
    p = request.url.path
    if p == "/marketplace-api/v2/offers":
        return httpx.Response(200, json={"items": []})
    if p.startswith("/marketplace-api/v1/targets-by-title/"):
        return httpx.Response(200, json={"orders": []})
    if p == "/trade-aggregator/v1/last-sales":
        return httpx.Response(200, json={"sales": []})
    return httpx.Response(404)


class Spy:
    def __init__(self, handler):
        self.handler, self.requests = handler, []

    def __call__(self, request):
        self.requests.append(request)
        return self.handler(request)


# ---- F2: key-pair validation -------------------------------------------------------------

def test_signer_rejects_mismatched_pair():
    pub_a, _ = keypair()
    _, sec_b = keypair()
    with pytest.raises(ValueError, match="does not match"):
        DMarketSigner(pub_a, sec_b)


def test_signer_rejects_64_byte_secret_with_wrong_tail():
    pub, sec = keypair()
    other, _ = keypair()
    with pytest.raises(ValueError, match="does not match"):
        DMarketSigner(pub, sec[:64] + other)


@pytest.mark.parametrize("pub,sec", [("zz", "00" * 32), ("00" * 31, "00" * 32), ("00" * 32, "00" * 10)])
def test_signer_rejects_malformed_keys_without_echoing_them(pub, sec):
    with pytest.raises(ValueError) as e:
        DMarketSigner(pub, sec)
    assert sec not in str(e.value) and pub not in str(e.value)


def test_signer_accepts_valid_pairs():
    pub, sec = keypair()
    DMarketSigner(pub, sec)
    DMarketSigner(pub.upper(), sec[:64])  # 32-byte seed form, uppercase public


# ---- F3: hard limits ---------------------------------------------------------------------

def test_call_budget_blocks_before_sending():
    spy = Spy(ok_handler)
    with Gateway(transport=httpx.MockTransport(spy), sleep=lambda s: None, max_calls=2) as g:
        g.get("/marketplace-api/v2/offers", {"gameId": "a8db", "limit": 1})
        g.get("/marketplace-api/v2/offers", {"gameId": "a8db", "limit": 1})
        with pytest.raises(BudgetExceeded):
            g.get("/marketplace-api/v2/offers", {"gameId": "a8db", "limit": 1})
    assert len(spy.requests) == 2


def test_retries_count_against_budget():
    spy = Spy(lambda r: httpx.Response(429))
    with Gateway(transport=httpx.MockTransport(spy), sleep=lambda s: None, max_calls=3, max_retries=10) as g:
        with pytest.raises(BudgetExceeded):
            g.get("/marketplace-api/v2/offers", {"gameId": "a8db", "limit": 1})
    assert len(spy.requests) == 3


def test_deadline_blocks_before_sending():
    now = [0.0]
    spy = Spy(ok_handler)
    with Gateway(transport=httpx.MockTransport(spy), sleep=lambda s: None, clock=lambda: now[0], deadline_s=120) as g:
        g.get("/marketplace-api/v2/offers", {"gameId": "a8db", "limit": 1})
        now[0] = 120.0
        with pytest.raises(BudgetExceeded):
            g.get("/marketplace-api/v2/offers", {"gameId": "a8db", "limit": 1})
    assert len(spy.requests) == 1


def test_backoff_never_sleeps_past_deadline():
    now = [0.0]
    slept = []
    spy = Spy(lambda r: httpx.Response(429, headers={"Retry-After": "30"}))
    with Gateway(transport=httpx.MockTransport(spy), sleep=slept.append, clock=lambda: now[0],
                 deadline_s=10, max_retries=3) as g:
        with pytest.raises(BudgetExceeded):
            g.get("/marketplace-api/v2/offers", {"gameId": "a8db", "limit": 1})
    assert slept == [] and len(spy.requests) == 1


@pytest.mark.parametrize("path", ["/exchange/v1/customized-fees", "/marketplace-api/v2/user/inventory"])
def test_narrowed_gateway_blocks_other_allowlisted_reads(path):
    spy = Spy(ok_handler)
    with Gateway(transport=httpx.MockTransport(spy), sleep=lambda s: None, endpoints=config.ONCE_ENDPOINTS) as g:
        with pytest.raises(BlockedRequest):
            g.get(path)
        with pytest.raises(BlockedRequest):
            g._client.get(path)  # hook enforces the narrowed set too
    assert spy.requests == []


def test_once_limits_are_the_approved_values():
    assert config.ONCE_TITLES == (
        "AK-47 | Redline (Field-Tested)",
        "AWP | Atheris (Field-Tested)",
        "M4A1-S | Decimator (Field-Tested)",
        "Glock-18 | Water Elemental (Field-Tested)",
        "USP-S | Cortex (Field-Tested)",
    )
    assert config.ONCE_ENDPOINTS == {"offers", "targets"}  # last-sales excluded (P2P not separable)
    assert config.ONCE_MAX_CALLS == 15 and config.ONCE_DEADLINE_S == 120.0
    assert len(config.ONCE_TITLES) * len(config.ONCE_ENDPOINTS) <= config.ONCE_MAX_CALLS


# ---- F4: collect-once end to end (mocked) --------------------------------------------------

def test_run_once_exact_scope_and_signed(tmp_path):
    pub, sec = keypair()
    spy = Spy(ok_handler)
    s = run_once(prompt=prompter(pub, sec), transport=httpx.MockTransport(spy),
                 db_path=tmp_path / "o.sqlite3", require_tty=False)
    assert s["status"] == "ok" and s["signed"] is True
    assert s["calls"] == 10 and len(spy.requests) == 10
    assert set(s["titles"]) == set(config.ONCE_TITLES)
    assert all(r.method == "GET" and r.headers["X-Request-Sign"].startswith("dmar ed25519 ") for r in spy.requests)
    paths = {r.url.path.split("/a8db/")[0] for r in spy.requests}
    assert paths == {"/marketplace-api/v2/offers", "/marketplace-api/v1/targets-by-title"}


def test_run_once_no_retries_on_429(tmp_path):
    pub, sec = keypair()
    spy = Spy(lambda r: httpx.Response(429))
    s = run_once(prompt=prompter(pub, sec), transport=httpx.MockTransport(spy),
                 db_path=tmp_path / "o.sqlite3", require_tty=False)
    assert len(spy.requests) == 10 and s["status"] == "partial"


def test_run_once_stops_on_first_401(tmp_path):
    pub, sec = keypair()
    spy = Spy(lambda r: httpx.Response(401, json={"Code": "Unauthorized"}))
    s = run_once(prompt=prompter(pub, sec), transport=httpx.MockTransport(spy),
                 db_path=tmp_path / "o.sqlite3", require_tty=False)
    assert s["status"] == "unauthorized" and len(spy.requests) == 1


def test_run_once_network_error_reports_type_only(tmp_path):
    pub, sec = keypair()

    def boom(r):
        raise httpx.ConnectError("boom", request=r)
    s = run_once(prompt=prompter(pub, sec), transport=httpx.MockTransport(boom),
                 db_path=tmp_path / "o.sqlite3", require_tty=False)
    assert s["status"] == "failed" and s["note"] == "network error: ConnectError"


def test_run_once_rejects_bad_pair_before_any_request(tmp_path):
    pub, _ = keypair()
    _, sec = keypair()
    spy = Spy(ok_handler)
    with pytest.raises(SystemExit, match="does not match"):
        run_once(prompt=prompter(pub, sec), transport=httpx.MockTransport(spy),
                 db_path=tmp_path / "o.sqlite3", require_tty=False)
    assert spy.requests == []


def test_run_once_refuses_non_interactive(monkeypatch, tmp_path):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with pytest.raises(SystemExit, match="interactively"):
        run_once(prompt=prompter("x", "y"), db_path=tmp_path / "o.sqlite3")


def test_cli_has_no_key_arguments():
    with pytest.raises(SystemExit):
        main(["collect-once", "--key", "abc"])
    with pytest.raises(SystemExit):
        main(["collect", "--signed"])


def test_secrets_absent_from_db_and_output(tmp_path, capsys):
    pub, sec = keypair()
    dbp = tmp_path / "o.sqlite3"
    s = run_once(prompt=prompter(pub, sec), transport=httpx.MockTransport(ok_handler), db_path=dbp, require_tty=False)
    print(json.dumps(s))
    out = capsys.readouterr().out
    raw = dbp.read_bytes()
    con = sqlite3.connect(dbp)
    dump = "\n".join(con.iterdump())
    for secret in (sec, sec[:64], pub):
        assert secret not in out and secret not in dump and secret.encode() not in raw
