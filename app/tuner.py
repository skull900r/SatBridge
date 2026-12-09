"""DVB-S2 hardware wrapper (dvbv5-zap, dvb-fe-tool) with full mock-mode support."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncGenerator, Dict, Optional

from app.config import ChannelEntry, ConfigStore, is_mock_mode

logger = logging.getLogger("satbridge.tuner")

TS_PACKET_SIZE = 188


def _build_mock_ts_chunk(lcn: int, seq: int) -> bytes:
    """Generate a valid 188-byte-aligned MPEG-TS chunk (PAT + PMT + PES payload)."""
    packets = bytearray()
    cc_pat = seq & 0x0F
    cc_pmt = seq & 0x0F
    cc_vid = seq & 0x0F

    # 1. PAT packet (PID 0x0000)
    pat = bytearray([0xFF] * TS_PACKET_SIZE)
    pat[0] = 0x47  # Sync byte
    pat[1] = 0x40  # PUSI=1, PID=0x0000
    pat[2] = 0x00
    pat[3] = 0x10 | cc_pat  # Payload only
    pat[4] = 0x00  # Pointer field
    # Minimal PAT section pointing program 1 -> PMT PID 0x0100
    pat[5:17] = bytes([0x00, 0xB0, 0x0D, 0x00, 0x01, 0xC1, 0x00, 0x00, 0x00, 0x01, 0xE1, 0x00])
    packets.extend(pat)

    # 2. PMT packet (PID 0x0100)
    pmt = bytearray([0xFF] * TS_PACKET_SIZE)
    pmt[0] = 0x47
    pmt[1] = 0x41  # PUSI=1, PID=0x0100
    pmt[2] = 0x00
    pmt[3] = 0x10 | cc_pmt
    pmt[4] = 0x00
    # Minimal PMT declaring H.264 video stream on PID 0x0101
    pmt[5:22] = bytes([
        0x02, 0xB0, 0x12, 0x00, 0x01, 0xC1, 0x00, 0x00,
        0xE1, 0x01, 0xF0, 0x00, 0x1B, 0xE1, 0x01, 0xF0, 0x00,
    ])
    packets.extend(pmt)

    # 3. Video PES/null packets (PID 0x0101)
    for i in range(6):
        pkt = bytearray([0x00] * TS_PACKET_SIZE)
        pkt[0] = 0x47
        pkt[1] = 0x41 if i == 0 else 0x01
        pkt[2] = 0x01
        pkt[3] = 0x10 | ((cc_vid + i) & 0x0F)
        tag = f"SATBRIDGE-MOCK-LCN-{lcn}-SEQ-{seq}".encode("ascii")
        pkt[4 : 4 + len(tag)] = tag
        packets.extend(pkt)

    return bytes(packets)


@dataclass
class TunerStatus:
    """Snapshot of current tuner state and RF telemetry."""

    state: str = "idle"  # idle | streaming | scanning
    mock_mode: bool = False
    adapter: int = 0
    frontend: int = 0
    adapter_present: bool = False
    active_lcn: Optional[int] = None
    active_channel_name: Optional[str] = None
    active_client: Optional[str] = None
    lock: bool = False
    signal_strength_dbm: float = -48.0
    snr_db: float = 0.0
    ber: int = 0
    started_at: Optional[float] = None
    extra: Dict[str, object] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, object]:
        return {
            "state": self.state,
            "mock_mode": self.mock_mode,
            "adapter": self.adapter,
            "frontend": self.frontend,
            "adapter_present": self.adapter_present,
            "active_lcn": self.active_lcn,
            "active_channel_name": self.active_channel_name,
            "active_client": self.active_client,
            "lock": self.lock,
            "signal_strength_dbm": round(self.signal_strength_dbm, 1),
            "snr_db": round(self.snr_db, 1),
            "ber": self.ber,
            "uptime_seconds": round(time.time() - self.started_at, 1) if self.started_at else 0.0,
        }


class TunerManager:
    """Manages exclusive access to the DVB-S2 USB tuner and exposes MPEG-TS streams."""

    def __init__(self, config_store: ConfigStore) -> None:
        self.config_store = config_store
        self._lock = asyncio.Lock()
        self._state: str = "idle"
        self._active_lcn: Optional[int] = None
        self._active_channel_name: Optional[str] = None
        self._active_client: Optional[str] = None
        self._started_at: Optional[float] = None
        self._active_proc: Optional[asyncio.subprocess.Process] = None
        self._stream_generation: int = 0

    @property
    def state(self) -> str:
        return self._state

    def is_busy(self) -> bool:
        return self._state in {"streaming", "scanning"}

    async def set_scanning(self, scanning: bool) -> None:
        """Transition tuner into or out of scanning state."""
        async with self._lock:
            if scanning:
                if self._state != "idle":
                    raise RuntimeError(f"Tuner is currently {self._state}")
                self._state = "scanning"
                self._started_at = time.time()
            else:
                if self._state == "scanning":
                    self._state = "idle"
                    self._started_at = None

    async def get_status(self) -> TunerStatus:
        """Query hardware signal telemetry via dvb-fe-tool or synthesize mock telemetry."""
        cfg = self.config_store.load_config()
        mock = is_mock_mode()
        adapter_path = Path(f"/dev/dvb/adapter{cfg.dvb_adapter}/frontend{cfg.dvb_frontend}")
        present = True if mock else adapter_path.exists()

        status = TunerStatus(
            state=self._state,
            mock_mode=mock,
            adapter=cfg.dvb_adapter,
            frontend=cfg.dvb_frontend,
            adapter_present=present,
            active_lcn=self._active_lcn,
            active_channel_name=self._active_channel_name,
            active_client=self._active_client,
            started_at=self._started_at,
        )

        if mock:
            # Realistic Astra 28.2E DVB-S2 telemetry with gentle variation
            wave = math.sin(time.time() / 5.0) * 0.4
            status.lock = True
            status.signal_strength_dbm = -44.2 + wave
            status.snr_db = 14.6 + wave if self._state != "idle" else 13.8 + wave
            status.ber = 0
            return status

        if not present:
            return status

        # Real hardware query via dvb-fe-tool (no shell=True)
        try:
            proc = await asyncio.create_subprocess_exec(
                "dvb-fe-tool",
                "-a",
                str(cfg.dvb_adapter),
                "-f",
                str(cfg.dvb_frontend),
                "--femon",
                "-c",
                "1",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=3.0)
            text = stdout.decode("utf-8", errors="ignore")
            status.lock = "LOCK" in text.upper()
            sig_m = re.search(r"Signal=\s*(-?\d+(?:\.\d+)?)dBm", text)
            if sig_m:
                status.signal_strength_dbm = float(sig_m.group(1))
            snr_m = re.search(r"C/N=\s*(-?\d+(?:\.\d+)?)dB", text)
            if snr_m:
                status.snr_db = float(snr_m.group(1))
            ber_m = re.search(r"BER=\s*(\d+)", text)
            if ber_m:
                status.ber = int(ber_m.group(1))
        except Exception:
            pass

        return status

    def resolve_channel(self, lcn: int) -> Optional[ChannelEntry]:
        """Strictly resolve an integer LCN against known unencrypted channels."""
        if not isinstance(lcn, int) or lcn <= 0:
            return None
        return self.config_store.get_channel_map().get(lcn)

    async def _terminate_proc(self, proc: Optional[asyncio.subprocess.Process]) -> None:
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
                except Exception:
                    pass

    async def stream_channel(
        self,
        lcn: int,
        client_host: str = "unknown",
        max_chunks: Optional[int] = None,
    ) -> AsyncGenerator[bytes, None]:
        """Stream MPEG-TS bytes for a validated LCN, preempting any prior stream on channel change."""
        channel = self.resolve_channel(lcn)
        if channel is None:
            raise KeyError(f"Unknown channel LCN: {lcn}")

        async with self._lock:
            if self._state == "scanning":
                raise RuntimeError("Tuner is currently scanning")
            if self._state == "streaming":
                old_proc = self._active_proc
                self._active_proc = None
                await self._terminate_proc(old_proc)
            self._stream_generation += 1
            my_gen = self._stream_generation
            self._state = "streaming"
            self._active_lcn = channel.lcn
            self._active_channel_name = channel.name
            self._active_client = client_host
            self._started_at = time.time()

        cfg = self.config_store.load_config()
        mock = is_mock_mode()

        try:
            if mock:
                seq = 0
                while (max_chunks is None or seq < max_chunks) and self._stream_generation == my_gen:
                    yield _build_mock_ts_chunk(channel.lcn, seq)
                    seq += 1
                    await asyncio.sleep(0.02)
            else:
                # Strictly pass argument list from validated channels.json; tsp -P zap outputs a clean SPTS for Plex
                delivery = "DVB-S2" if channel.delivery_system == "DVBS2" else "DVB-S"
                polarity = "horizontal" if channel.polarization == "H" else "vertical"
                modulation = "8-PSK" if channel.modulation == "PSK/8" else "QPSK"
                proc = await asyncio.create_subprocess_exec(
                    "tsp",
                    "-I",
                    "dvb",
                    "--adapter",
                    str(cfg.dvb_adapter),
                    "--lnb",
                    "Extended",
                    "--delivery-system",
                    delivery,
                    "--frequency",
                    str(channel.frequency_khz * 1000),
                    "--polarity",
                    polarity,
                    "--symbol-rate",
                    str(channel.symbol_rate),
                    "--fec-inner",
                    channel.fec,
                    "--modulation",
                    modulation,
                    "-P",
                    "zap",
                    str(channel.service_id),
                    "-O",
                    "file",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                if self._stream_generation != my_gen:
                    await self._terminate_proc(proc)
                    return
                self._active_proc = proc
                assert proc.stdout is not None
                assert proc.stderr is not None

                stderr_lines: list[str] = []

                async def _drain_stderr() -> None:
                    try:
                        while True:
                            line = await proc.stderr.readline()
                            if not line:
                                break
                            msg = line.decode("utf-8", errors="ignore").strip()
                            if msg:
                                stderr_lines.append(msg)
                                if len(stderr_lines) > 20:
                                    stderr_lines.pop(0)
                    except Exception:
                        pass

                stderr_task = asyncio.create_task(_drain_stderr())
                logger.info("Started tsp stream for LCN %d (%s, sid=%d)", channel.lcn, channel.name, channel.service_id)
                chunks = 0
                try:
                    while (max_chunks is None or chunks < max_chunks) and self._stream_generation == my_gen:
                        data = await proc.stdout.read(TS_PACKET_SIZE * 7)
                        if not data:
                            break
                        yield data
                        chunks += 1
                finally:
                    stderr_task.cancel()
                    if proc.returncode not in (None, 0) and chunks == 0:
                        logger.warning(
                            "tsp exited (rc=%s) with 0 bytes for LCN %d: %s",
                            proc.returncode,
                            channel.lcn,
                            " | ".join(stderr_lines[-5:]),
                        )
        finally:
            await self._cleanup_stream(my_gen)

    async def _cleanup_stream(self, generation: Optional[int] = None) -> None:
        if generation is not None and self._stream_generation != generation:
            return
        proc = self._active_proc
        self._active_proc = None
        await self._terminate_proc(proc)
        async with self._lock:
            if (generation is None or self._stream_generation == generation) and self._state == "streaming":
                self._state = "idle"
                self._active_lcn = None
                self._active_channel_name = None
                self._active_client = None
                self._started_at = None

    async def stop_all(self) -> None:
        """Stop any running tuner subprocess on shutdown."""
        await self._cleanup_stream(generation=None)
