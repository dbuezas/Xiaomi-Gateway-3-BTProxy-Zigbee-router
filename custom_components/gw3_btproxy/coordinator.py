"""Polls the gateway: Bluetooth mode, and keeps the Zigbee router host running on the gateway.

The host ("gw3-btproxy zigbee", run by gw3-zigbee.sh) brings the router up after every reset of the chip and answers
its endpoint. Every other connection to the chip (switch on, switch off) stops the host first: openmiio_agent serves
one connection at a time, and every connection resets the chip. All of this goes through one lock."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from . import zigbee
from .const import CONF_ZIGBEE_IEEE, CONF_ZIGBEE_ROUTER, DOMAIN, UPDATE_INTERVAL
from .gateway import Gateway, GatewayError, HostStatus

_LOGGER = logging.getLogger(__name__)

ROUTER_OFF = "off"
ROUTER_UP = "up"
ROUTER_ERROR = "error"

# A hung connection to the Zigbee chip must not block every later poll (it did, for 21 hours).
CHIP_TIMEOUT = 90
PERMIT_SECONDS = 120
RETRY_MAX = 3600  # failed router restores are retried after 4, 8, 16 ... minutes, at most every hour


def _reason(err: BaseException) -> str:
    if isinstance(err, TimeoutError):
        return "the Zigbee chip did not answer in time"
    return repr(err)


class GatewayCoordinator(DataUpdateCoordinator[dict]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, gateway: Gateway, version: str) -> None:
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=timedelta(seconds=UPDATE_INTERVAL)
        )
        self.entry = entry
        self.gateway = gateway
        self.version = version  # the host on the gateway is restarted when it runs another version
        self.zigbee_lock = zigbee.chip_lock(gateway.host)
        self._router_state = ROUTER_OFF
        self._router_fails = 0
        self._router_retry_at = 0.0
        self._router_left = False  # the chip left ZHA but its own network was not restored yet
        self._interviewed_pid: str | None = None  # host process ZHA was last asked to read the router for

    @property
    def router_option(self) -> bool:
        return bool(self.entry.options.get(CONF_ZIGBEE_ROUTER))

    def _router_now(self) -> str:
        if not self.router_option:
            return ROUTER_OFF
        return ROUTER_ERROR if self._router_left else self._router_state

    def _push_router_state(self) -> None:
        """Show the result of a switch action right away (the options listener only refreshes on a change)."""
        if self.data is not None:
            self.async_set_updated_data({**self.data, "router": self._router_now()})

    async def _async_update_data(self) -> dict:
        try:
            # read-only when the gateway boot hook restores the mode; without the hook, "status" restores it
            bt = await self.gateway.bt_mode("status")
        except GatewayError as err:
            raise UpdateFailed(str(err)) from err
        return {"bt": bt, "router": await self._ensure_router()}

    async def _ensure_router(self) -> str:
        if not self.router_option or self._router_left:
            return self._router_now()  # left ZHA, own network not restored: switching off again retries the restore
        if self.zigbee_lock.locked():
            # a switch action (this instance's, or the old one's after a reload) runs; "off" is not known to be true
            return ROUTER_ERROR if self._router_state == ROUTER_OFF else self._router_state
        if self._router_fails and time.monotonic() < self._router_retry_at:
            return ROUTER_ERROR
        async with self.zigbee_lock:
            try:
                if await zigbee.zha_uses_chip(self.hass, self.gateway.host):
                    await self._stop_host()  # it would keep the chip's only connection from ZHA
                    raise zigbee.ZigbeeError("ZHA uses this chip as its own radio")
                await self._ensure_agent(zigbee.ZigbeeError)  # nothing else starts it after a gateway reboot
                host = await self.gateway.zigbee_host("status")
                if not host.running or host.version != self.version:
                    # not started since the gateway booted, gave up, or an older version (after an update)
                    if host.state == "refused":
                        _LOGGER.warning("The Zigbee router host on %s gave up: %s", self.gateway.host, host.detail)
                    host = await self._start_host(restart=host.running)
                    if not host.running:
                        raise zigbee.ZigbeeError(f"the router host gave up: {host.detail or host.state}")
                # a running host retries by itself (chip link lost, openmiio_agent restarted): no backoff here
                self._router_fails = 0
                self._router_state = ROUTER_UP if host.state == "up" else ROUTER_ERROR
                if host.state == "up":
                    self._link_zha(host.ieee)
                    self._reinterview(host)
                else:
                    _LOGGER.debug("Zigbee router host on %s: %s %s", self.gateway.host, host.state, host.detail)
            except Exception as err:  # noqa: BLE001
                self._router_fails += 1
                delay = min(UPDATE_INTERVAL * 2**self._router_fails, RETRY_MAX)
                self._router_retry_at = time.monotonic() + delay
                _LOGGER.warning("Zigbee router on %s: %r (next try in %d min)", self.gateway.host, err, delay // 60)
                self._router_state = ROUTER_ERROR
        return self._router_state

    async def _start_host(self, restart: bool = False) -> HostStatus:
        """Start the router host for ZHA's network (the chip lock is held). It gives up unless the chip is a router in
        that network, and then resets the chip. A host that gave up is started again by the poll, after a backoff."""
        if await zigbee.zha_uses_chip(self.hass, self.gateway.host):
            raise zigbee.ZigbeeError("ZHA uses this chip as its own radio")
        net = await zigbee.zha_network(self.hass)
        if restart:
            await self._stop_host()
        _LOGGER.info("Starting the Zigbee router host on %s", self.gateway.host)
        return await self.gateway.zigbee_host("start", zigbee.host_args(net))

    async def _stop_host(self) -> None:
        """Stop the router host, so the chip is free (the chip lock is held). The router keeps routing meanwhile."""
        try:
            host = await self.gateway.zigbee_host("stop")
        except GatewayError as err:
            raise HomeAssistantError(f"The gateway does not answer: {err}") from err
        if host.running:
            raise HomeAssistantError("The Zigbee router host on the gateway does not stop")

    def _link_zha(self, ieee: str) -> None:
        """Keep the chip's IEEE address and add it to this device's connections: Home Assistant then links this device
        with ZHA's device for the chip (and, by the gateway's MAC, with the Xiaomi Gateway 3 integration's)."""
        if not ieee or self.entry.data.get(CONF_ZIGBEE_IEEE) == ieee:
            return
        self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, CONF_ZIGBEE_IEEE: ieee})
        dr.async_get(self.hass).async_get_or_create(
            config_entry_id=self.entry.entry_id,
            identifiers={(DOMAIN, self.entry.unique_id)},
            connections={(dr.CONNECTION_NETWORK_MAC, self.entry.unique_id), (dr.CONNECTION_ZIGBEE, ieee)},
        )

    def _reinterview(self, host: HostStatus) -> None:
        """Once per host process: let ZHA read the router again if it does not know the host's endpoints."""
        if host.pid != self._interviewed_pid and host.ieee and zigbee.zha_reinterview(self.hass, host.ieee):
            self._interviewed_pid = host.pid

    def _set_option(self, on: bool) -> None:
        self.hass.config_entries.async_update_entry(self.entry, options={**self.entry.options, CONF_ZIGBEE_ROUTER: on})

    async def _check_chip_reachable(self) -> None:
        hass, host = self.hass, self.gateway.host
        if await zigbee.zha_uses_chip(hass, host):
            raise HomeAssistantError("ZHA uses this chip as its own radio; it cannot also be a router")
        try:
            await self._ensure_agent(HomeAssistantError)
        except GatewayError as err:
            raise HomeAssistantError(f"The gateway does not answer: {err}") from err

    async def _ensure_agent(self, error: type[Exception]) -> None:
        """openmiio_agent serves the chip on TCP 8888: start it unless it runs (as the Xiaomi Gateway 3 integration
        does, which installs it)."""
        agent = await self.gateway.zigbee_agent()
        if agent == "missing":
            raise error("/data/openmiio_agent is missing on the gateway: set up the Xiaomi Gateway 3 integration once")
        if agent != "up":
            raise error("openmiio_agent does not serve the gateway's Zigbee chip on TCP 8888")

    async def _refuse_zha_coordinator(self, chip: zigbee.Chip, net: zigbee.Network | None) -> None:
        """The chip holds ZHA's own network as coordinator (it once was ZHA's radio). The probe has just brought
        that duplicate coordinator up: reset it at once, then refuse."""
        if net and chip.network and zigbee.same_network(chip.network, net) and chip.node_type != "ROUTER":
            try:
                await asyncio.wait_for(zigbee.reset(self.gateway.host), CHIP_TIMEOUT)
            except Exception as err:  # noqa: BLE001  the refusal below is what matters
                _LOGGER.warning("Could not reset the chip: %r", err)
            raise HomeAssistantError(
                f"The chip holds the ZHA network as {chip.node_type} (a copy of ZHA's own network); it was reset, "
                "nothing else changed"
            )

    async def router_on(self) -> None:
        if self.zigbee_lock.locked():
            raise HomeAssistantError("The Zigbee chip is busy; try again in a minute")
        async with self.zigbee_lock:
            try:
                await self._check_chip_reachable()
                if not self.hass.services.has_service("zha", "permit"):
                    raise HomeAssistantError("ZHA is not set up")
                await self._stop_host()
                await self._join_locked()
            finally:
                self._push_router_state()

    async def _join_locked(self) -> None:
        hass, host = self.hass, self.gateway.host
        saved, joining = None, False
        try:
            net = await zigbee.zha_network(hass)
            chip = await asyncio.wait_for(zigbee.probe(host), CHIP_TIMEOUT)
            await self._refuse_zha_coordinator(chip, net)
            if not chip.is_router_of(net):
                if chip.node_type == "COORDINATOR":
                    # the gateway's own network: keep it, so switching off can give it back. No backup, no join:
                    # backup() raises unless the backup is complete and read back.
                    saved = await asyncio.wait_for(zigbee.backup(host, zigbee.backup_dir(hass), chip), CHIP_TIMEOUT)
                    _LOGGER.info("Saved the gateway's own Zigbee network before joining: %s", saved)
                elif chip.network:
                    _LOGGER.warning("The chip was a %s in another network (%s); it is not backed up", chip.node_type, chip.network)
                await hass.services.async_call("zha", "permit", {"duration": PERMIT_SECONDS}, blocking=True)
                joining = True  # from here the chip may have forgotten its own network
                try:
                    nwk = await asyncio.wait_for(zigbee.join(host, net), PERMIT_SECONDS + 30)
                finally:
                    try:
                        await hass.services.async_call("zha", "permit", {"duration": 0}, blocking=True)
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.warning("Could not close ZHA pairing: %r", err)
                _LOGGER.info("Gateway Zigbee chip joined channel %s PAN 0x%04X as router 0x%04X", net.channel, net.pan_id, nwk)
        except BaseException as err:  # also a cancel (HA stopping) in the middle of the join
            joined = False
            if joining and not isinstance(err, asyncio.CancelledError):
                # the join may have completed after all (just as the timeout fired)
                try:
                    joined = (await asyncio.wait_for(zigbee.probe(host), CHIP_TIMEOUT)).is_router_of(net)
                except Exception as perr:  # noqa: BLE001  unknown: restore below
                    _LOGGER.warning("Could not check the chip after the failed join: %r", perr)
            if joining and saved and not joined:
                # the chip left its own network for the join: give that network back now
                try:
                    await asyncio.wait_for(zigbee.restore(host, saved), 120)
                    _LOGGER.warning("Joining failed; the gateway's own Zigbee network was restored from %s", saved)
                except Exception as rerr:  # noqa: BLE001
                    _LOGGER.error("Joining failed and restoring %s failed too: %r", saved, rerr)
            if not joined:
                if self.router_option:
                    self._router_state = ROUTER_ERROR  # the chip was touched: "up" is no longer known
                if isinstance(err, (HomeAssistantError, asyncio.CancelledError)):
                    raise
                raise HomeAssistantError(f"Turning the Zigbee router on failed: {_reason(err)}") from err
            _LOGGER.warning("The join reported %r but the chip is a router in the ZHA network: keeping it", err)
        # joined (or already a router): from here on, failures are only warnings
        self._router_fails, self._router_left = 0, False
        self._set_option(True)
        try:
            started = await self._start_host()
            self._router_state = ROUTER_UP if started.state == "up" else ROUTER_ERROR
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("The chip joined, but its router host did not start (%r); the next poll tries again", err)
            self._router_state = ROUTER_ERROR

    async def router_off(self) -> None:
        if self.zigbee_lock.locked():
            raise HomeAssistantError("The Zigbee chip is busy; try again in a minute")
        if not self.router_option:
            return  # already off: never write an old backup over the chip's current network
        async with self.zigbee_lock:
            try:
                await self._check_chip_reachable()
                await self._stop_host()
                await self._leave_locked()
            finally:
                self._push_router_state()

    async def _leave_locked(self) -> None:
        hass, host = self.hass, self.gateway.host
        try:
            try:
                net = await zigbee.zha_network(hass)
            except Exception as err:  # noqa: BLE001  ZHA removed: leave whatever network the router is in
                _LOGGER.warning("ZHA's network is unknown (%r); leaving any network the chip routes for", err)
                net = None
            chip = await asyncio.wait_for(zigbee.probe(host), CHIP_TIMEOUT)
            await self._refuse_zha_coordinator(chip, net)
            if chip.node_type == "ROUTER" and (net is None or chip.is_router_of(net)):
                if not await asyncio.wait_for(zigbee.leave(host, net), CHIP_TIMEOUT):
                    raise zigbee.ZigbeeError("the chip was no longer a router")
                self._router_left = True
            backup = await hass.async_add_executor_job(zigbee.newest_backup, zigbee.backup_dir(hass), chip.ieee)
            if backup:
                await asyncio.wait_for(zigbee.restore(host, backup), 120)
                message = f"The gateway's Zigbee chip has its own network back (from `{backup}`), in Xiaomi's app."
            else:
                message = (
                    "The gateway's Zigbee chip left the ZHA network. There is no backup of its own network (it had "
                    "none when it first joined, or joined with version 0.2.x), so it has no network now: pair its "
                    "devices again in Mi Home."
                )
        except Exception as err:  # noqa: BLE001
            self._router_state = ROUTER_ERROR  # the chip was touched: "up" is no longer known
            if isinstance(err, HomeAssistantError):
                raise
            raise HomeAssistantError(f"Turning the Zigbee router off failed: {_reason(err)}. Try again.") from err
        # openmiio_agent stopped Xiaomi's Zigbee app when the chip was first used over TCP: its restart starts it again
        try:
            agent = await self.gateway.zigbee_agent(restart=True)
        except GatewayError as err:
            agent = repr(err)
        if agent != "up":
            _LOGGER.warning("openmiio_agent after its restart: %s; restart the gateway for Xiaomi's Zigbee app", agent)
        persistent_notification.async_create(hass, message, title="Gateway Zigbee router off", notification_id="gw3_btproxy_zigbee_off")
        self._router_left, self._router_fails, self._router_state = False, 0, ROUTER_OFF
        self._set_option(False)
