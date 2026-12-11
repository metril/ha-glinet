"""Tests for the GL.iNet JSON-RPC client (auth, call wrapper, re-auth, errors)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from unittest.mock import MagicMock

import pytest

from custom_components.glinet.api import (
    GlinetApiClient,
    GlinetApiError,
    GlinetAuthError,
    GlinetConnectionError,
    GlinetInvalidResponseError,
)
from custom_components.glinet.crypt_util import crypt_password


class _FakeResp:
    def __init__(self, status: int, body: dict):
        self.status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def read(self):
        if isinstance(self._body, bytes):
            return self._body
        return json.dumps(self._body).encode()


class _FakeSession:
    """Returns queued JSON-RPC responses and records sent payloads."""

    def __init__(self, responses: list[dict], status: int = 200):
        self._responses = list(responses)
        self._status = status
        self.requests: list[dict] = []

    def post(self, url, json, timeout=None):
        self.requests.append(json)
        body = self._responses.pop(0)
        return _FakeResp(self._status, body)


def _challenge_body():
    return {"result": {"alg": 1, "salt": "abcd1234", "nonce": "noncenonce", "hash-method": "md5"}}


def _login_body(sid="SID123"):
    return {"result": {"username": "root", "sid": sid}}


@pytest.mark.asyncio
async def test_login_computes_correct_hash():
    session = _FakeSession([_challenge_body(), _login_body()])
    client = GlinetApiClient(session, "192.168.8.1", "secret")
    await client.async_login()

    # challenge then login were sent
    assert session.requests[0]["method"] == "challenge"
    assert session.requests[1]["method"] == "login"

    cipher = crypt_password("secret", 1, "abcd1234")
    expected = hashlib.md5(f"root:{cipher}:noncenonce".encode()).hexdigest()
    assert session.requests[1]["params"]["hash"] == expected


@pytest.mark.asyncio
async def test_login_honours_hash_method_sha256():
    body = {"result": {"alg": 6, "salt": "abcd1234", "nonce": "nnn", "hash-method": "sha256"}}
    session = _FakeSession([body, _login_body()])
    client = GlinetApiClient(session, "host", "pw")
    await client.async_login()

    cipher = crypt_password("pw", 6, "abcd1234")
    expected = hashlib.sha256(f"root:{cipher}:nnn".encode()).hexdigest()
    assert session.requests[1]["params"]["hash"] == expected


@pytest.mark.asyncio
async def test_call_passes_sid_and_service():
    session = _FakeSession(
        [_challenge_body(), _login_body("THESID"), {"result": {"model": "MT3000"}}]
    )
    client = GlinetApiClient(session, "host", "pw")
    result = await client.call("system", "get_info")

    assert result == {"model": "MT3000"}
    call_req = session.requests[-1]
    assert call_req["method"] == "call"
    assert call_req["params"][0] == "THESID"
    assert call_req["params"][1:3] == ["system", "get_info"]


@pytest.mark.asyncio
async def test_expired_sid_triggers_reauth_and_retry():
    session = _FakeSession(
        [
            _challenge_body(),
            _login_body("OLD"),
            {"error": {"code": -32000, "message": "Access denied"}},  # expired sid
            _challenge_body(),
            _login_body("NEW"),
            {"result": "ok"},
        ]
    )
    client = GlinetApiClient(session, "host", "pw")
    result = await client.call("system", "get_status")

    assert result == "ok"
    # final successful call used the refreshed sid
    assert session.requests[-1]["params"][0] == "NEW"


@pytest.mark.asyncio
async def test_non_auth_rpc_error_raises_api_error():
    session = _FakeSession(
        [
            _challenge_body(),
            _login_body(),
            {"error": {"code": -32601, "message": "Method not found"}},
        ]
    )
    client = GlinetApiClient(session, "host", "pw")
    with pytest.raises(GlinetApiError):
        await client.call("bogus", "method")


@pytest.mark.asyncio
async def test_bad_password_raises_auth_error():
    session = _FakeSession(
        [_challenge_body(), {"error": {"code": -32002, "message": "login failed"}}]
    )
    client = GlinetApiClient(session, "host", "pw")
    with pytest.raises(GlinetAuthError):
        await client.async_login()


@pytest.mark.asyncio
async def test_get_clients_unwraps_list():
    session = _FakeSession(
        [
            _challenge_body(),
            _login_body(),
            {"result": {"clients": [{"mac": "aa", "online": True}]}},
        ]
    )
    client = GlinetApiClient(session, "host", "pw")
    clients = await client.get_clients()
    assert clients == [{"mac": "aa", "online": True}]


@pytest.mark.asyncio
async def test_non_json_body_raises_invalid_response():
    client = GlinetApiClient(_FakeSession([b"{not json"]), "h", "pw")
    with pytest.raises(GlinetInvalidResponseError):
        await client._rpc("challenge", {})


@pytest.mark.asyncio
async def test_non_dict_body_raises_invalid_response():
    client = GlinetApiClient(_FakeSession([["not", "a", "dict"]]), "h", "pw")
    with pytest.raises(GlinetInvalidResponseError) as exc:
        await client._rpc("challenge", {})
    assert exc.value.method == "challenge"
    assert isinstance(exc.value, GlinetConnectionError)


def _clients_client(*bodies):
    client = GlinetApiClient(_FakeSession(list(bodies)), "host", "pw")
    client._sid = "SID"
    return client


def _clients_bytes(name: bytes) -> bytes:
    return b'{"result":{"clients":[{"mac":"aa","name":"' + name + b'"}]}}'


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [b"caf\xe9", b"caf\xc3"])
async def test_invalid_utf8_is_replaced(name):
    client = _clients_client(_clients_bytes(name))
    clients = await client.get_clients()
    assert clients[0]["name"] == "caf\ufffd"


@pytest.mark.asyncio
async def test_invalid_utf8_warns_once_per_label_without_payload(caplog):
    client = _clients_client(
        _clients_bytes(b"secret\xe9"), _clients_bytes(b"secret\xe9")
    )
    with caplog.at_level(logging.WARNING):
        await client.get_clients()
        await client.get_clients()
    warnings = [r for r in caplog.records if "UTF-8" in r.getMessage()]
    assert len(warnings) == 1
    assert "clients.get_list" in warnings[0].getMessage()
    assert "secret" not in caplog.text


@pytest.mark.asyncio
async def test_raw_control_char_stays_strict():
    client = _clients_client(_clients_bytes(b"a\x01b"))
    with pytest.raises(GlinetInvalidResponseError) as exc:
        await client.get_clients()
    assert exc.value.method == "clients.get_list"


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"", b"<html>nope</html>"])
async def test_empty_or_html_body_invalid_response(body):
    client = _clients_client(body)
    with pytest.raises(GlinetInvalidResponseError):
        await client.get_clients()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "exc"),
    [
        (502, GlinetConnectionError),
        (503, GlinetConnectionError),
        (401, GlinetAuthError),
        (403, GlinetAuthError),
        (404, GlinetApiError),
    ],
)
async def test_http_status_mapping(status, exc):
    client = GlinetApiClient(_FakeSession([{}], status=status), "h", "pw")
    with pytest.raises(exc):
        await client._rpc("challenge", {})


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("192.168.8.1", "http://192.168.8.1"),
        ("https://router.lan/", "https://router.lan"),
        ("http://10.0.0.1:8080", "http://10.0.0.1:8080"),
    ],
)
def test_base_url(host, expected):
    assert GlinetApiClient(MagicMock(), host, "pw").base_url == expected


@pytest.mark.asyncio
async def test_login_text_in_message_is_not_auth_error():
    # Only RPC codes classify auth failures; a stray "login" in the text must not.
    session = _FakeSession(
        [
            _challenge_body(),
            _login_body(),
            {"error": {"code": -1, "message": "login service unavailable"}},
        ]
    )
    client = GlinetApiClient(session, "host", "pw")
    with pytest.raises(GlinetApiError):
        await client.call("x", "y")


@pytest.mark.asyncio
@pytest.mark.parametrize("err", ["boom", ["x"], 5])
async def test_malformed_error_raises_api_error(err):
    client = GlinetApiClient(_FakeSession([{"error": err}]), "h", "pw")
    with pytest.raises(GlinetApiError):
        await client._rpc("call", [])


@pytest.mark.asyncio
async def test_reauth_skips_login_when_sid_already_replaced():
    session = _FakeSession(
        [
            _challenge_body(),
            _login_body("OLD"),
            {"error": {"code": -32000, "message": "Access denied"}},
            {"result": "ok"},
        ]
    )
    client = GlinetApiClient(session, "host", "pw")
    orig_post = session.post

    def post(url, json, timeout=None):
        # A concurrent caller refreshes the sid while our call is in flight.
        if json["method"] == "call" and json["params"][0] == "OLD":
            client._sid = "NEWER"
        return orig_post(url, json, timeout)

    session.post = post
    assert await client.call("system", "get_status") == "ok"
    assert [r["method"] for r in session.requests].count("login") == 1
    assert session.requests[-1]["params"][0] == "NEWER"
