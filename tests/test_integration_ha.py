"""End-to-end tests against a real Home Assistant (skipped without the harness)."""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import timedelta
from unittest.mock import patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")
if getattr(sys.modules.get("homeassistant"), "_glinet_stub", False):  # pragma: no cover
    pytest.skip("Home Assistant is stubbed", allow_module_level=True)

from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMockResponse,
)

from custom_components.glinet import upgrade_watch
from custom_components.glinet.api import (
    GlinetApiClient,
    GlinetApiError,
    GlinetConnectionError,
    GlinetInvalidResponseError,
)
from custom_components.glinet.const import DOMAIN
from custom_components.glinet.diagnostics import async_get_config_entry_diagnostics

INFO = {
    "board_info": {"model": "GL.iNet GL-MT3000"},
    "firmware_version": "4.8.1",
    "mac": "94:83:c4:00:00:01",
    "hardware_feature": {"wifi": True},
    "software_feature": {},
}
STATUS = {
    "system": {
        "uptime": 10053.55,
        "cpu": {"temperature": 63},
        "load_average": [0.03, 0.03, 0],
        "memory_total": 503181312,
        "memory_free": 117669888,
        "memory_buff_cache": 133885952,
    },
    "network": [
        {"interface": "wan", "online": False, "up": False},
        {"interface": "wwan", "online": True, "up": True},
    ],
    "wifi": [
        {"band": "2.4G", "guest": False, "up": True},
        {"band": "5G", "guest": False, "up": True},
    ],
}
CLIENTS = [
    {"mac": "AA:BB:CC:00:00:01", "alias": "poseidon", "ip": "192.168.8.2", "online": True},
    {"mac": "AA:BB:CC:00:00:02", "name": "laptop", "ip": "192.168.8.3", "online": False},
]
WIFI_CONFIG = {
    "res": [
        {
            "band": "2G",
            "device": "mt798111",
            "hwmode": "11g/n/ax",
            "channel": 0,
            "htmode": "auto",
            "txpower": "Max",
            "random_bssid": True,
            "ifaces": [
                {"name": "wifi2g", "ssid": "Home", "key": "secret12",
                 "encryption": "sae-mixed", "guest": False, "hidden": False},
            ],
        }
    ]
}
REPEATER = {
    "running": True, "state": 2, "state_s": "connected",
    "ssid": "UpstreamNet", "signal": -55, "channel": 44,
}
RESPONSES = {
    ("ddns", "get_status"): {"ips": [{"interface": "wwan", "ip": ["203.0.113.7"]}]},
    ("ddns", "get_config"): {"enable_ddns": False},
    ("vpn-client", "get_status"): {
        "mode": 0,
        "status_list": [
            {"enabled": False, "name": "Home", "tunnel_id": 10, "type": "wireguard"},
            {"enabled": False, "name": "Work", "tunnel_id": 11, "type": "openvpn"},
        ],
    },
    ("wg-server", "get_status"): {"server": {"status": 0}, "peers": []},
    ("ovpn-server", "get_status"): {"status": 0},
    ("tailscale", "get_status"): {"status": 0},
    ("repeater", "get_status"): REPEATER,
    ("repeater", "get_saved_ap_list"): {
        "res": [
            {"ssid": "HomeWifi", "protocol": "dhcp"},
            {"ssid": "OfficeWifi", "protocol": "dhcp"},
        ]
    },
    ("repeater", "scan"): {
        "res": [{"ssid": "Net1", "bssid": "aa:bb:cc:dd:ee:ff", "band": "2g",
                 "channel": 1, "signal": -58,
                 "encryption": {"enabled": True, "description": "WPA2"}, "saved": False}]
    },
    ("cable", "get_status"): {"status": 0, "mode": 0},
    ("tethering", "get_status"): {"status": 0, "devices": []},
    ("modem", "get_status"): {"modems": []},
    ("led", "get_config"): {"led_enable": False},
    ("tor", "get_config"): {"enable": False, "countries": [], "manual": False},
    ("netmode", "get_mode"): {"mode": "router"},
    ("upgrade", "check_firmware_online"): {
        "current_version": "4.8.1", "version_new": "4.9.0", "prompt": True,
    },
    ("wifi", "get_config"): WIFI_CONFIG,
}


class Router:
    """Fake router recording writes and allowing per-test overrides."""

    def __init__(self) -> None:
        self.responses = dict(RESPONSES)
        self.calls: list[tuple[str, str, dict | None]] = []

    async def call(self, service, method, params=None, timeout=None):
        self.calls.append((service, method, params))
        key = (service, method)
        if key in self.responses:
            result = self.responses[key]
            if callable(result):
                result = await result()
            if isinstance(result, Exception):
                raise result
            return result
        if method.startswith(("set_", "start", "stop", "connect", "disconnect",
                              "upgrade_", "block_")):
            return {}
        raise GlinetApiError(f"unsupported {service}.{method}")

    def writes(self, service, method):
        return [p for s, m, p in self.calls if (s, m) == (service, method)]


@pytest.fixture(autouse=True)
def _enable(enable_custom_integrations):
    return


@pytest.fixture
def router():
    r = Router()

    async def get_info(self):
        return INFO

    async def get_status(self):
        return STATUS

    async def get_clients(self):
        return CLIENTS

    async def noop(self):
        return None

    async def call(self, service, method, params=None, timeout=None):
        return await r.call(service, method, params, timeout)

    with (
        patch.object(GlinetApiClient, "async_login", noop),
        patch.object(GlinetApiClient, "async_logout", noop),
        patch.object(GlinetApiClient, "get_info", get_info),
        patch.object(GlinetApiClient, "get_status", get_status),
        patch.object(GlinetApiClient, "get_clients", get_clients),
        patch.object(GlinetApiClient, "call", call),
        patch.object(GlinetApiClient, "test_connection", lambda self: get_info(self)),
    ):
        yield r


@pytest.fixture
async def entry(hass, router):
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        data={"host": "192.168.8.1", "password": "x"},
        unique_id="94:83:c4:00:00:01",
        title="GL.iNet GL-MT3000",
    )
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    return config_entry


def _by_unique(hass, entry, domain, suffix):
    reg = er.async_get(hass)
    for ent in er.async_entries_for_config_entry(reg, entry.entry_id):
        if ent.domain == domain and ent.unique_id == f"{entry.entry_id}_{suffix}":
            return ent.entity_id
    raise AssertionError(f"no {domain} entity with unique id suffix {suffix}")


async def test_entry_loads_and_entities(hass, entry):
    assert entry.state is ConfigEntryState.LOADED
    reg = er.async_get(hass)
    names = {
        e.entity_id: state.attributes.get("friendly_name")
        for e in er.async_entries_for_config_entry(reg, entry.entry_id)
        if (state := hass.states.get(e.entity_id))
    }
    base = "GL.iNet GL-MT3000"
    assert names["sensor.gl_inet_gl_mt3000_uptime"] == f"{base} Uptime"
    assert f"{base} LEDs" in names.values()
    assert f"{base} 2.4 GHz Wi-Fi" in names.values()
    assert f"{base} VPN Client" in names.values()
    assert f"{base} Last Boot" in names.values()
    assert any(k.startswith("update.") for k in names)
    assert any(k.startswith("binary_sensor.") and v == f"{base} Repeater"
               for k, v in names.items())
    trackers = {k: hass.states.get(k).state for k in names if k.startswith("device_tracker.")}
    assert sorted(trackers.values()) == ["home", "not_home"]
    assert all(not reg.async_get(k).disabled for k in trackers)


async def test_update_entity(hass, entry):
    state = hass.states.get(_by_unique(hass, entry, "update", "firmware"))
    assert state.state == "on"
    assert state.attributes["installed_version"] == "4.8.1"
    assert state.attributes["latest_version"] == "4.9.0"


async def test_switch_writes(hass, entry, router):
    led = _by_unique(hass, entry, "switch", "led")
    await hass.services.async_call("switch", "turn_on", {"entity_id": led}, blocking=True)
    assert router.writes("led", "set_config")[-1] == {"led_enable": True}

    vpn = _by_unique(hass, entry, "switch", "vpn_client")
    await hass.services.async_call("switch", "turn_on", {"entity_id": vpn}, blocking=True)
    assert router.writes("vpn-client", "set_tunnel")
    assert router.writes("vpn-client", "set_tunnel")[-1]["enabled"] is True


async def test_services(hass, entry, router):
    for name in ("block_client", "scan_repeater", "connect_repeater", "set_wifi", "set_mode"):
        assert hass.services.has_service(DOMAIN, name)
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, entry.entry_id), entry.entry_id
    )

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "set_mode",
            {"device_id": device.id, "mode": "ap", "confirm": False}, blocking=True,
        )
    assert not router.writes("netmode", "set_mode")

    await hass.services.async_call(
        DOMAIN, "set_mode",
        {"device_id": device.id, "mode": "ap", "confirm": True}, blocking=True,
    )
    assert router.writes("netmode", "set_mode") == [{"mode": "ap"}]

    resp = await hass.services.async_call(
        DOMAIN, "scan_repeater", {"device_id": device.id},
        blocking=True, return_response=True,
    )
    assert resp["networks"][0]["ssid"] == "Net1"


async def test_options_flow(hass, entry):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == "form"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"scan_interval": 60, "config_scan_interval": 300, "device_tracker_mode": "selected"},
    )
    await hass.async_block_till_done()
    assert result["type"] == "create_entry"
    assert entry.options["scan_interval"] == 60
    assert entry.options["device_tracker_mode"] == "selected"
    assert "enable_device_tracker" not in entry.options
    assert entry.state is ConfigEntryState.LOADED


async def test_reconfigure_flow(hass, entry):
    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "192.168.9.1", "password": "newpw"}
    )
    await hass.async_block_till_done()
    assert result["type"] == "abort"
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["host"] == "192.168.9.1"
    assert entry.data["password"] == "newpw"


async def test_diagnostics(hass, entry):
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["entry"]["data"]["password"] == "**REDACTED**"
    assert diag["entry"]["data"]["host"] == "**REDACTED**"
    assert diag["info"]["mac"] == "**REDACTED**"
    saved = diag["data"]["configs"]["repeater"]["ssid"]
    assert saved == "**REDACTED**"
    assert diag["supported_reads"]["repeater"] is True
    assert diag["supported_reads"]["modem"] is True


async def test_coordinator_resilience(hass, entry, router):
    sensor = _by_unique(hass, entry, "binary_sensor", "repeater")
    first = hass.states.get(sensor).state
    assert first == "on"
    router.responses[("repeater", "get_status")] = GlinetApiError("boom")

    now = dt_util.utcnow()
    states = []
    for i in range(1, 4):
        async_fire_time_changed(hass, now + timedelta(seconds=31 * i))
        await hass.async_block_till_done()
        states.append(hass.states.get(sensor).state)
    assert states[0] == first
    assert states[1] == first
    assert states[2] in ("unavailable", "unknown")


def _trackers(hass, entry):
    reg = er.async_get(hass)
    return {
        e.unique_id: e
        for e in er.async_entries_for_config_entry(reg, entry.entry_id)
        if e.domain == "device_tracker"
    }


async def _setup(hass, router, options=None):
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        data={"host": "192.168.8.1", "password": "x"},
        unique_id="94:83:c4:00:00:01",
        title="GL.iNet GL-MT3000",
        options=options or {},
    )
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    return config_entry


async def _add_client(hass, entry, mac):
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "tracked_client"), context={"source": "user"}
    )
    assert result["type"] == "form"
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"mac": mac}
    )
    await hass.async_block_till_done()
    return result


async def test_subentry_add_duplicate_remove(hass, router):
    entry = await _setup(hass, router, {"device_tracker_mode": "selected"})
    assert _trackers(hass, entry) == {}

    result = await _add_client(hass, entry, "AA:BB:CC:00:00:01")
    assert result["type"] == "create_entry"
    sub = next(iter(entry.subentries.values()))
    assert sub.data == {"mac": "aa:bb:cc:00:00:01", "name": "poseidon"}
    trackers = _trackers(hass, entry)
    assert list(trackers) == ["aa:bb:cc:00:00:01"]
    assert trackers["aa:bb:cc:00:00:01"].config_subentry_id == sub.subentry_id
    assert hass.states.get(trackers["aa:bb:cc:00:00:01"].entity_id).state == "home"

    dup = await _add_client(hass, entry, "aa-bb-cc-00-00-01")
    assert dup["type"] == "abort"
    assert dup["reason"] == "already_configured"

    bad = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "tracked_client"), context={"source": "user"}
    )
    bad = await hass.config_entries.subentries.async_configure(
        bad["flow_id"], {"mac": "nope"}
    )
    assert bad["errors"] == {"mac": "invalid_mac"}

    entity_id = trackers["aa:bb:cc:00:00:01"].entity_id
    hass.config_entries.async_remove_subentry(entry, sub.subentry_id)
    await hass.async_block_till_done()
    assert _trackers(hass, entry) == {}
    assert hass.states.get(entity_id) is None


async def test_mode_all_ignores_subentries(hass, router):
    entry = await _setup(hass, router, {"device_tracker_mode": "all"})
    assert len(_trackers(hass, entry)) == 2


async def test_mode_off_prunes(hass, router):
    entry = await _setup(hass, router)
    assert len(_trackers(hass, entry)) == 2
    hass.config_entries.async_update_entry(entry, options={"device_tracker_mode": "off"})
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _trackers(hass, entry) == {}


async def test_mode_selected_prunes_to_subentries(hass, router):
    entry = await _setup(hass, router)
    assert len(_trackers(hass, entry)) == 2
    hass.config_entries.async_update_entry(
        entry, options={"device_tracker_mode": "selected"}
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _trackers(hass, entry) == {}

    await _add_client(hass, entry, "aa:bb:cc:00:00:02")
    assert list(_trackers(hass, entry)) == ["aa:bb:cc:00:00:02"]
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert list(_trackers(hass, entry)) == ["aa:bb:cc:00:00:02"]


async def test_legacy_bool_fallback(hass, router):
    entry = await _setup(hass, router, {"enable_device_tracker": False})
    assert _trackers(hass, entry) == {}
    result = await hass.config_entries.options.async_init(entry.entry_id)
    key = next(k for k in result["data_schema"].schema if k == "device_tracker_mode")
    assert key.default() == "off"


async def test_options_select_mode(hass, entry):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"scan_interval": 30, "config_scan_interval": 300, "device_tracker_mode": "off"},
    )
    await hass.async_block_till_done()
    assert entry.options["device_tracker_mode"] == "off"
    assert _trackers(hass, entry) == {}


async def test_firmware_install_progress(hass, entry, router, monkeypatch):
    """Install shows progress, refuses a re-trigger, and clears after the reboot."""
    monkeypatch.setattr(upgrade_watch, "POLL_INTERVAL", 0)
    gate = asyncio.Event()
    seq: list = []

    async def status():
        await gate.wait()
        gate.clear()
        return seq.pop(0)

    router.responses[("upgrade", "get_online_upgrade_status")] = status
    eid = _by_unique(hass, entry, "update", "firmware")

    async def settle(pred):
        for _ in range(200):
            await asyncio.sleep(0)
            if pred(hass.states.get(eid)):
                return
        raise AssertionError(hass.states.get(eid))

    await hass.services.async_call("update", "install", {"entity_id": eid}, blocking=True)
    assert hass.states.get(eid).attributes["in_progress"] is True

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "update", "install", {"entity_id": eid}, blocking=True
        )
    assert len(router.writes("upgrade", "upgrade_online")) == 1

    seq.append({"status": 1, "percent": 40})
    gate.set()
    await settle(lambda st: st.attributes.get("update_percentage") == 40)

    # Router reboots; on return the firmware check no longer offers an update.
    router.responses[("upgrade", "check_firmware_online")] = {
        "current_version": "4.9.0", "prompt": True,
    }
    seq.append(GlinetConnectionError("rebooting"))
    gate.set()
    await settle(lambda st: st.attributes.get("in_progress") is False)
    await hass.async_block_till_done()
    st = hass.states.get(eid)
    assert st.state == "off"
    assert st.attributes["update_percentage"] is None


@pytest.mark.parametrize("flow", ["user", "reauth", "reconfigure"])
async def test_config_flow_invalid_response(hass, entry, flow):
    exc = GlinetInvalidResponseError("system.get_info")
    with patch("custom_components.glinet.config_flow._validate", side_effect=exc):
        if flow == "user":
            result = await hass.config_entries.flow.async_init(
                DOMAIN, context={"source": "user"}
            )
            data = {"host": "192.168.8.1", "password": "x"}
        elif flow == "reauth":
            result = await entry.start_reauth_flow(hass)
            data = {"password": "x"}
        else:
            result = await entry.start_reconfigure_flow(hass)
            data = {"host": "192.168.8.1", "password": "x"}
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], data
        )
    assert result["type"] == "form"
    assert result["errors"] == {"base": "invalid_response"}


async def test_coordinator_invalid_response_translated(hass, entry):
    coordinator = entry.runtime_data
    exc = GlinetInvalidResponseError("system.get_status")
    with patch.object(GlinetApiClient, "get_status", side_effect=exc):
        await coordinator.async_refresh()
    assert coordinator.last_update_success is False
    err = coordinator.last_exception
    assert err.translation_key == "invalid_response"
    assert err.translation_placeholders == {"method": "system.get_status"}


async def test_real_rpc_invalid_utf8_loads(hass, aioclient_mock):
    """Real _rpc over mocked HTTP: a bad byte in a client name must not break setup."""
    def reply(result: bytes) -> bytes:
        return b'{"jsonrpc":"2.0","id":1,"result":' + result + b"}"

    bodies = {
        "challenge": reply(b'{"alg":1,"salt":"abcd1234","nonce":"n","hash-method":"md5"}'),
        "login": reply(b'{"sid":"SID"}'),
        ("system", "get_info"): reply(json.dumps(INFO).encode()),
        ("system", "get_status"): reply(json.dumps(STATUS).encode()),
        ("clients", "get_list"): reply(
            b'{"clients":[{"mac":"aa:bb:cc:00:00:01","name":"caf\xe9","online":true}]}'
        ),
    }

    async def post(method, url, data=None, headers=None):
        req = data
        if req["method"] == "call":
            key = tuple(req["params"][1:3])
        else:
            key = req["method"]
        if key in bodies:
            return AiohttpClientMockResponse(method, url, response=bodies[key])
        return AiohttpClientMockResponse(
            method, url,
            response=b'{"jsonrpc":"2.0","id":1,"error":{"code":-32601,"message":"nope"}}',
        )

    aioclient_mock.post("http://192.168.8.1/rpc", side_effect=post)
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        data={"host": "192.168.8.1", "password": "x"},
        unique_id="94:83:c4:00:00:01",
    )
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
