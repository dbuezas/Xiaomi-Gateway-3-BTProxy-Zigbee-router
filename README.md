# Xiaomi Gateway 3: Bluetooth proxy & Zigbee router

[![Open your Home Assistant instance and open this repository in HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=dbuezas&repository=Xiaomi-Gateway-3-BTProxy-Zigbee-router&category=integration)

A Home Assistant integration that puts both radios of a Xiaomi Gateway 3 (ZNDMWG03LM) to work:

- **Bluetooth proxy:** the gateway becomes an ESPHome Bluetooth proxy, for every Bluetooth device, not only Xiaomi
  ones (I use it for my eQ-3 thermostats).
- **Zigbee router:** the gateway's Zigbee chip joins your ZHA network as a router and extends the mesh. In ZHA you
  also get the gateway's LED as a light and its button as a remote.

Both run on the gateway itself. Both are optional.

## Install

You need a Xiaomi Gateway 3 (ZNDMWG03LM) with firmware 1.5.4_0090 or 1.5.7_0001. For the Zigbee router: ZHA with its
own coordinator.

1. Set up AlexxIT's [Xiaomi Gateway 3 integration](https://github.com/AlexxIT/XiaomiGateway3). It opens telnet on the
   gateway. After step 3 you can disable or remove it.
2. Click the HACS button above and download this integration. Restart Home Assistant.
3. [![Add the integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=gw3_btproxy)
   Enter the gateway's IP address.
4. On the device "Xiaomi Gateway 3 radios", switch on **Bluetooth proxy**, **Zigbee router**, or both.

## Use

| Entity | What it does |
|---|---|
| **Bluetooth proxy** (switch) | On: the gateway is an ESPHome Bluetooth proxy. Off: Xiaomi's own Bluetooth app runs, as before. |
| **Zigbee router** (switch) | On: the chip joins ZHA as a router (ZHA pairing opens for 2 minutes). Off: the chip gets the gateway's own Zigbee network back. |
| **Zigbee router state** (sensor) | `off`, `up` or `error`. |

Both come back by themselves after a gateway reboot.

- Devices paired to the gateway in Mi Home do not move to ZHA: pair them again in ZHA.
- With the proxy on, Xiaomi's Bluetooth sensors stop updating in AlexxIT's integration. Add them to Home Assistant's
  **Xiaomi BLE** integration instead (it needs each sensor's bindkey). To pair a new device in Mi Home, switch the
  proxy off.
- **Before you update the gateway firmware or remove this integration, switch the Zigbee router off.** Otherwise the
  chip stays a router in ZHA, and nothing gives it back its own network.

[How it works](HOW_IT_WORKS.md): the router in ZHA, the network backup, firmwares, the boot hook, recovery by hand,
development.
