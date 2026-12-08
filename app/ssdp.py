"""Asyncio UPnP/SSDP responder on 239.255.255.250:1900 for Plex DVR discovery."""

from __future__ import annotations

import asyncio
import logging
import socket
import struct
from typing import Optional

from app.config import ConfigStore, is_mock_mode

logger = logging.getLogger("satbridge.ssdp")

SSDP_ADDR = "239.255.255.250"
SSDP_PORT = 1900


def _detect_lan_ip() -> str:
    """Best-effort detection of the primary non-loopback LAN IPv4 address."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 80))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


class _SSDPProtocol(asyncio.DatagramProtocol):
    def __init__(self, config_store: ConfigStore, lan_ip: str) -> None:
        self.config_store = config_store
        self.lan_ip = lan_ip
        self.transport: Optional[asyncio.DatagramTransport] = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr) -> None:
        msg = data.decode("utf-8", errors="ignore")
        if "M-SEARCH" not in msg:
            return
        if (
            "ssdp:all" not in msg
            and "upnp:rootdevice" not in msg
            and "urn:schemas-upnp-org:device:MediaServer:1" not in msg
        ):
            return
        cfg = self.config_store.load_config()
        location = f"http://{self.lan_ip}:{cfg.port}/device.xml"
        usn = f"uuid:satbridge-{cfg.device_id}::upnp:rootdevice"
        response = (
            "HTTP/1.1 200 OK\r\n"
            "CACHE-CONTROL: max-age=1800\r\n"
            "EXT:\r\n"
            f"LOCATION: {location}\r\n"
            "SERVER: Linux/5.15 UPnP/1.1 SatBridge/1.0\r\n"
            "ST: upnp:rootdevice\r\n"
            f"USN: {usn}\r\n"
            "\r\n"
        ).encode("utf-8")
        if self.transport is not None:
            try:
                self.transport.sendto(response, addr)
            except OSError:
                pass


class SSDPResponder:
    """Manages the UDP multicast SSDP listener lifecycle."""

    def __init__(self, config_store: ConfigStore) -> None:
        self.config_store = config_store
        self._transport: Optional[asyncio.DatagramTransport] = None
        self.running: bool = False

    async def start(self) -> None:
        cfg = self.config_store.load_config()
        if not cfg.ssdp_enabled or is_mock_mode():
            self.running = False
            return

        loop = asyncio.get_running_loop()
        lan_ip = _detect_lan_ip()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                except OSError:
                    pass
            sock.bind(("", SSDP_PORT))
            mreq = struct.pack("4s4s", socket.inet_aton(SSDP_ADDR), socket.inet_aton("0.0.0.0"))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            sock.setblocking(False)
            transport, _ = await loop.create_datagram_endpoint(
                lambda: _SSDPProtocol(self.config_store, lan_ip),
                sock=sock,
            )
            self._transport = transport
            self.running = True
            logger.info("SSDP responder listening on %s:%d (advertising %s:%d)", SSDP_ADDR, SSDP_PORT, lan_ip, cfg.port)
        except OSError as exc:
            sock.close()
            self.running = False
            logger.warning("SSDP responder unavailable: %s", exc)

    async def stop(self) -> None:
        if self._transport is not None:
            self._transport.close()
            self._transport = None
        self.running = False
