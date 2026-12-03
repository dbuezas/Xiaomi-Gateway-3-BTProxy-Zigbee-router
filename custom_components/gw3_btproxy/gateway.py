"""Talk to the Xiaomi Gateway 3 over telnet and install gw3-btproxy on it."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import socket
from dataclasses import dataclass
from pathlib import Path

from aiohttp import web

from .const import GW_DIR, GW_FILES, HOOK, HOOK_MARK, HOOK_PATH, SUPPORTED_FIRMWARES, SUPPORTED_MODELS

_LOGGER = logging.getLogger(__name__)

BIN_DIR = Path(__file__).parent / "bin"
START, DONE = "__GW3_START__", "__GW3_DONE__"


class GatewayError(Exception):
    """Telnet to the gateway failed."""


class UnsupportedModel(GatewayError):
    """The gateway is not a model this integration was tested on."""


class UnsupportedFirmware(UnsupportedModel):
    """The gateway runs a firmware this integration was not tested on."""


@dataclass
class HostStatus:
    """The status line of gw3-zigbee.sh: "<state> pid=... version=... [ieee=... nwk=...]", "exited <that line>"
    or "none". States: up, starting, error <why>, refused <why> (it gave up), stopped."""

    running: bool
    state: str  # first word; "none" when it has not run since the gateway booted
    detail: str = ""  # the reason after "error" / "refused"
    version: str = ""
    ieee: str = ""
    pid: str = ""

    @classmethod
    def parse(cls, line: str) -> HostStatus:
        words = line.split()
        running = not words or words[0] != "exited"
        if not running:
            words = words[1:]
        if not words or words[0] == "none":
            return cls(False, "none")
        keys = dict(w.split("=", 1) for w in words[1:] if "=" in w)
        detail = " ".join(w for w in words[1:] if "=" not in w)
        return cls(running, words[0], detail, keys.get("version", ""), keys.get("ieee", ""), keys.get("pid", ""))


class Gateway:
    """One telnet session per command; the gateway's telnetd logs in as admin without password."""

    def __init__(self, host: str) -> None:
        self.host = host
        self._lock = asyncio.Lock()

    async def run(self, cmd: str, timeout: float = 30) -> str:
        """Run a shell command and return its output."""
        async with self._lock:
            try:
                return await asyncio.wait_for(self._run(cmd), timeout)
            except (OSError, asyncio.TimeoutError) as err:
                raise GatewayError(f"telnet {self.host}: {err!r}") from err

    async def _run(self, cmd: str) -> str:
        reader, writer = await asyncio.open_connection(self.host, 23)
        try:
            buf = b""
            sent_login = sent_cmd = False
            while True:
                data = await reader.read(4096)
                if not data:
                    raise GatewayError("telnet closed")
                data = self._negotiate(data, writer)
                buf += data
                text = buf.decode("latin1")
                if not sent_login and re.search(r"login:\s*$", text):
                    writer.write(b"admin\r\n")
                    sent_login, buf = True, b""
                elif not sent_cmd and re.search(r"[#$]\s*$", text):
                    # the markers are split by quotes, so the echoed command line never matches them
                    writer.write(f'echo "__GW3_""START__"; {cmd}; echo "__GW3_""DONE__"\r\n'.encode())
                    sent_cmd, buf = True, b""
                elif sent_cmd and DONE in text and START in text:
                    out = text[text.index(START) + len(START) : text.index(DONE)]
                    return out.replace("\r", "").strip("\n")
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    @staticmethod
    def _negotiate(data: bytes, writer: asyncio.StreamWriter) -> bytes:
        """Refuse every telnet option and strip the negotiation bytes."""
        out = bytearray()
        i = 0
        while i < len(data):
            if data[i] == 255 and i + 2 < len(data) and data[i + 1] in (251, 252, 253, 254):
                reply = 254 if data[i + 1] in (251, 252) else 252  # WILL/WONT -> DONT, DO/DONT -> WONT
                writer.write(bytes([255, reply, data[i + 2]]))
                i += 3
                continue
            out.append(data[i])
            i += 1
        return bytes(out)

    async def mac(self) -> str:
        """The gateway's MAC address, used as the config entry's unique id ("" when there is none)."""
        out = (await self.run("grep ^mac= /data/miio/device.conf 2>/dev/null | cut -d= -f2")).strip().lower()
        return out if re.fullmatch(r"([0-9a-f]{2}:){5}[0-9a-f]{2}", out) else ""

    async def model(self) -> str:
        return (await self.run("grep ^model= /data/miio/device.conf 2>/dev/null | cut -d= -f2")).strip()

    async def firmware(self) -> str:
        return (await self.run("grep ^version= /etc/rootfs_fw_info 2>/dev/null | cut -d= -f2")).strip()

    async def check_model(self) -> None:
        """Raise unless the model and its firmware were tested (UnsupportedFirmware for the firmware)."""
        model = await self.model()
        if model not in SUPPORTED_MODELS:
            raise UnsupportedModel(model or "unknown")
        firmware = await self.firmware()
        if firmware not in SUPPORTED_FIRMWARES:
            raise UnsupportedFirmware(firmware or "unknown")

    async def bt_mode(self, action: str) -> bool:
        """Run gw3-btproxy.sh on|off|status; True when the proxy runs."""
        # a switch can wait up to 90 s for the lock (boot restore) and then needs up to 3 tries
        out = await self.run(f"sh {GW_DIR}/gw3-btproxy.sh {action}", timeout=270)
        lines = out.strip().splitlines()
        if any(line.startswith(("busy:", "cannot save", "unsupported firmware")) for line in lines):
            raise GatewayError(f"gw3-btproxy.sh {action}: {lines[-1]}")
        return lines[-1:] == ["on"]

    async def zigbee_host(self, action: str, args: str = "") -> HostStatus:
        """Run gw3-zigbee.sh start|stop|status: the Zigbee router host on the gateway."""
        out = await self.run(f"sh {GW_DIR}/gw3-zigbee.sh {action} {args}".rstrip(), timeout=60)
        lines = out.strip().splitlines()
        return HostStatus.parse(lines[-1] if lines else "")

    async def zigbee_agent(self, restart: bool = False) -> str:
        """Start openmiio_agent unless it runs (restart: restart it, which starts Xiaomi's Zigbee app again): it serves
        the Zigbee chip on TCP 8888. "up", "missing" or "down"."""
        out = await self.run(f"sh {GW_DIR}/gw3-zigbee.sh agent{' restart' if restart else ''}", timeout=40)
        lines = out.strip().splitlines()
        return lines[-1].removeprefix("agent ") if lines and lines[-1].startswith("agent ") else "down"

    async def install(self) -> bool:
        """Copy the bundled files and the boot hook to the gateway when they differ. True when something changed."""
        await self.check_model()  # never install on hardware this was not tested on
        local = await asyncio.get_running_loop().run_in_executor(None, _local_md5s)
        # chmod first: a file that was replaced but not made executable (interrupted install) is repaired here
        files = " ".join(GW_FILES)
        out = await self.run(f"cd {GW_DIR} && chmod +x {files} 2>/dev/null; md5sum {files} 2>/dev/null")
        remote = {line.split()[1]: line.split()[0] for line in out.splitlines() if len(line.split()) == 2}
        stale = [name for name in GW_FILES if remote.get(name) != local[name]]
        hook = await self._hook_stale(local[HOOK])
        if not stale and not hook:
            return False
        async with _FileServer(self.host) as url:
            if stale:
                await self._install_files(url, stale, local)
            if hook:
                await self._install_hook(url, local[HOOK])
        return True

    async def _hook_stale(self, md5: str) -> bool:
        """Whether the boot hook is missing or an older version of it. Someone else's hook is left alone."""
        out = await self.run(
            f"grep -q '^CUSTOM_STARTUP={HOOK_PATH}$' /etc/init.d/rcS && echo rcS; "
            f"[ -e {HOOK_PATH} ] && {{ md5sum {HOOK_PATH}; grep -q '{HOOK_MARK}' {HOOK_PATH} && echo ours; }}"
        )
        words = out.split()
        if "rcS" not in words:
            _LOGGER.warning("Gateway %s: /etc/init.d/rcS runs no %s; the boot hook is not installed", self.host, HOOK_PATH)
            return False
        if md5 in words:
            return False
        if HOOK_PATH in words and "ours" not in words:
            _LOGGER.warning(
                "Gateway %s: %s is not this integration's boot hook; it is left alone. Without the hook, telnet and "
                "the Bluetooth proxy do not come back by themselves after a gateway reboot",
                self.host,
                HOOK_PATH,
            )
            return False
        return True

    async def _install_hook(self, url: str, md5: str) -> None:
        """A broken hook could keep the gateway from booting normally: it is written next to its place, checked
        (complete, and valid sh), and only then made executable and moved in, which is atomic."""
        _LOGGER.info("Installing the boot hook %s on gateway %s", HOOK_PATH, self.host)
        new = f"{HOOK_PATH}.new"
        try:
            out = await self.run(
                f"mkdir -p {HOOK_PATH.rsplit('/', 1)[0]} && rm -f {new}; wget -q -O {new} {url}/{HOOK} && "
                f"sh -n {new} && md5sum {new}",
                timeout=60,
            )
        except GatewayError:
            out = ""
        if md5 not in out:
            await self.run(f"rm -f {new}")
            raise GatewayError(f"download of the boot hook failed: {out!r}")
        await self.run(f"chmod 755 {new} && mv {new} {HOOK_PATH}")

    async def _install_files(self, url: str, stale: list[str], local: dict[str, str]) -> None:
        _LOGGER.info("Installing %s on gateway %s", ", ".join(stale), self.host)
        for name in stale:
            try:
                out = await self.run(
                    f"rm -f {GW_DIR}/{name}.new; wget -q -O {GW_DIR}/{name}.new {url}/{name} && "
                    f"chmod +x {GW_DIR}/{name}.new && md5sum {GW_DIR}/{name}.new",
                    timeout=120,
                )
            except GatewayError:
                out = ""
            if local[name] not in out:
                try:
                    await self.run(f"rm -f {GW_DIR}/{name}.new")
                except GatewayError:
                    pass
                raise GatewayError(f"download of {name} failed: {out!r}")
        mv = " && ".join(f"mv {GW_DIR}/{n}.new {GW_DIR}/{n}" for n in stale)  # already executable
        if "gw3-btproxy" in stale and await self.bt_mode("status"):
            # The running proxy is replaced: move the files in (it keeps running from the old one), then restart it
            # under the script's lock. One detached command on the gateway, so it completes even if this telnet
            # session or Home Assistant goes away meanwhile.
            # In braces: run() appends "; echo DONE", and "&;" is a syntax error.
            await self.run(f"{{ (trap '' HUP; {mv} && sh {GW_DIR}/gw3-btproxy.sh restart) </dev/null >/dev/null 2>&1 & }}")
        else:
            await self.run(mv)


def _local_md5s() -> dict[str, str]:
    return {name: hashlib.md5((BIN_DIR / name).read_bytes()).hexdigest() for name in (*GW_FILES, HOOK)}


class _FileServer:
    """A short-lived HTTP server in Home Assistant that the gateway downloads the bundled files from."""

    def __init__(self, gateway_host: str) -> None:
        self._gateway_host = gateway_host
        self._runner: web.AppRunner | None = None

    async def __aenter__(self) -> str:
        app = web.Application()
        app.router.add_get("/{name}", self._serve)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "0.0.0.0", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # noqa: SLF001
        ip = await asyncio.get_running_loop().run_in_executor(None, _local_ip, self._gateway_host)
        return f"http://{ip}:{port}"

    async def __aexit__(self, *exc) -> None:
        if self._runner:
            await self._runner.cleanup()

    @staticmethod
    async def _serve(request: web.Request) -> web.StreamResponse:
        name = request.match_info["name"]
        if name not in (*GW_FILES, HOOK):
            raise web.HTTPNotFound
        return web.FileResponse(BIN_DIR / name)


def _local_ip(remote: str) -> str:
    """The address of this host as the gateway sees it."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((remote, 23))
        return s.getsockname()[0]
