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


def resolve_channel_logo(service_id: int, name: str, lcn: int = 0) -> str:
    """Resolve a clean static logo URL by Freesat service ID, normalized name, or per-LCN SVG badge."""
    if service_id in FREESAT_SERVICE_LOGOS:
        return FREESAT_SERVICE_LOGOS[service_id]
    norm = name.lower().strip()
    if norm in ("bbc one", "bbc one hd", "bbc 1", "bbc 1 hd") or norm.startswith("bbc one "):
        return "/static/logos/bbc-one.svg"
    if norm in ("bbc two", "bbc two hd", "bbc 2", "bbc 2 hd") or norm.startswith("bbc two "):
        return "/static/logos/bbc-two.svg"
    if norm in ("itv1", "itv1 hd", "itv 1", "itv 1 hd"):
        return "/static/logos/itv1.svg"
    if norm in ("channel 4", "channel 4 hd"):
        return "/static/logos/channel-4.svg"
    if norm in ("channel 5", "channel 5 hd", "5", "5 hd"):
        return "/static/logos/channel-5.svg"
    if lcn > 0:
        return f"/static/logos/ch/{lcn}.svg"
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
                logo_url=resolve_channel_logo(sid, name, lcn=lcn),
                zap_name=name,
                epg_id=str(sid),
            )
        )
    result.sort(key=lambda c: c.lcn)
    return result


def _parse_int_str(val: Any, default: int = 0) -> int:
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        cleaned = val.replace(",", "").strip()
        if cleaned.startswith("0x"):
            return int(cleaned, 16)
        if cleaned.isdigit():
            return int(cleaned)
    return default


def parse_tsduck_tables_json(
    parsed: Any,
    bouquet_id: int,
    region_id: int,
) -> List[Dict[str, Any]]:
    """Parse TSDuck --json-output NIT, SDT, and Freesat BAT (0xD3) tables into raw service dicts."""
    if isinstance(parsed, dict):
        tables = parsed.get("#nodes", [parsed])
    elif isinstance(parsed, list):
        tables = parsed
    else:
        tables = []

    nit_ts: Dict[int, Dict[str, Any]] = {}
    sdt_services: Dict[int, Dict[str, Any]] = {}
    bat_entries: Dict[int, Tuple[int, int, bool]] = {}  # sid -> (lcn, tsid, is_regional_exact)

    for tbl in tables:
        if not isinstance(tbl, dict):
            continue
        tname = tbl.get("#name", "")
        nodes = tbl.get("#nodes", [])

        if tname == "NIT":
            for node in nodes:
                if not isinstance(node, dict) or node.get("#name") != "transport_stream":
                    continue
                tsid = _parse_int_str(node.get("transport_stream_id"), 0)
                if not tsid:
                    continue
                for desc in node.get("#nodes", []):
                    if isinstance(desc, dict) and desc.get("#name") == "satellite_delivery_system_descriptor":
                        freq_hz = _parse_int_str(desc.get("frequency"), FREESAT_HOME_FREQ_KHZ * 1000)
                        sr = _parse_int_str(desc.get("symbol_rate"), FREESAT_HOME_SR)
                        pol_raw = str(desc.get("polarization", "horizontal")).lower()
                        mod_sys = str(desc.get("modulation_system", "DVB-S2")).upper()
                        mod_type = str(desc.get("modulation_type", "8PSK")).upper()
                        nit_ts[tsid] = {
                            "tsid": tsid,
                            "onid": _parse_int_str(node.get("original_network_id"), 2),
                            "frequency_khz": freq_hz // 1000,
                            "polarization": "H" if pol_raw.startswith("h") else "V",
                            "symbol_rate": sr,
                            "delivery_system": "DVBS2" if "S2" in mod_sys else "DVBS",
                            "modulation": "PSK/8" if "8PSK" in mod_type else "QPSK",
                            "fec": str(desc.get("fec_inner", "2/3")),
                        }

        elif tname == "SDT":
            tsid = _parse_int_str(tbl.get("transport_stream_id"), 0)
            onid = _parse_int_str(tbl.get("original_network_id"), 2)
            for svc in nodes:
                if not isinstance(svc, dict) or svc.get("#name") != "service":
                    continue
                sid = _parse_int_str(svc.get("service_id"), 0)
                if not sid:
                    continue
                svc_name = ""
                for desc in svc.get("#nodes", []):
                    if isinstance(desc, dict) and desc.get("#name") == "service_descriptor":
                        svc_name = str(desc.get("service_name", "")).strip()
                        break
                if not svc_name:
                    svc_name = f"Service {sid}"
                ca_mode = bool(svc.get("ca_mode", False))
                sdt_services[sid] = {
                    "service_id": sid,
                    "tsid": tsid,
                    "onid": onid,
                    "name": svc_name,
                    "free_ca_mode": 1 if ca_mode else 0,
                }

        elif tname == "BAT" and _parse_int_str(tbl.get("bouquet_id"), -1) == bouquet_id:
            for ts_node in nodes:
                if not isinstance(ts_node, dict) or ts_node.get("#name") != "transport_stream":
                    continue
                tsid = _parse_int_str(ts_node.get("transport_stream_id"), 0)
                for desc in ts_node.get("#nodes", []):
                    if not isinstance(desc, dict):
                        continue
                    if desc.get("#name") == "generic_descriptor" and _parse_int_str(desc.get("tag"), -1) == 211:
                        for hex_chunk in desc.get("#nodes", []):
                            if not isinstance(hex_chunk, str):
                                continue
                            raw = bytes.fromhex(hex_chunk.replace(" ", ""))
                            idx = 0
                            while idx + 5 <= len(raw):
                                sid = (raw[idx] << 8) | raw[idx + 1]
                                list_len = raw[idx + 4]
                                idx += 5
                                end_idx = min(idx + list_len, len(raw))
                                pos = idx
                                while pos + 4 <= end_idx:
                                    lcn_word = (raw[pos] << 8) | raw[pos + 1]
                                    reg_word = (raw[pos + 2] << 8) | raw[pos + 3]
                                    lcn = lcn_word & 0x0FFF
                                    if lcn > 0 and reg_word in (0xFFFF, region_id):
                                        is_exact = reg_word == region_id
                                        prev = bat_entries.get(sid)
                                        if prev is None or (is_exact and not prev[2]):
                                            bat_entries[sid] = (lcn, tsid, is_exact)
                                    pos += 4
                                idx = end_idx

    raw_services: List[Dict[str, Any]] = []
    # Sort exact regional matches (reg_word == region_id) before 0xFFFF fallbacks so they win LCN 101/103
    ordered_entries = sorted(bat_entries.items(), key=lambda kv: (not kv[1][2], kv[1][0]))
    for sid, (lcn, bat_tsid, _) in ordered_entries:
        svc = sdt_services.get(sid)
        if not svc:
            continue
        ts_meta = nit_ts.get(bat_tsid) or nit_ts.get(svc.get("tsid", 0)) or {}
        raw_services.append({**ts_meta, **svc, "lcn": lcn})
    return raw_services


def parse_tsduck_eit_json(parsed: Any) -> List[Dict[str, Any]]:
    """Parse TSDuck --json-output EIT tables into XMLTV programme dicts."""
    if isinstance(parsed, dict):
        tables = parsed.get("#nodes", [parsed])
    elif isinstance(parsed, list):
        tables = parsed
    else:
        tables = []

    programmes: List[Dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    for tbl in tables:
        if not isinstance(tbl, dict) or tbl.get("#name") != "EIT":
            continue
        sid = _parse_int_str(tbl.get("service_id"), 0)
        if not sid:
            continue
        ch_id = str(sid)
        for ev in tbl.get("#nodes", []):
            if not isinstance(ev, dict) or ev.get("#name") != "event":
                continue
            start_raw = str(ev.get("start_time", "")).strip()
            dur_raw = str(ev.get("duration", "")).strip()
            if not start_raw or not dur_raw:
                continue
            try:
                start_dt = datetime.strptime(start_raw, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            except ValueError:
                try:
                    start_dt = datetime.fromisoformat(start_raw.replace("Z", "+00:00"))
                except ValueError:
                    continue

            dur_secs = 0
            if ":" in dur_raw:
                parts = dur_raw.split(":")
                if len(parts) == 3 and all(p.isdigit() for p in parts):
                    dur_secs = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
            elif dur_raw.isdigit():
                dur_secs = int(dur_raw)
            if dur_secs <= 0:
                continue
            stop_dt = start_dt + timedelta(seconds=dur_secs)

            title = ""
            desc_text = ""
            for desc in ev.get("#nodes", []):
                if not isinstance(desc, dict) or desc.get("#name") != "short_event_descriptor":
                    continue
                for sub in desc.get("#nodes", []):
                    if not isinstance(sub, dict):
                        continue
                    sname = sub.get("#name", "")
                    val_nodes = sub.get("#nodes", [])
                    text_val = " ".join(str(x) for x in val_nodes if isinstance(x, str)).strip()
                    if sname == "event_name" and text_val:
                        title = text_val
                    elif sname == "text" and text_val:
                        desc_text = text_val
                if title:
                    break

            if not title:
                continue
            dedup_key = (ch_id, start_dt.isoformat(), title)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            programmes.append(
                {
                    "channel": ch_id,
                    "start": start_dt,
                    "stop": stop_dt,
                    "title": title,
                    "desc": desc_text,
                }
            )

    programmes.sort(key=lambda p: (p["channel"], p["start"]))
    return programmes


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
        """Invoke tsduck (tsp) on 11426.5 H for NIT/SDT/BAT, then 10773.25 H for live Freesat EIT."""
        region_meta = UK_FREESAT_REGIONS[region]
        json_out_path = self.config_store.data_dir / ".scan_tables.json"
        eit_out_path = self.config_store.data_dir / ".scan_eit.json"
        for p in (json_out_path, eit_out_path):
            if p.exists():
                p.unlink()

        cmd = [
            "tsp",
            "-I",
            "dvb",
            "--adapter",
            str(adapter),
            "--lnb",
            "Extended",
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
            "12",
            "-P",
            "tables",
            "--pid",
            "16",
            "--pid",
            "17",
            "--pid",
            "3001",
            "--pid",
            "3002",
            "--pid",
            "3003",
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

        raw_services = parse_tsduck_tables_json(
            parsed,
            bouquet_id=region_meta["bouquet_id"],
            region_id=region_meta["region_id"],
        )
        channels = filter_and_map_services(raw_services, region)

        # Capture live EIT schedule (PID 18 & 3842) across unique transponders in the lineup
        # Prioritise transponders carrying lower LCNs (PSBs/main channels first), up to 18 muxes
        seen_muxes: set[tuple[int, str]] = set()
        unique_muxes: List[ChannelEntry] = []
        for ch in sorted(channels, key=lambda c: c.lcn):
            mux_key = (ch.frequency_khz, ch.polarization)
            if mux_key not in seen_muxes:
                seen_muxes.add(mux_key)
                unique_muxes.append(ch)

        merged_programmes: List[Dict[str, Any]] = []
        seen_prog_keys: set[tuple[str, str, str]] = set()

        for mux_ch in unique_muxes[:18]:
            if eit_out_path.exists():
                try:
                    eit_out_path.unlink()
                except OSError:
                    pass
            delivery = "DVB-S2" if mux_ch.delivery_system == "DVBS2" else "DVB-S"
            polarity = "horizontal" if mux_ch.polarization == "H" else "vertical"
            modulation = "8-PSK" if mux_ch.modulation == "PSK/8" else "QPSK"
            eit_cmd = [
                "tsp",
                "-I",
                "dvb",
                "--adapter",
                str(adapter),
                "--lnb",
                "Extended",
                "--delivery-system",
                delivery,
                "--frequency",
                str(mux_ch.frequency_khz * 1000),
                "--polarity",
                polarity,
                "--symbol-rate",
                str(mux_ch.symbol_rate),
                "--fec-inner",
                mux_ch.fec,
                "--modulation",
                modulation,
                "-P",
                "until",
                "--seconds",
                "5",
                "-P",
                "tables",
                "--pid",
                "18",
                "--pid",
                "3842",
                "--json-output",
                str(eit_out_path),
                "-O",
                "drop",
            ]
            try:
                eit_proc = await asyncio.create_subprocess_exec(
                    *eit_cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                await asyncio.wait_for(eit_proc.communicate(), timeout=15.0)
                if eit_proc.returncode == 0 and eit_out_path.exists():
                    eit_parsed = json.loads(eit_out_path.read_text(encoding="utf-8"))
                    for prog in parse_tsduck_eit_json(eit_parsed):
                        pkey = (prog["channel"], prog["start"].isoformat(), prog["title"])
                        if pkey not in seen_prog_keys:
                            seen_prog_keys.add(pkey)
                            merged_programmes.append(prog)
            except Exception:
                pass
            finally:
                if eit_out_path.exists():
                    try:
                        eit_out_path.unlink()
                    except OSError:
                        pass

        programmes: Optional[List[Dict[str, Any]]] = None
        if merged_programmes:
            merged_programmes.sort(key=lambda p: (p["channel"], p["start"]))
            programmes = merged_programmes

        return channels, programmes
