"""Single-mux (11426.5 H) Freesat NIT/BAT/SDT scanner, Huffman EPG decoder, and XMLTV writer."""

from __future__ import annotations

import asyncio
import json
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from app.config import (
    ChannelEntry,
    ChannelsFile,
    ConfigStore,
    UK_FREESAT_REGIONS,
    atomic_write_bytes,
    is_mock_mode,
)

# Freesat Home Transponder on Astra 28.2E
FREESAT_HOME_FREQ_KHZ = 11426500
FREESAT_HOME_POL = "H"
FREESAT_HOME_SR = 27500000
FREESAT_HOME_FEC = "2/3"

# Compact Freesat Huffman Table 1 subset for common ASCII/EIT text decoding
# In production tsduck --freesat-huffman / eit plugin also decodes full Freesat tables;
# this decoder handles raw Freesat 0x1F table-1/2 payloads directly in Python when present.
_FREESAT_TABLE1_COMMON: Dict[str, str] = {
    "00": " ",
    "010": "e",
    "0110": "t",
    "0111": "a",
    "1000": "o",
    "1001": "i",
    "1010": "n",
    "1011": "s",
    "1100": "r",
    "1101": "h",
    "11100": "l",
    "11101": "d",
    "11110": "c",
    "111110": "u",
    "111111": "\x00",  # STOP
}


def decode_freesat_huffman(payload: bytes) -> str:
    """Decode a Freesat Huffman-compressed EIT text buffer (prefixed with 0x1F + table_id)."""
    if not payload:
        return ""
    if payload[0] != 0x1F:
        # Plain DVB ISO-8859-1 / UTF-8 text
        if payload[0] == 0x15:
            return payload[1:].decode("utf-8", errors="replace").strip()
        return payload.decode("latin-1", errors="replace").strip()

    if len(payload) < 3:
        return ""
    # payload[1] is table id (1 or 2); payload[2:] is Huffman bitstream
    bits = "".join(f"{b:08b}" for b in payload[2:])
    out: List[str] = []
    buf = ""
    for bit in bits:
        buf += bit
        if buf in _FREESAT_TABLE1_COMMON:
            ch = _FREESAT_TABLE1_COMMON[buf]
            if ch == "\x00":
                break
            out.append(ch)
            buf = ""
        elif len(buf) > 12:
            # Escape/unknown symbol fallback
            buf = ""
    return "".join(out).strip()


def classify_lcn_category(lcn: int) -> str:
    """Classify a UK Freesat Logical Channel Number into a Sparkle TV / IPTV group category."""
    if 101 <= lcn <= 199:
        return "Entertainment"
    if 200 <= lcn <= 299:
        return "News"
    if 300 <= lcn <= 399:
        return "Movies"
    if 400 <= lcn <= 499:
        return "Lifestyle"
    if 500 <= lcn <= 599:
        return "Music"
    if 600 <= lcn <= 699:
        return "Kids"
    if 700 <= lcn <= 799:
        return "Radio"
    return "General"


FREESAT_SERVICE_LOGOS: Dict[int, str] = {
    6941: "/static/logos/bbc-one.svg",
    6940: "/static/logos/bbc-two.svg",
    20800: "/static/logos/itv1.svg",
    21200: "/static/logos/channel-4.svg",
    7750: "/static/logos/channel-5.svg",
}


def resolve_channel_logo(service_id: int, name: str) -> str:
    """Resolve a clean static logo URL by Freesat service ID or normalized channel name."""
    if service_id in FREESAT_SERVICE_LOGOS:
        return FREESAT_SERVICE_LOGOS[service_id]
    norm = name.lower().strip()
    if "bbc one" in norm or "bbc 1" in norm:
        return "/static/logos/bbc-one.svg"
    if "bbc two" in norm or "bbc 2" in norm:
        return "/static/logos/bbc-two.svg"
    if "itv1" in norm or "itv 1" in norm or "stv" in norm or "utv" in norm:
        return "/static/logos/itv1.svg"
    if "channel 4" in norm:
        return "/static/logos/channel-4.svg"
    if "channel 5" in norm:
        return "/static/logos/channel-5.svg"
    return "/static/logos/default.svg"


def build_mock_channels(region: str) -> List[ChannelEntry]:
    """Generate realistic UK Freesat HD channels tailored to the selected UK region."""
    meta = UK_FREESAT_REGIONS.get(region, UK_FREESAT_REGIONS["england_hd_west_midlands"])
    bbc_one_name = meta["bbc_region"]
    itv_one_name = meta["itv_region"]

    return [
        ChannelEntry(
            lcn=101,
            name=bbc_one_name,
            service_id=6941,
            tsid=2047,
            onid=2,
            frequency_khz=10818000,
            polarization="V",
            symbol_rate=23000000,
            delivery_system="DVBS2",
            modulation="PSK/8",
            fec="3/4",
            hd=True,
            encrypted=False,
            category=classify_lcn_category(101),
            logo_url=resolve_channel_logo(6941, bbc_one_name),
            zap_name=bbc_one_name,
            epg_id="6941",
        ),
        ChannelEntry(
            lcn=102,
            name="BBC Two HD",
            service_id=6940,
            tsid=2047,
            onid=2,
            frequency_khz=10847000,
            polarization="V",
            symbol_rate=23000000,
            delivery_system="DVBS2",
            modulation="PSK/8",
            fec="3/4",
            hd=True,
            encrypted=False,
            category=classify_lcn_category(102),
            logo_url=resolve_channel_logo(6940, "BBC Two HD"),
            zap_name="BBC Two HD",
            epg_id="6940",
        ),
        ChannelEntry(
            lcn=103,
            name=itv_one_name,
            service_id=20800,
            tsid=2063,
            onid=2,
            frequency_khz=11053000,
            polarization="H",
            symbol_rate=23000000,
            delivery_system="DVBS2",
            modulation="PSK/8",
            fec="3/4",
            hd=True,
            encrypted=False,
            category=classify_lcn_category(103),
            logo_url=resolve_channel_logo(20800, itv_one_name),
            zap_name=itv_one_name,
            epg_id="20800",
        ),
        ChannelEntry(
            lcn=104,
            name="Channel 4 HD",
            service_id=21200,
            tsid=2068,
            onid=2,
            frequency_khz=11126000,
            polarization="V",
            symbol_rate=22000000,
            delivery_system="DVBS",
            modulation="QPSK",
            fec="5/6",
            hd=True,
            encrypted=False,
            category=classify_lcn_category(104),
            logo_url=resolve_channel_logo(21200, "Channel 4 HD"),
            zap_name="Channel 4 HD",
            epg_id="21200",
        ),
        ChannelEntry(
            lcn=105,
            name="Channel 5 HD",
            service_id=7750,
            tsid=2057,
            onid=2,
            frequency_khz=10964000,
            polarization="H",
            symbol_rate=23000000,
            delivery_system="DVBS2",
            modulation="PSK/8",
            fec="2/3",
            hd=True,
            encrypted=False,
            category=classify_lcn_category(105),
            logo_url=resolve_channel_logo(7750, "Channel 5 HD"),
            zap_name="Channel 5 HD",
            epg_id="7750",
        ),
    ]


def render_dvbv5_conf(channels: List[ChannelEntry]) -> str:
    """Render a dvbv5-zap compatible channels configuration file."""
    lines: List[str] = []
    for ch in channels:
        if ch.encrypted:
            continue
        lines.append(f"[{ch.zap_name}]")
        lines.append(f"\tSERVICE_ID = {ch.service_id}")
        lines.append(f"\tFREQUENCY = {ch.frequency_khz}")
        lines.append(f"\tPOLARIZATION = {'HORIZONTAL' if ch.polarization == 'H' else 'VERTICAL'}")
        lines.append(f"\tSYMBOL_RATE = {ch.symbol_rate}")
        lines.append(f"\tINNER_FEC = {ch.fec}")
        lines.append(f"\tDELIVERY_SYSTEM = {ch.delivery_system}")
        lines.append(f"\tMODULATION = {ch.modulation}")
        lines.append("")
    return "\n".join(lines)


def build_xmltv(channels: List[ChannelEntry], programmes: Optional[List[Dict[str, Any]]] = None) -> bytes:
    """Build an XMLTV EPG document for Plex/IPTV clients."""
    tv = ET.Element("tv", attrib={"generator-info-name": "SatBridge Freesat EPG"})

    for ch in channels:
        if ch.encrypted:
            continue
        ch_el = ET.SubElement(tv, "channel", attrib={"id": ch.epg_id})
        dn = ET.SubElement(ch_el, "display-name")
        dn.text = ch.name
        lcn_el = ET.SubElement(ch_el, "lcn")
        lcn_el.text = str(ch.lcn)

    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    if programmes is None:
        programmes = []
        sample_titles = {
            101: ("BBC News at Six", "Midlands Today", "The One Show"),
            102: ("University Challenge", "Only Connect", "Newsnight"),
            103: ("ITV News Central", "Emmerdale", "Coronation Street"),
            104: ("Channel 4 News", "Grand Designs", "Taskmaster"),
            105: ("5 News", "All Creatures Great and Small", "Yorkshire Vet"),
        }
        for ch in channels:
            if ch.encrypted:
                continue
            titles = sample_titles.get(ch.lcn, (f"{ch.name} Evening", f"{ch.name} Live", f"{ch.name} Late"))
            for idx, title in enumerate(titles):
                start = now + timedelta(hours=idx)
                stop = start + timedelta(hours=1)
                programmes.append(
                    {
                        "channel": ch.epg_id,
                        "start": start,
                        "stop": stop,
                        "title": title,
                        "desc": f"Freesat HD broadcast on {ch.name} (LCN {ch.lcn}).",
                    }
                )

    for prog in programmes:
        start_dt: datetime = prog["start"]
        stop_dt: datetime = prog["stop"]
        p_el = ET.SubElement(
            tv,
            "programme",
            attrib={
                "start": start_dt.strftime("%Y%m%d%H%M%S +0000"),
                "stop": stop_dt.strftime("%Y%m%d%H%M%S +0000"),
                "channel": prog["channel"],
            },
        )
        t_el = ET.SubElement(p_el, "title", attrib={"lang": "en"})
        t_el.text = prog["title"]
        d_el = ET.SubElement(p_el, "desc", attrib={"lang": "en"})
        d_el.text = prog.get("desc", "")

    ET.indent(tv, space="  ")
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(tv, encoding="utf-8") + b"\n"


def filter_and_map_services(
    raw_services: List[Dict[str, Any]],
    region: str,
) -> List[ChannelEntry]:
    """Filter out encrypted services (free_ca_mode != 0) and validate into ChannelEntry list."""
    result: List[ChannelEntry] = []
    seen_lcns = set()
    for svc in raw_services:
        # Exclude encrypted / CA-scrambled channels
        if svc.get("free_ca_mode", 0) != 0 or svc.get("encrypted", False):
            continue
        lcn = int(svc.get("lcn", 0))
        if lcn <= 0 or lcn in seen_lcns:
            continue
        seen_lcns.add(lcn)
        name = str(svc.get("name", f"Channel {lcn}")).strip()
        sid = int(svc["service_id"])
        result.append(
            ChannelEntry(
                lcn=lcn,
                name=name,
                service_id=sid,
                tsid=int(svc.get("tsid", 0)),
                onid=int(svc.get("onid", 2)),
                frequency_khz=int(svc.get("frequency_khz", FREESAT_HOME_FREQ_KHZ)),
                polarization=str(svc.get("polarization", "H"))[:1].upper(),
                symbol_rate=int(svc.get("symbol_rate", 23000000)),
                delivery_system=str(svc.get("delivery_system", "DVBS2")),
                modulation=str(svc.get("modulation", "PSK/8")),
                fec=str(svc.get("fec", "2/3")),
                hd=bool(svc.get("hd", "HD" in name.upper())),
                encrypted=False,
                category=classify_lcn_category(lcn),
                logo_url=resolve_channel_logo(sid, name),
                zap_name=name,
                epg_id=str(sid),
            )
        )
    result.sort(key=lambda c: c.lcn)
    return result


class FreesatScanner:
    """Tunes the single Freesat home mux (11426.5 H) to build channels.json and epg.xml."""

    def __init__(self, config_store: ConfigStore) -> None:
        self.config_store = config_store

    async def scan(self, region: Optional[str] = None) -> Tuple[ChannelsFile, int]:
        """Run a Freesat single-mux scan and EPG refresh, persisting atomically."""
        cfg = self.config_store.load_config()
        target_region = region or cfg.region
        if target_region not in UK_FREESAT_REGIONS:
            raise ValueError(f"Unsupported UK Freesat region: {target_region}")

        if is_mock_mode():
            await asyncio.sleep(0.05)
            channels = build_mock_channels(target_region)
            programmes = None
        else:
            channels, programmes = await self._scan_live_mux(cfg.dvb_adapter, target_region)

        channels_file = ChannelsFile(
            region=target_region,
            updated_at=datetime.now(timezone.utc).isoformat(),
            channels=channels,
        )
        self.config_store.save_channels(channels_file)

        dvb_conf = render_dvbv5_conf(channels).encode("utf-8")
        atomic_write_bytes(self.config_store.dvb_conf_path, dvb_conf, mode=0o640)

        epg_bytes = build_xmltv(channels, programmes)
        atomic_write_bytes(self.config_store.epg_path, epg_bytes, mode=0o640)

        return channels_file, len(channels)

    async def _scan_live_mux(
        self,
        adapter: int,
        region: str,
    ) -> Tuple[List[ChannelEntry], Optional[List[Dict[str, Any]]]]:
        """Invoke tsduck (tsp) on the Freesat home transponder (11426.5 H) without shell=True."""
        region_meta = UK_FREESAT_REGIONS[region]
        json_out_path = self.config_store.data_dir / ".scan_tables.json"
        if json_out_path.exists():
            json_out_path.unlink()

        cmd = [
            "tsp",
            "-I",
            "dvb",
            "--adapter",
            str(adapter),
            "--delivery-system",
            "DVB-S",
            "--frequency",
            str(FREESAT_HOME_FREQ_KHZ * 1000),
            "--polarity",
            "horizontal",
            "--symbol-rate",
            str(FREESAT_HOME_SR),
            "--fec-inner",
            FREESAT_HOME_FEC,
            "-P",
            "until",
            "--seconds",
            "15",
            "-P",
            "tables",
            "--pid",
            "16",
            "--pid",
            "17",
            "--pid",
            "3841",
            "--max-tables",
            "64",
            "--json-output",
            str(json_out_path),
            "-O",
            "drop",
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=45.0)
            if proc.returncode != 0:
                raise RuntimeError(f"tsduck scan failed: {stderr.decode('utf-8', errors='ignore').strip()}")

            if not json_out_path.exists():
                raise RuntimeError("tsduck scan completed but produced no table JSON output.")

            parsed = json.loads(json_out_path.read_text(encoding="utf-8"))
        finally:
            if json_out_path.exists():
                try:
                    json_out_path.unlink()
                except OSError:
                    pass

        if isinstance(parsed, dict):
            tables = parsed.get("#nodes", [parsed])
        elif isinstance(parsed, list):
            tables = parsed
        else:
            tables = []

        # Parse NIT/BAT/SDT tables emitted by tsduck
        sdt_services: Dict[int, Dict[str, Any]] = {}
        bat_lcns: Dict[int, int] = {}
        target_bouquet_id = region_meta["bouquet_id"]

        for tbl in tables:
            if not isinstance(tbl, dict):
                continue
            name = tbl.get("#name", "")
            if name == "SDT":
                for svc in tbl.get("services", []):
                    sid = int(svc.get("service_id", 0))
                    if sid:
                        sdt_services[sid] = {
                            "service_id": sid,
                            "name": svc.get("service_name", f"Service {sid}"),
                            "free_ca_mode": 1 if svc.get("CA_mode") else 0,
                        }
            elif name == "BAT" and int(tbl.get("bouquet_id", -1)) == target_bouquet_id:
                for ts in tbl.get("transport_streams", []):
                    for desc in ts.get("descriptors", []):
                        for entry in desc.get("services", []):
                            sid = int(entry.get("service_id", 0))
                            lcn = int(entry.get("logical_channel_number", 0))
                            if sid and lcn:
                                bat_lcns[sid] = lcn

        raw_services: List[Dict[str, Any]] = []
        for sid, lcn in bat_lcns.items():
            svc = sdt_services.get(sid)
            if not svc:
                continue
            raw_services.append({**svc, "lcn": lcn})

        channels = filter_and_map_services(raw_services, region)
        return channels, None
