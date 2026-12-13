"""DVB-S2 hardware wrapper (dvbv5-zap, dvb-fe-tool) with full mock-mode support."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncGenerator, Awaitable, Callable, Dict, Optional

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
    bytes_streamed: int = 0
    last_tune_ms: Optional[float] = None
    last_error: Optional[str] = None
    self_heal_retries: int = 0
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
            "bytes_streamed": self.bytes_streamed,
            "last_tune_ms": round(self.last_tune_ms, 1) if self.last_tune_ms is not None else None,
            "last_error": self.last_error,
            "self_heal_retries": self.self_heal_retries,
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
        self._aux_proc: Optional[asyncio.subprocess.Process] = None
        self._stream_generation: int = 0
        self._bytes_streamed: int = 0
        self._last_tune_ms: Optional[float] = None
        self._last_error: Optional[str] = None
        self._self_heal_retries: int = 0
        self._last_release_mono: float = 0.0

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
        if (
            not mock
            and self._state == "streaming"
            and self._active_proc is None
            and self._aux_proc is None
            and self._started_at is not None
            and (time.time() - self._started_at) > 5.0
        ):
            logger.warning("Self-healed stale STREAMING state with no active tuner process")
            self._state = "idle"
            self._active_lcn = None
            self._active_channel_name = None
            self._active_client = None
            self._started_at = None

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
            bytes_streamed=self._bytes_streamed,
            last_tune_ms=self._last_tune_ms,
            last_error=self._last_error,
            self_heal_retries=self._self_heal_retries,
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
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
                except Exception:
                    pass

    async def _reap_orphan_tuner_procs(self) -> int:
        """Self-healing: reap any orphaned dvbv5-zap/tsp processes owned by our UID via /proc."""
        killed = 0
        my_uid = os.getuid()
        my_pid = os.getpid()
        proc_root = Path("/proc")
        if proc_root.is_dir():
            for entry in proc_root.iterdir():
                if not entry.name.isdigit():
                    continue
                pid = int(entry.name)
                if pid == my_pid:
                    continue
                try:
                    if entry.stat().st_uid != my_uid:
                        continue
                    comm = (entry / "comm").read_text(encoding="utf-8", errors="ignore").strip()
                    if comm in {"dvbv5-zap", "tsp"}:
                        os.kill(pid, signal.SIGKILL)
                        killed += 1
                except Exception:
                    continue
        if killed:
            logger.warning("Reaped %d orphaned tuner process(es)", killed)
            await asyncio.sleep(0.3)
        return killed

    async def force_reset(self) -> Dict[str, object]:
        """Force-stop any active or orphaned tuner processes and return tuner to idle."""
        self._stream_generation += 1
        await self._cleanup_stream(generation=None)
        reaped = await self._reap_orphan_tuner_procs()
        async with self._lock:
            self._state = "idle"
            self._active_lcn = None
            self._active_channel_name = None
            self._active_client = None
            self._started_at = None
        logger.info("Manual tuner reset completed (reaped=%d)", reaped)
        return {"status": "reset", "state": self._state, "reaped_processes": reaped}

    async def reset_usb(self) -> Dict[str, object]:
        """Release the tuner and touch .usb-reset-trigger for zero-sudo USB hardware reset."""
        from datetime import datetime, timezone
        from app.config import atomic_write_bytes

        await self.force_reset()
        trigger_path = self.config_store.data_dir / ".usb-reset-trigger"
        payload = f"usb-reset-requested-at={datetime.now(timezone.utc).isoformat()}\n".encode("utf-8")
        atomic_write_bytes(trigger_path, payload, mode=0o640)
        if not is_mock_mode():
            await asyncio.sleep(2.5)
        logger.warning("USB tuner hardware reset triggered")
        return {"status": "usb_reset_triggered", "mock_mode": is_mock_mode(), "state": self._state}

    async def stream_channel(
        self,
        lcn: int,
        client_host: str = "unknown",
        max_chunks: Optional[int] = None,
        is_disconnected: Optional[Callable[[], Awaitable[bool]]] = None,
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
                old_aux = self._aux_proc
                self._active_proc = None
                self._aux_proc = None
                await self._terminate_proc(old_proc)
                await self._terminate_proc(old_aux)
                await self._reap_orphan_tuner_procs()
                self._last_release_mono = time.monotonic()
            if not is_mock_mode() and self._last_release_mono > 0:
                since_release = time.monotonic() - self._last_release_mono
                if since_release < 0.3:
                    # Allow USB em28xx driver a brief settle window to release frontend0
                    await asyncio.sleep(0.3 - since_release)
            self._stream_generation += 1
            my_gen = self._stream_generation
            self._state = "streaming"
            self._active_lcn = channel.lcn
            self._active_channel_name = channel.name
            self._active_client = client_host
            self._started_at = time.time()
            self._bytes_streamed = 0
            self._last_error = None

        cfg = self.config_store.load_config()
        mock = is_mock_mode()

        try:
            if mock:
                t0 = time.monotonic()
                seq = 0
                while (max_chunks is None or seq < max_chunks) and self._stream_generation == my_gen:
                    chunk = _build_mock_ts_chunk(channel.lcn, seq)
                    if seq == 0:
                        self._last_tune_ms = (time.monotonic() - t0) * 1000.0
                    self._bytes_streamed += len(chunk)
                    yield chunk
                    seq += 1
                    await asyncio.sleep(0.02)
            else:
                dvb_conf = self.config_store.dvb_conf_path
                if not dvb_conf.exists():
                    raise RuntimeError("Channel configuration dvb_channels.conf missing; run a scan first.")

                # Self-healing: up to 2 attempts if the tuner exits with 0 bytes on initial lock
                max_attempts = 2 if max_chunks is None else 1
                attempt = 0
                reconnects = 0
                while attempt < max_attempts:
                    attempt += 1
                    if self._stream_generation != my_gen:
                        break
                    t0 = time.monotonic()

                    r_fd, w_fd = os.pipe()
                    try:
                        # 1. dvbv5-zap tunes the USB DVB-S2 frontend reliably with -l EXTENDED
                        zap_proc = await asyncio.create_subprocess_exec(
                            "dvbv5-zap",
                            "-a",
                            str(cfg.dvb_adapter),
                            "-f",
                            str(cfg.dvb_frontend),
                            "-l",
                            "EXTENDED",
                            "-c",
                            str(dvb_conf),
                            "-r",
                            "-P",
                            "-o",
                            "-",
                            channel.zap_name,
                            stdout=w_fd,
                            stderr=asyncio.subprocess.PIPE,
                        )
                    finally:
                        os.close(w_fd)

                    try:
                        # 2. tsp -P zap <service_id> filters the MPTS down to a clean single-channel SPTS
                        tsp_proc = await asyncio.create_subprocess_exec(
                            "tsp",
                            "-I",
                            "file",
                            "-P",
                            "zap",
                            str(channel.service_id),
                            "-O",
                            "file",
                            stdin=r_fd,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                        )
                    finally:
                        os.close(r_fd)

                    if self._stream_generation != my_gen:
                        await self._terminate_proc(tsp_proc)
                        await self._terminate_proc(zap_proc)
                        return

                    self._aux_proc = zap_proc
                    self._active_proc = tsp_proc
                    assert tsp_proc.stdout is not None
                    assert tsp_proc.stderr is not None
                    assert zap_proc.stderr is not None

                    stderr_lines: list[str] = []
                    tsp_stderr_lines: list[str] = []
                    last_activity = time.monotonic()
                    stall_reason: Optional[str] = None

                    async def _drain_stream(
                        stream: asyncio.StreamReader,
                        sink: list[str],
                        prefix: str = "",
                    ) -> None:
                        try:
                            while True:
                                line = await stream.readline()
                                if not line:
                                    break
                                msg = line.decode("utf-8", errors="ignore").strip()
                                if msg:
                                    entry = f"{prefix}{msg}" if prefix else msg
                                    sink.append(entry)
                                    if len(sink) > 20:
                                        sink.pop(0)
                                    if prefix and ("error" in msg.lower() or "warning" in msg.lower()):
                                        logger.warning("LCN %d %s", channel.lcn, entry)
                        except Exception:
                            pass

                    async def _watchdog() -> None:
                        nonlocal stall_reason
                        try:
                            while self._stream_generation == my_gen:
                                await asyncio.sleep(0.5)
                                if is_disconnected is not None:
                                    try:
                                        if await is_disconnected():
                                            logger.info("Client disconnected from LCN %d; stopping tuner", channel.lcn)
                                            await self._terminate_proc(tsp_proc)
                                            await self._terminate_proc(zap_proc)
                                            return
                                    except Exception:
                                        pass
                                idle_for = time.monotonic() - last_activity
                                if idle_for > 10.0:
                                    stall_reason = f"Stream stalled ({idle_for:.1f}s without TS data)"
                                    logger.warning("LCN %d watchdog: %s", channel.lcn, stall_reason)
                                    await self._terminate_proc(tsp_proc)
                                    await self._terminate_proc(zap_proc)
                                    return
                        except asyncio.CancelledError:
                            return

                    stderr_task = asyncio.create_task(_drain_stream(zap_proc.stderr, stderr_lines))
                    tsp_stderr_task = asyncio.create_task(_drain_stream(tsp_proc.stderr, tsp_stderr_lines, prefix="tsp: "))
                    watchdog_task = asyncio.create_task(_watchdog())
                    logger.info(
                        "Started SPTS pipeline for LCN %d (%s, sid=%d, attempt=%d)",
                        channel.lcn,
                        channel.name,
                        channel.service_id,
                        attempt,
                    )
                    chunks = 0
                    try:
                        while (max_chunks is None or chunks < max_chunks) and self._stream_generation == my_gen:
                            data = await tsp_proc.stdout.read(TS_PACKET_SIZE * 7)
                            if not data:
                                break
                            last_activity = time.monotonic()
                            if chunks == 0:
                                self._last_tune_ms = (time.monotonic() - t0) * 1000.0
                            self._bytes_streamed += len(data)
                            yield data
                            chunks += 1
                    finally:
                        watchdog_task.cancel()
                        stderr_task.cancel()
                        tsp_stderr_task.cancel()
                        await self._terminate_proc(tsp_proc)
                        await self._terminate_proc(zap_proc)
                        self._active_proc = None
                        self._aux_proc = None
                        self._last_release_mono = time.monotonic()

                    combined_stderr = stderr_lines + tsp_stderr_lines
                    if self._stream_generation != my_gen:
                        break
                    if chunks > 0:
                        # Mid-stream failure (stall or tuner/USB error): auto-recover instead of
                        # ending the client's stream. Disconnects/finished streams exit normally.
                        recoverable = bool(stall_reason) or bool(combined_stderr)
                        if recoverable and max_chunks is None and reconnects < 3:
                            reconnects += 1
                            attempt -= 1
                            self._self_heal_retries += 1
                            self._last_error = (
                                f"LCN {channel.lcn} stream lost mid-stream "
                                f"({stall_reason or ' | '.join(combined_stderr[-3:])}); auto-recovery {reconnects}/3"
                            )
                            logger.warning("%s", self._last_error)
                            await self._reap_orphan_tuner_procs()
                            if reconnects >= 2:
                                try:
                                    from app.config import atomic_write_bytes
                                    atomic_write_bytes(
                                        self.config_store.data_dir / ".usb-reset-trigger",
                                        f"usb-reset-requested-at=auto-recovery-{time.time():.0f}\n".encode("utf-8"),
                                        mode=0o640,
                                    )
                                    logger.warning("Auto-recovery: requested USB tuner reset")
                                    await asyncio.sleep(4.0)
                                except Exception as exc:
                                    logger.warning("Auto-recovery USB reset failed: %s", exc)
                            await asyncio.sleep(1.0)
                            continue
                        break

                    err_msg = stall_reason or " | ".join(combined_stderr[-5:]) or f"rc={zap_proc.returncode}"
                    self._last_error = f"LCN {channel.lcn} 0-byte tune (attempt {attempt}): {err_msg}"
                    logger.warning("%s", self._last_error)
                    if "resource busy" in err_msg.lower() or stall_reason:
                        await self._reap_orphan_tuner_procs()
                    if attempt < max_attempts:
                        self._self_heal_retries += 1
                        await asyncio.sleep(0.5)
        finally:
            await self._cleanup_stream(my_gen)

    async def _cleanup_stream(self, generation: Optional[int] = None) -> None:
        async with self._lock:
            if generation is not None and self._stream_generation != generation:
                return
            proc = self._active_proc
            aux = self._aux_proc
            self._active_proc = None
            self._aux_proc = None
            await self._terminate_proc(proc)
            await self._terminate_proc(aux)
            if not is_mock_mode() and (proc is not None or aux is not None):
                await self._reap_orphan_tuner_procs()
                self._last_release_mono = time.monotonic()
            if (generation is None or self._stream_generation == generation) and self._state == "streaming":
                self._state = "idle"
                self._active_lcn = None
                self._active_channel_name = None
                self._active_client = None
                self._started_at = None

    async def stop_all(self) -> None:
        """Stop any running tuner subprocess on shutdown."""
        await self._cleanup_stream(generation=None)
        await self._reap_orphan_tuner_procs()

    async def probe_channel(self, lcn: int) -> Dict[str, object]:
        """Run a 3-second diagnostic tune of an LCN to verify RF lock and SPTS output."""
        channel = self.resolve_channel(lcn)
        if channel is None:
            raise KeyError(f"Unknown channel LCN: {lcn}")
        if self._state != "idle":
            raise RuntimeError(f"Tuner is currently {self._state}")

        t0 = time.monotonic()
        total_bytes = 0
        ttfb_ms: Optional[float] = None
        sync_valid = True
        try:
            async for chunk in self.stream_channel(lcn, client_host="diagnostics", max_chunks=4 if is_mock_mode() else 250):
                if ttfb_ms is None:
                    ttfb_ms = (time.monotonic() - t0) * 1000.0
                total_bytes += len(chunk)
                if len(chunk) % TS_PACKET_SIZE != 0 or (chunk and chunk[0] != 0x47):
                    sync_valid = False
                if (time.monotonic() - t0) >= 3.0:
                    break
        except Exception as exc:
            return {
                "lcn": channel.lcn,
                "name": channel.name,
                "service_id": channel.service_id,
                "ok": False,
                "bytes": total_bytes,
                "ttfb_ms": round(ttfb_ms, 1) if ttfb_ms is not None else None,
                "error": str(exc),
            }

        return {
            "lcn": channel.lcn,
            "name": channel.name,
            "service_id": channel.service_id,
            "ok": total_bytes > 0 and sync_valid,
            "bytes": total_bytes,
            "ttfb_ms": round(ttfb_ms, 1) if ttfb_ms is not None else None,
            "sync_valid": sync_valid,
            "error": None if total_bytes > 0 else (self._last_error or "No TS bytes received"),
        }
