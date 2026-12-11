"""DataUpdateCoordinator for GL.iNet routers.

GL.iNet firmware 4.x has no push channel reachable by an external client (the
``/rpc`` JSON-RPC bridge is request/response only; ubus ``subscribe`` is local to
the router, and there is no WebSocket/SSE/local-MQTT). So, like the IPMI
integration, this polls on a user-configurable interval.
"""

from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    GlinetApiClient,
    GlinetApiError,
    GlinetAuthError,
    GlinetConnectionError,
    GlinetError,
    GlinetInvalidResponseError,
)
from .const import (
    CONF_CONFIG_SCAN_INTERVAL,
    CONF_SCAN_INTERVAL,
    DATA_CLIENTS,
    DATA_CONFIGS,
    DATA_FEATURES,
    DATA_INFO,
    DATA_STATUS,
    DEFAULT_CONFIG_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    SVC_CABLE,
    SVC_DDNS,
    SVC_LED,
    SVC_MODEM,
    SVC_NETMODE,
    SVC_OVPN_SERVER,
    SVC_REPEATER,
    SVC_TAILSCALE,
    SVC_TETHERING,
    SVC_TOR,
    SVC_UPGRADE,
    SVC_VPN_CLIENT,
    SVC_WG_SERVER,
)

_LOGGER = logging.getLogger(__name__)

# Reads grouped by how fast their data changes. All are probed once on the first
# refresh; only the ones that succeed are polled afterwards, so models lacking a
# feature (no modem, no Tailscale, …) don't error every cycle.
#
# FAST: dynamic status, fetched every poll cycle.
_FAST_READS: tuple[tuple[str, str, str], ...] = (
    ("ddns", SVC_DDNS, "get_status"),
    ("vpn_client", SVC_VPN_CLIENT, "get_status"),
    ("wg_server", SVC_WG_SERVER, "get_status"),
    ("ovpn_server", SVC_OVPN_SERVER, "get_status"),
    ("tailscale", SVC_TAILSCALE, "get_status"),
    ("repeater", SVC_REPEATER, "get_status"),
    ("cable", SVC_CABLE, "get_status"),
    ("tethering", SVC_TETHERING, "get_status"),
    ("modem", SVC_MODEM, "get_status"),
)

# CONFIG: rarely changes; polled on the (configurable) config interval. Writes
# invalidate the relevant key so an edit reflects on the next refresh immediately.
_CONFIG_READS: tuple[tuple[str, str, str], ...] = (
    ("led", SVC_LED, "get_config"),
    ("ddns_config", SVC_DDNS, "get_config"),
    ("tor", SVC_TOR, "get_config"),
    ("netmode", SVC_NETMODE, "get_mode"),
    ("repeater_saved", SVC_REPEATER, "get_saved_ap_list"),
)

# SLOW: fixed long interval (e.g. an online firmware check that hits GL's servers).
_SLOW_READS: tuple[tuple[str, str, str], ...] = (
    ("firmware", SVC_UPGRADE, "check_firmware_online"),
)
_SLOW_READ_INTERVAL = timedelta(hours=6)
# Consecutive fast-read failures before the last good value is dropped.
_MAX_FAST_FAILURES = 3
# A failed throttled read is retried within this many seconds.
_RETRY_BACKOFF = 300


def parse_features(info: dict[str, Any]) -> set[str]:
    """Normalize ``hardware_feature``/``software_feature`` into a flat name set.

    GL.iNet returns feature info in a few shapes across models/firmware (a dict of
    booleans, a list of names, or nested dicts). This flattens whatever is present
    into a set of truthy feature names so platforms can gate model-specific
    entities (e.g. ``modem``, ``battery``).
    """
    features: set[str] = set()
    for key in ("hardware_feature", "software_feature", "feature"):
        block = info.get(key)
        if isinstance(block, dict):
            for name, value in block.items():
                if value:
                    features.add(name)
        elif isinstance(block, list):
            features.update(str(name) for name in block)
    return features


class GlinetDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator that polls a single GL.iNet router."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: GlinetApiClient,
    ) -> None:
        """Initialize the coordinator."""
        self.client = client
        self.entry = entry
        scan_interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        self._config_interval = entry.options.get(
            CONF_CONFIG_SCAN_INTERVAL, DEFAULT_CONFIG_SCAN_INTERVAL
        )
        self._info: dict[str, Any] = {}
        self._features: set[str] = set()
        # data key -> service supports being polled (set after first probe)
        self._supported: dict[str, bool] | None = None
        # Throttled-read caches: last value + monotonic timestamp of last fetch.
        self._slow_cache: dict[str, Any] = {}
        self._slow_last: dict[str, float] = {}
        # Last good value per fast read, served when a later cycle errors.
        self._last_fast: dict[str, Any] = {}
        self._fast_failures: dict[str, int] = {}
        self._info_last: float | None = None

        # Shared UI state (not from the router): the chosen VPN target and the
        # chosen repeater target (a saved-network label, see select/switch).
        self.vpn_target: Any = None
        self.repeater_target: Any = None

        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"GL.iNet {entry.title}",
            update_interval=timedelta(seconds=scan_interval),
        )

    def invalidate(self, *keys: str) -> None:
        """Force the next refresh to re-fetch these throttled (config/slow) reads.

        Called by write paths so a config edit is reflected immediately on the
        following ``async_request_refresh`` rather than waiting out the slow tier.
        """
        for key in keys:
            self._slow_last.pop(key, None)

    def invalidate_info(self) -> None:
        """Force the next refresh to re-fetch ``system.get_info`` (e.g. after a flash)."""
        if self._info_last is not None:
            self._info_last = float("-inf")

    @property
    def info(self) -> dict[str, Any]:
        """Return cached device info (model/firmware/mac)."""
        return self._info

    @property
    def supported_reads(self) -> dict[str, bool]:
        """Return which optional reads the router supports (empty before first probe)."""
        return dict(self._supported or {})

    @property
    def features(self) -> set[str]:
        """Return the set of detected feature flags."""
        return self._features

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch status + clients (and info on first run)."""
        try:
            # system.get_info is largely static — fetch once, then refresh on the slow
            # tier so a firmware upgrade is reflected in the device registry.
            now = self.hass.loop.time()
            if self._info_last is None:
                self._info = await self.client.get_info()
                self._features = parse_features(self._info)
                self._info_last = now
            elif now - self._info_last >= _SLOW_READ_INTERVAL.total_seconds():
                await self._refresh_info(now)

            status = await self.client.get_status()
            clients = await self.client.get_clients()
            configs = await self._fetch_optional()
        except GlinetAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except GlinetInvalidResponseError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="invalid_response",
                translation_placeholders={"method": err.method},
            ) from err
        except GlinetConnectionError as err:
            raise UpdateFailed(str(err)) from err
        except GlinetError as err:
            raise UpdateFailed(str(err)) from err

        return {
            DATA_INFO: self._info,
            DATA_STATUS: status,
            DATA_CLIENTS: clients,
            DATA_FEATURES: self._features,
            DATA_CONFIGS: configs,
        }

    async def _refresh_info(self, now: float) -> None:
        """Re-fetch ``system.get_info``; push a changed firmware version to the registry."""
        try:
            new_info = await self.client.get_info()
        except (GlinetConnectionError, GlinetAuthError):
            raise
        except GlinetApiError as err:
            _LOGGER.debug("Refreshing system.get_info failed: %s", err)
            self._info_last = now
            return
        self._info_last = now
        if not new_info:
            return
        old_fw = self._info.get("firmware_version")
        self._info = new_info
        self._features = parse_features(new_info)
        new_fw = new_info.get("firmware_version")
        if new_fw and new_fw != old_fw:
            registry = dr.async_get(self.hass)
            device = registry.async_get_device_by_identifier(
                (DOMAIN, self.config_entry.entry_id), self.config_entry.entry_id
            )
            if device is not None:
                registry.async_update_device(device.id, sw_version=new_fw)

    async def _fetch_optional(self) -> dict[str, Any]:
        """Poll the tiered control-surface reads, probing support on first run.

        FAST reads run every cycle; CONFIG reads run at the config interval; SLOW
        reads at a fixed long interval. A connection/auth failure propagates. An RPC
        error on the first (probe) cycle marks that service unsupported; on later
        cycles it is only logged and the read is retried next cycle.
        """
        first_run = self._supported is None
        if first_run:
            self._supported = {}

        configs: dict[str, Any] = {}
        for key, service, method in _FAST_READS:
            await self._fetch_one(key, service, method, configs, first_run)

        await self._fetch_throttled(
            _CONFIG_READS, self._config_interval, configs, first_run
        )
        await self._fetch_throttled(
            _SLOW_READS, _SLOW_READ_INTERVAL.total_seconds(), configs, first_run
        )
        return configs

    async def _fetch_one(
        self,
        key: str,
        service: str,
        method: str,
        configs: dict[str, Any],
        first_run: bool,
    ) -> None:
        """Fetch a single read into ``configs`` (every cycle), handling support."""
        if not first_run and not self._supported.get(key):
            return
        try:
            result = await self.client.call(service, method)
        except (GlinetConnectionError, GlinetAuthError):
            raise
        except GlinetApiError as err:
            if first_run:
                _LOGGER.debug("Read %s.%s unsupported: %s", service, method, err)
                self._supported[key] = False
            else:
                failures = self._fast_failures.get(key, 0) + 1
                self._fast_failures[key] = failures
                if failures >= _MAX_FAST_FAILURES:
                    _LOGGER.debug(
                        "Read %s.%s failed %d times, dropping last value: %s",
                        service, method, failures, err,
                    )
                    self._last_fast.pop(key, None)
                else:
                    _LOGGER.debug(
                        "Read %s.%s failed, keeping last value: %s", service, method, err
                    )
                    if key in self._last_fast:
                        configs[key] = self._last_fast[key]
            return
        self._supported[key] = True
        self._fast_failures.pop(key, None)
        if isinstance(result, dict):
            configs[key] = result
            self._last_fast[key] = result

    async def _fetch_throttled(
        self,
        reads: tuple[tuple[str, str, str], ...],
        interval: float,
        configs: dict[str, Any],
        first_run: bool,
    ) -> None:
        """Refresh throttled reads at most every ``interval`` s; reuse cache otherwise.

        ``invalidate(key)`` drops the key's timestamp so it re-fetches next cycle.
        """
        now = self.hass.loop.time()
        for key, service, method in reads:
            if not first_run and not self._supported.get(key):
                continue
            due = (key not in self._slow_last) or (now - self._slow_last[key] >= interval)
            if due:
                try:
                    result = await self.client.call(service, method)
                except (GlinetConnectionError, GlinetAuthError):
                    raise
                except GlinetApiError as err:
                    if first_run and reads is not _SLOW_READS:
                        _LOGGER.debug("Read %s.%s unsupported: %s", service, method, err)
                        self._supported[key] = False
                        continue
                    if first_run:
                        # Slow reads hit GL.iNet's cloud: a transient failure is not
                        # proof of "unsupported"; keep polling with backoff.
                        self._supported[key] = True
                    _LOGGER.debug(
                        "Read %s.%s failed, serving cached value: %s", service, method, err
                    )
                    self._slow_last[key] = now - interval + min(interval, _RETRY_BACKOFF)
                else:
                    self._supported[key] = True
                    self._slow_last[key] = now
                    if isinstance(result, dict):
                        self._slow_cache[key] = result
            if key in self._slow_cache:
                configs[key] = self._slow_cache[key]
