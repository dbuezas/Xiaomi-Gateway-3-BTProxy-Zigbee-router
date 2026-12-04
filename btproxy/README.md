# gw3-btproxy

The Bluetooth proxy that runs on the Xiaomi Gateway 3: a single static Go binary (MIPS, about 6 MB RAM) that
owns the gateway's Bluetooth chip on `/dev/ttyS1` and speaks the ESPHome native API (plaintext) on port 6053.
Home Assistant sees it as an ESPHome Bluetooth proxy.

It supports raw advertisements, passive and active scanning, active connections (at most 2 at a time, a chip
limit), GATT discovery, read, write, descriptors, notifications and indications. It does not support cache
clearing or encryption, and it cannot pair (see below).

The Home Assistant integration in [`custom_components/gw3_btproxy`](../custom_components/gw3_btproxy) installs
this binary on the gateway and switches between it and Xiaomi's own Bluetooth app; see the
[main README](../README.md).

## Source

| File | What it does |
| --- | --- |
| `main.go` | Flags, startup, the serial port or TCP bridge |
| `bgapi.go` | BGAPI over the UART: SLIP from the chip, raw commands to it, one command at a time |
| `proxy.go` | Scanning, connections (connect, retries, cancel, watchdog), GATT procedures |
| `pairing.go` | Pairing, used only when the chip firmware has a security manager |
| `api.go` | ESPHome native API server: clients, send queues, request dispatch |
| `proto.go` | The minimal protobuf encoding the API needs |
| `serial_linux.go`, `serial_other.go` | UART setup on the gateway; a stub elsewhere |
| `zigbee.go` | `gw3-btproxy zigbee`: the Zigbee router host (see below) |
| `ezsp.go`, `ash.go` | EZSP 7..13 commands and callbacks, over ASH (framing, CRC, acknowledgements) |
| `gateway_io.go` | The gateway's RGB LED (GPIOs) and button (`/dev/input/event0`) |

## Build

```sh
./build.sh
```

It builds `gw3-btproxy-mipsle` for the gateway (MIPS32 little endian, soft float) and `gw3-btproxy` for this
machine, and copies the gateway binary and `../gateway/gw3-btproxy.sh` into `../custom_components/gw3_btproxy/bin/`.

The build is reproducible: it uses the Go version in `go.mod` (1.26.2; Go downloads it when this machine has
another one) and produces exactly the binary bundled in the integration, so you can check that binary against this
source (the build overwrites the bundled copy, so compare with the committed one):

```sh
./build.sh && git diff --quiet -- ../custom_components/gw3_btproxy/bin/gw3-btproxy && echo same
```

The version reported to Home Assistant comes from the integration's `manifest.json`.

## Options

| Flag | Default | |
| --- | --- | --- |
| `-serial` | `/dev/ttyS1` | the chip's UART |
| `-tcp host:port` | | use a TCP bridge to the UART instead (development) |
| `-listen` | `:6053` | ESPHome API address |
| `-name`, `-friendly-name` | `gw3-btproxy-` and the last 6 hex digits of the chip address, `Gateway BT Proxy` | names shown in Home Assistant (the name must differ per device) |
| `-mac` | from the chip address | MAC reported to Home Assistant |
| `-max-conn` | `2` | simultaneous connections (the chip allows 2) |
| `-active` | off | active scanning (Home Assistant can also switch it) |
| `-mtu` | `247` | largest ATT MTU to offer (23 = never exchange) |
| `-passkeys` | `/data/gw3-btproxy.passkeys` | `MAC PIN` lines, for pairing |
| `-v` | off | debug logging |

## Zigbee router host

`gw3-btproxy zigbee` is a second mode of the same binary: the host of the gateway's Zigbee chip while it is a
router in ZHA ([`HOW_IT_WORKS.md`](../HOW_IT_WORKS.md#zigbee) explains why). `../gateway/gw3-zigbee.sh` starts
and stops it.

| Flag | Default | |
| --- | --- | --- |
| `-tcp` | `127.0.0.1:8888` | the chip, as openmiio_agent serves it |
| `-epid`, `-pan`, `-channel` | | the network the chip must be a router in (decimal PAN ID); without them, any |
| `-status` | `/tmp/gw3-zigbee.status` | status line for the integration |
| `-button` | `/dev/input/event0` | the gateway's button (empty: none) |
| `-v` | off | debug logging (every ZCL frame in and out) |

It gives up (exit code 2) when the chip has no network stored, is not a router, routes for another network, or
left the network (ZHA removed it); the integration starts it again only after a backoff (4 minutes, doubling up to
an hour). On other errors, also when the chip resets by itself, it connects again after 5 s, doubling up to a
minute.

Like bellows on TCP ports, bring-up waits 2 s for an RSTACK the chip sends unasked before it sends RST, then 2.5 s
for the answer, three times: up to 13.5 s before it fails with "no RSTACK from the chip".

What I found about the Zigbee chip:

- EZSP 7, stack 6.6.2 (`0x6620`). After the version command, every frame has the EZSP 5..7 header
  (sequence, frame control, `0xFF`, `0x00`, frame id), as bellows' v5 handler sends it.
- EmberZNet 7.x (7.5.0: EZSP 13, `0x7500`) answers the first version command with its own version; the host then
  asks for that one, and from then on every frame has the EZSP 8 header (sequence, frame control low and high
  byte, 16-bit frame id), as bellows' v8 handler sends it. The commands the host uses are the same up to EZSP 13.
  This firmware has no `CONFIG_PACKET_BUFFER_COUNT` (`ERROR_INVALID_ID`).
- After a reset the chip sends garbled messages (correct first 11 bytes, then stale buffer memory) until
  `CONFIG_PACKET_BUFFER_COUNT` is set. The EZSP `echo` command is not affected, so it is the chip's packet buffers,
  not the link.
- The chip answers ZDO requests (node, active endpoints, simple descriptor) itself, from the endpoint added with
  `addEndpoint`; the host only answers ZCL.
- The button driver reports key 102 with value 0 when pressed and 1 when released. `basic_gw` reads it too, without
  a grab.
- The LED is one RGB LED: GPIO 57 red, 56 green, 54 blue (`/bin/set_led.sh r g b`), each only on or off.

## What I found about the Bluetooth chip

- Silicon Labs chip, BGAPI at 115200 baud: Bluetooth stack 2.13.10 with gateway firmware 1.5.4_0090 and 1.5.7_0001
  (chip firmware 1.4.0; the gateway update flashes the chip too). Commands to the chip are raw BGAPI;
  everything from the chip is SLIP-framed. SLIP-framed commands fail with 0x0195 "command incomplete".
- Xiaomi's firmware only forwards Xiaomi adverts in the legacy scan reports. With
  `le_gap_set_discovery_extended_scan_response(1)` every advert comes through. The proxy sets it again
  every time it starts scanning.
- The firmware has no security manager: every pairing command answers 0x0183 "not implemented", so
  the chip cannot pair, and a device that insists on pairing (an eQ-3 thermostat with its PIN on, for
  example) hangs up on it. The proxy checks at start and offers pairing to Home Assistant only when the
  chip can do it; it then types in the PIN listed for the device in the passkeys file.
- `system_reset(1)` puts the chip in DFU mode and it goes silent until a GPIO reset. Use `system_reset(0)`.
- A link that drops right after opening (0x23e) works on a retry, so the proxy retries up to 3 times.
- The chip reports errors as 0x02xx (HCI) and 0x04xx (ATT); the proxy passes the bare codes on, as ESPHome does.
- Hardware flow control (RTS/CTS), as Xiaomi's own app uses it (the Zigbee chip's UART has no CTS line at all). Without it the gateway drops received bytes now and then (the
  kernel's overrun counter, `oe:` in `/proc/tty/driver/serial`, reached 197 in a few hours). With it: none in my
  tests. One trap: this kernel's UART driver stops sending for good when CTS drops, which the chip does for ~130 ms
  after every reset, and never notices CTS coming back. So the proxy switches flow control on only once CTS is up,
  waits for CTS before every write, and after every chip boot event turns flow control off and on again, which
  clears the driver's pause.
- `/bin/app_monitor.sh` restarts Xiaomi's `silabs_ncp_bt` every 5 s when no process with that name runs, unless
  `/tmp/bt_dont_need_startup` exists. `reset_bt_target.sh` resets the chip: GPIO31 is the reset, and GPIO37 must be
  high, or the chip starts its bootloader. The proxy sets GPIO37 high before it pulses the reset.
- Firmwares before 1.5.4 (Bluetooth chip firmware 1.3.0) are not supported: there `daemon_miio.sh` supervises
  Xiaomi's app (and pulses the chip reset every ~7 s while it is not running), and the chip does not drive CTS, so
  the gateway loses received bytes (~3 to 200 in 3 minutes in my tests).

## Run it on another machine

Against the chip through a TCP bridge on the gateway: `stty -F /dev/ttyS1 min 1 time 0`, then
`nc -l -p 6000 </dev/ttyS1 >/dev/ttyS1`, with Xiaomi's app stopped (`touch /tmp/bt_dont_need_startup`, then
`killall silabs_ncp_bt`). Switch the
Bluetooth proxy off in Home Assistant first: without the boot hook, its poll would start the proxy on the UART in
the middle of the session.

```sh
./gw3-btproxy -tcp <gateway>:6000 -listen 127.0.0.1:6053 -v
```

[`../dev/devtest.sh`](../dev/devtest.sh) does all of this and runs the end-to-end test.
