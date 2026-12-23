# ha-glinet — project notes

Home Assistant custom integration (HACS) for **GL.iNet firmware-4.x routers**
(GL-MT3000 "Beryl AX" and similar: GL-MT6000, GL-AXT1800, GL-AX1800, GL-A1300…).

## Architecture

- **Polling, not push.** Firmware 4.x exposes only a request/response JSON-RPC API
  at `POST /rpc` (`call`/`list`). There is no WebSocket/SSE, ubus `subscribe` is
  local-socket only, and MQTT is outbound-to-GoodCloud. So this uses a
  `DataUpdateCoordinator` polling on a user-configurable interval (default 30s),
  matching the IPMI integration's pattern.
- `api.py` — `GlinetApiClient`: async JSON-RPC, 3-step challenge/login auth, `sid`
  with transparent single re-auth on expiry. Typed errors: `GlinetAuthError`,
  `GlinetConnectionError`, `GlinetApiError`.
- `crypt_util.py` — pure-Python `md5_crypt`/`sha256_crypt`/`sha512_crypt` (no
  stdlib `crypt`, which is gone in Python 3.13). Verified byte-for-byte against
  stdlib `crypt` in `tests/test_crypt.py`.
- `coordinator.py` — fetches `system.get_info` (once), `system.get_status`,
  `clients.get_list`, plus optional control reads (wifi/led/vpn/tailscale) that are
  **probed once** and only polled if supported. Feature flags parsed from
  `hardware_feature`/`software_feature`.
- `parsers.py` — **all field extraction lives here**, each via candidate dotted
  paths with fallbacks. This is the one place to adjust if a field path differs on
  a given router/firmware.
- Platforms: `sensor`, `binary_sensor`, `select` (VPN chooser, repeater network),
  `switch`, `button`, `device_tracker`, `update`. **Design principle (v0.5.0): simple
  frequent actions are entities; complex/rare config is services.** Services in
  `services.py`: `block_client`, `scan_repeater` (`SupportsResponse.ONLY`),
  `connect_repeater` (ssid/password/identity/bssid), `set_wifi` (iface_name + ssid/key/
  **encryption**/hidden/enabled), `set_mode` (mode + **confirm:true**).
- **Polling is tiered** (v0.4.0): `_FAST_READS` every cycle (dynamic status);
  `_CONFIG_READS` on `CONF_CONFIG_SCAN_INTERVAL` (default 300s — led, ddns_config, tor,
  netmode, repeater_saved); `_SLOW_READS` fixed 6h (firmware). Write paths call
  `coordinator.invalidate(key)` so an edit re-reads immediately. Coordinator also holds
  `vpn_target` (the VPN select's chosen profile) and `repeater_target` (the repeater
  select's chosen saved-network label).
- **VPN** = one `select` (which profile → `coordinator.vpn_target`) + one `switch`
  (on/off, enforces single-active). Per-tunnel switches removed in v0.4.0.
- **Operating mode is service-only** (v0.5.0): `glinet.set_mode {mode, confirm:true}` →
  `netmode.set_mode`; refuses without `confirm`. Read-only Operating Mode sensor remains.
  (The v0.4.0 mode select + "Mode Change Armed" switch were removed.)
- **Wi-Fi config is service-only** (v0.5.0): the SSID/password `text` entities were
  removed; `glinet.set_wifi` handles ssid/key/encryption/hidden via `wifi.set_config`
  (full-config echo, `parsers.wifi_set_payload`). Per-radio on/off **switches** remain.
- **Repeater = one `switch` (on/off) + one `select` (which saved network)** (v0.7.0,
  mirrors the VPN pair). `GlinetRepeaterSwitch`: on = `repeater.connect {**saved_entry,
  remember:true}` to `coordinator.repeater_target`; off = `repeater.disconnect {}`; `is_on`
  = `parsers.repeater_connected`. `GlinetRepeaterNetworkSelect` (saved only): sets
  `repeater_target`; if connected, switches over immediately, else just records the target.
  `parsers.repeater_saved_option_map` builds unique labels (SSID, disambiguated by stored
  `protocol`/clone-MAC/index when names collide) → full saved entry (verified live — saved
  entry is `{ssid, manual, auto_portal, disguise, macaddr, protocol}`). The v0.6.x
  "Disconnect Repeater" button and the select's "Disconnected" option were **removed** —
  the switch owns on/off. Scanning/new-network connects stay services (the v0.4.0 scan
  button + scan sensor were removed).

## v0.8.0 notes (HA 2026.9+ modernization)

- **Minimum HA 2026.9, Python 3.14.** HA 2026.9 validates with probatio and `voluptuous` is no longer a guaranteed dependency, so use **`probatio`**
  (`import probatio as vol`-style) in `config_flow.py`/`services.py`. CI (tests +
  import-smoke) runs on Python 3.14 with `homeassistant>=2026.9`.
- State lives in **`entry.runtime_data`** (`GlinetConfigEntry` = `ConfigEntry[coordinator]`),
  not `hass.data`. Services are registered once in **`async_setup`** (not per entry).
  Options flow is `OptionsFlowWithReload` (no `__init__`, no manual update listener).
- Errors: services raise **`ServiceValidationError`** with `translation_domain/key`;
  messages live under `exceptions` in `strings.json` (identical copy in
  `translations/en.json`; keep them `cmp`-equal). Entities use `translation_key`s.
- **Coordinator probe/retry/backoff:** first cycle probes each optional read; a
  `GlinetApiError` *only then* marks a FAST/CONFIG read unsupported (never polled again);
  `_SLOW_READS` (firmware check hits GL.iNet's cloud) are exempt: a first-run error keeps
  them supported and retries with the <=300 s backoff. Later
  errors keep the last good value; a fast read is **dropped (entity unknown) after 3
  consecutive failures**. Throttled (config/slow) reads serve cache on error and retry
  within <=5 min (`_RETRY_BACKOFF`), important for `upgrade.check_firmware_online`
  (hits GL.iNet's cloud). `system.get_info` is on the 6h tier too; a changed
  `firmware_version` is pushed to the device registry as `sw_version`. Connection/auth
  errors map to `UpdateFailed` / `ConfigEntryAuthFailed`. API: HTTP 401/403 ->
  `GlinetAuthError`, >=500 / non-JSON -> `GlinetConnectionError`, other -> `GlinetApiError`.
- **Diagnostics** (`diagnostics.py`): `async_redact_data` with `TO_REDACT` = password, key,
  sid, mac, macaddr, bssid, ip, ipv4, ipv6, ssid, alias, name, hostname, ddns, domain,
  serial, sn, lan_mac, factory_mac, wan_mac, public_key, private_key, host.
- **Last boot sensor** (timestamp, derived from uptime, stabilized against jitter).
- **Reconfigure flow** (`async_step_reconfigure`): update host/password; unique id (the
  formatted MAC) must match (`_abort_if_unique_id_mismatch`). Legacy non-normalized MAC
  unique ids are migrated in `async_setup_entry`.
- Device trackers: unique id is the client MAC (`ScannerEntity` contract; if two GL.iNet entries see the same client only the first creates a tracker and HA logs the duplicate), enabled by
  default (property override, since `ScannerEntity` defines it as a property).
- **v0.9.0 tracker modes:** option `device_tracker_mode` = `off|all|selected` (legacy bool `enable_device_tracker` is read as fallback; none set -> `all`; new entries get `selected`). `selected` uses **config subentries** (`tracked_client`, `TrackedClientSubentryFlow`; data `{mac,name}`, unique_id = MAC); trackers are added with `config_subentry_id`, new subentries are picked up via `SIGNAL_CONFIG_ENTRY_CHANGED` (subentry add/remove does not reload the entry), registry entries without a subentry are pruned on setup; `off` removes them.
- Tests: `tests/test_coordinator.py` uses the conftest HA stubs (skipped under real HA).
  `tests/test_integration_ha.py` needs `pytest-homeassistant-custom-component`
  (`requirements_test_ha.txt`); CI runs it in the `test-ha` job, which the `tests` aggregator
  requires. Locally: `uv pip install -r requirements_test_ha.txt && uv run pytest -n auto`.
  It pins HA's `package_constraints.txt` via `-c`; bump that version together with the harness.

## v0.10.0 notes (firmware install progress)

- Update entity has `UpdateEntityFeature.PROGRESS`. `async_install` starts `upgrade_online`,
  sets `in_progress`, and spawns a background watcher (`upgrade_watch.watch_upgrade`, HA-free)
  polling `upgrade.get_online_upgrade_status` (`parsers.firmware_upgrade_progress`) every 2 s.
  Connection/auth error = router flashing/rebooting → `wait_for_return` polls `system.get_info`
  until it answers again (~15 min cap); the entity stays available + "installing" throughout
  (`in_progress` is set *before* the slow start call, so double-presses are refused). `in_progress` is an own `_installing` flag behind a property
  — HA's `async_install_with_progress` resets `_attr_in_progress` when `async_install` returns. A terminal status (2/5/7/9) with the
  RPC still answering ~60 s = failed; ~15 min cap. A second install while in progress is refused.
  On finish: `invalidate("firmware")` + `coordinator.invalidate_info()` + refresh, so the offered
  version/`sw_version` update and Install isn't re-offered stale. Task cancelled on entity removal.

## Auth flow (firmware 4.x)

1. `challenge {username:"root"}` → `{alg, salt, nonce, hash-method?}`
   (alg 1=md5_crypt, 5=sha256_crypt, 6=sha512_crypt; nonce TTL ~1s).
2. `cipher = crypt(password, "$alg$salt")`;
   `login_hash = HASH(f"{user}:{cipher}:{nonce}")` — HASH defaults to **md5**, but
   honors `hash-method` if the challenge advertises it (firmware 4.8+).
3. `login {username, hash}` → `{sid}`. Subsequent calls:
   `call [sid, service, method, params]`.
   **VPN services are hyphenated on the wire**: `wg-client`, `ovpn-client`,
   `wg-server`, `ovpn-server`.

## Verified against a real GL-MT3000 (firmware 4.8.1)

Read paths confirmed against a live router (`tools/dump_rpc.py` produces a redacted
dump). Key real shapes:

- Auth: `alg=1` (md5_crypt cipher), **`hash-method=sha256`** (outer hash). The
  client honors `hash-method`, so this works.

### v0.2.0 control-surface discovery (live, fw 4.8.1)

Discovery tooling: `tools/discover_control.py` (authenticated read + invalid-param
existence sweep) and `tools/verify_wifi_mode.py` (reversible write probes). The web
UI is **server-driven** (it pulls `ui.get_menu_list`/`ui.load_locales` at runtime),
and its JS asset is gated behind a `Sec-Fetch-*` header check — so method names come
from RPC probing, not the bundle. Confirmed:

- **Operating mode** = read via `netmode.get_mode` → `{mode:"router"|"ap"|"relay"|
  "wds"}`; set via **`netmode.set_mode {mode}`** (v0.3.0). The setter lives under the
  **`netmode`** service — which is why the v0.2.0 probes of `system`/`network`/`mwan`
  `set_mode` all returned -32601 (those services don't have it / don't exist). The
  `select` exposes Router/Access Point (relay/wds need an upstream AP → repeater flow).
  `system.get_status.system.mode` (int; 0=router) is a coarse fallback.
- **Repeater (Wi-Fi uplink) — CONFIRMED reads:** `repeater.get_status` →
  `{running, state(2=conn), state_s:"connected", ssid, signal(dBm), channel, connected,
  network:"wwan", ipv4:{...}, config:{...}}`; `repeater.scan` → `{res:[{ssid, bssid,
  band, channel, signal, encryption:{enabled,description}, saved}]}`; `repeater.connect`
  and `repeater.set_config` exist (need params). Drives the repeater binary sensor,
  upstream SSID/signal/state sensors, and `scan_repeater` service.
- **VPN client selector — CONFIRMED:** `vpn-client.get_status` +
  `vpn-client.set_tunnel {enabled, tunnel_id}` (already known). `select.py` exposes one
  selector (Off + each profile); pure label/dedup logic is in
  `parsers.vpn_client_option_map`/`vpn_client_active_tunnel`.
- **Other reads CONFIRMED:** `cable.get_status {status,mode}` (status≥2 = cable up),
  `tethering.get_status {status,devices}`, `tor.get_config {enable,countries,manual}`,
  `tor.get_status`, `ddns.get_config {enable_ddns}`, `modem.get_status {modems:[]}`
  (empty on MT3000 → modem entities gated off).
- **WiFi writes — RESOLVED (v0.3.0).** The v0.2.0 no-ops were a wrong param key. The
  real key is **`iface_name`** (the iface's `name`: `wifi2g`/`wifi5g`/`guest2g`/
  `guest5g`), NOT `iface`/`device`/`ifaces`. Confirmed by capturing the UI's own /rpc:
  - radio on/off: `wifi.set_config {iface_name, enabled}` (live-verified off→on→off).
  - SSID/password: `wifi.set_config {iface_name, ssid, key, encryption, hidden, device,
    hwmode, channel, htmode, txpower, random_bssid}` — the iface's full config echoed
    with the changed field (live-verified by round-tripping `hidden`). `parsers.
    wifi_set_payload` builds it; `wifi.set_txpower` exists for TX power.

### v0.3.0 control surface (captured via Chrome DevTools MCP)

The web UI is server-driven: page logic loads from `/views/gl-sdk4-ui-<view>.common.js`
(fetchable with `Sec-Fetch-*` headers) and write calls fire at runtime, so they had to
be captured live. Used a headless Chrome (chrome-devtools-mcp) authenticated by minting
a `sid` via `/rpc` and seeding it as the `Admin-Token` cookie (`?id=<sid>`), then read
`POST /rpc` request bodies. Confirmed writes now shipped as entities:

- **WiFi** radio on/off (per-iface switches) + SSID/password (text) — see above.
- **Operating mode**: `netmode.set_mode {mode}` / `netmode.get_mode` (select).
- **Tor**: `tor.set_config {enable, countries, manual}` (switch; shape live-verified).
- **Repeater on/off** (v0.7.0 switch): `repeater.connect {**saved_entry, remember:true}` /
  `repeater.disconnect {}`. Also seen: `repeater.set_config`, `enter/exit_bare_mode`,
  `get_saved_ap_list`, `remove_saved_ap`.
- **Firmware update — FULL CONTRACT (v0.6.0, captured from the UI's /rpc + view JS).**
  Check: `upgrade.check_firmware_online {}` → `{current_version, current_type,
    current_compile_time, prompt, version_new?}`, polled on a 6h throttle. ⚠️ **`prompt`
    is NOT "update available"** — it is `true` even when up to date (verified live on
    4.8.1, where the UI shows "Firmware is up-to-date"). The real signal is a non-empty
    **`version_new`** (the offered new version); `parsers.firmware_latest_version` reads
    `version_new` (cellular variant: `new_version`) and `firmware_update_available` keys
    off it. **Install** (the update entity's `async_install`):
    **`upgrade.upgrade_online {keep_config:true, keep_package:true}`** → `{need_reboot_flag?}`;
    the router downloads the image and reboots to flash it (settings kept), so the
    integration goes unavailable — we fire-and-return, no progress poll. Progress (if ever
    needed) is `upgrade.get_online_upgrade_status {}` → `{status, percent}` (status 1=in
    progress; 2/5/7/9=terminal; 4/6→router redirects to its `process` page). Local-image
    flash is `upgrade.upgrade_local`; `upgrade.get_config`/`set_config` hold `rc_upgrade`
    (preview/RC plan opt-in).
- Other writes seen in the view JS (not yet shipped): `ddns.set_config`,
  `network.set_advance_config`, `firewall.{set_port_forward,set_dmz,add/remove_port_forward}`,
  `clients.set_info`, `cable.set_config`, `tethering.{set_connect,disconnect}`.

⚠️ **`netmode.set_mode` is the one write confirmed from the UI contract but NOT
live-flipped** (switching to AP changes the LAN IP and would drop the integration's
connection). Treat router→ap as the user's deliberate, disruptive action.
- `system.get_status.system`: `uptime`, `cpu.temperature` (nested!), `load_average[]`,
  `memory_total`/`memory_free`/`memory_buff_cache`. Memory-used subtracts buff/cache.
- `system.get_status.network` is a **list** of interface dicts (`interface`,
  `online`, `up`) — connectivity is derived by scanning it (active iface = first
  online; e.g. `wwan` in repeater mode).
- `system.get_status.wifi` is a list of `{band, guest, up}` — drives the WiFi
  binary sensors.
- WAN IP comes from `ddns.get_status.ips[].ip[]`, not `system.get_status`.
- `clients.get_list` → `{clients:[{mac, alias, name, ip, online, iface, total_rx/tx}]}`;
  `alias` preferred for the display name.
- `system.get_info`: `board_info.model` = "GL.iNet GL-MT3000", `firmware_version`,
  top-level `mac`, `hardware_feature`/`software_feature` dicts.
- LED: `led.get_config` → `{led_enable}`.

## ⚠️ Still unverified (writes + a few reads)

- **VPN client status — RESOLVED** (via `tools/discover_vpn.py`): the per-protocol
  `wg-client`/`ovpn-client` `.get_status` don't exist; the unified
  **`vpn-client.get_status`** is the one. Shape:
  `{mode, status_list:[{enabled, name, tunnel_id}]}` — `mode != 0` = a client is
  active, and the `enabled` entry is the active profile. Read-only binary sensor
  "VPN Client" + diagnostic sensor "VPN Client Profile" use this. (Only `get_status`
  is confirmed; `wg-client`/`ovpn-client` expose `get_config_list` but it needs a
  parameter, and vpn-client **start/stop** params are still unknown → no write
  switch for the client yet. `tor.get_status`/`tor.get_config` also exist.)
- **wg-server** nests status under `server.status`; ovpn-server/tailscale are
  top-level. Tailscale `status:3` is treated as connected (heuristic ≥2).
- **`led.set_config {led_enable: bool}` — VERIFIED** (tools/verify_writes.py): the
  LED write path works end-to-end (flip + auto-revert confirmed on 4.8.1). The LED
  switch is trustworthy.
- VPN client config: `wg-client.get_config_list` / `ovpn-client.get_config_list`
  require `{group_id: N}` (group 0 was empty on the test router; the configured WG
  client is `tunnel_id:10`, in another group). `tools/vpn_control.py` scans groups
  and (with `--start`) confirms the start/stop method via a reversible cycle.
- **VPN client control — RESOLVED** (captured from the GL.iNet UI's own /rpc call):
  toggle a client tunnel with **`vpn-client.set_tunnel {enabled: bool, tunnel_id: N}`**.
  `tunnel_id` comes from `vpn-client.get_status.status_list[]` (each entry also has
  `group_id`/`peer_id`/`name`/`type`/`enabled`). The integration creates one
  `GlinetVpnClientSwitch` per tunnel. (The `enum_methods.py` sweep missed this only
  because `set_tunnel`/`get_tunnel` weren't in the probed method list.)
- **Other write payloads** (`wifi.set_config`, `clients.block_client`,
  `repeater.connect`) use documented method names but exact params are unconfirmed.
- **Firmware update — RESOLVED (v0.6.0)**: see the full contract above
  (`check_firmware_online.version_new` for availability, `upgrade.upgrade_online
  {keep_config, keep_package}` to install). The install path is shipped but **not
  live-flashed** (would reboot/reflash the router); discovered read-only from the UI's
  own /rpc + the `gl-sdk4-ui-upgrade`/`-home` view bundles via chrome-devtools.

## v0.9.1 semantics

- Auth failures are classified by RPC code (`-32000`/`-32002`) only, never message text;
  non-JSON → `GlinetConnectionError`, malformed error → `GlinetApiError`; re-login happens
  only if `_sid` still equals the sid that failed (no thundering re-login).
- Responses are read as bytes and decoded UTF-8 with `errors="replace"` (one warning per RPC label, never the payload); unparseable/non-dict replies raise `GlinetInvalidResponseError(GlinetConnectionError)` (`.method`) → config flow `invalid_response`, coordinator translated `UpdateFailed`.
- `parsers.client_count`: counts online clients when any client has an `online` field
  (0 if all offline); all clients only if none carry the field.
- Services invalidate relevant keys and refresh the coordinator after writes; config-flow
  validation always logs out and maps unexpected errors to `unknown`.
- CI: pinned `requirements_test.txt`; sharded `test-shard` jobs + `tests` aggregator.

## License

MIT. Clean-room — do NOT copy GPL code from python-glinet / gli-py or vendor their
`api_description.json`.

## Tests

`pytest -q` — no Home Assistant install required for `test_crypt.py` /
`test_api.py` / `test_parsers.py` (HA is stubbed where needed, following the
ha-awtrix test pattern).
