# SatBridge — Secure, Self-Updating UK Freesat DVB-S2 to Plex/IPTV Appliance

**SatBridge** is a self-hosted, least-privilege Linux appliance (`/opt/satbridge`) that turns a USB DVB-S2 satellite tuner (`/dev/dvb/adapter0`) into an HDHomeRun-compatible network tuner, Sparkle TV/IPTV M3U streamer, and XMLTV EPG source for **Plex Live TV & DVR**, **Sparkle TV**, **TiviMate**, **Jellyfin**, **Kodi**, and **VLC**.

## Key Features
- **Single-Mux Freesat Discovery (`11426.5 MHz H`) & Multi-Mux EIT EPG**: Parses Astra 28.2°E NIT, SDT, and Freesat BAT (`0xD3`) via `tsduck` (`tsp`) to map official UK regional LCNs (default: `England HD: West Midlands`), excludes encrypted channels (`ca_mode: true`), and sweeps unique transponders (`PID 18 & 3842`) to populate `/epg.xml`.
- **Clean SPTS Streaming (`dvbv5-zap` → `tsp -P zap`)**: Tunes the DVB-S2 frontend with `-l EXTENDED` (`10700–12750 MHz`) and filters the hardware demux output through `tsp -P zap <service_id>` so clients receive a clean Single-Program Transport Stream (SPTS) with automatic channel-switch preemption.
- **Self-Healing & Built-In Fault Diagnostics**: Automatically retries 0-byte tunes and mid-stream stalls (requesting a USB reset when needed), serializes tuner release on channel switches, captures `dvbv5-zap` and `tsp` errors into the in-app log viewer and `Last Fault`, displays `Active Client` / `Data Streamed` / `Last Tune / Heal` telemetry in the dashboard, and includes a per-channel **Test** probe (`POST /api/diagnostics/probe/{lcn}`).
- **Plex DVR & Sparkle TV / IPTV Ready**: Exposes `/discover.json`, `/device.xml`, `/lineup_status.json`, `/lineup.json`, `/playlist.m3u` (with `url-tvg` / `x-tvg-url`, LCN category `group-title`s, and per-channel broadcaster-colored SVG badges `/static/logos/ch/{lcn}.svg`), `/epg.xml`, `/stream/{lcn}`, and an asyncio UPnP/SSDP responder (`239.255.255.250:1900`).
- **Modern Security Model**:
  - Runs as unprivileged `satbridge:satbridge` (`SupplementaryGroups=video`) with strict systemd sandboxing (`NoNewPrivileges=yes`, `ProtectSystem=strict`, `ProtectHome=yes`, empty `CapabilityBoundingSet`).
  - Zero-sudo restarts via root-owned `satbridge-restart.path` watching `/opt/satbridge/data/.restart-trigger`.
  - Split trust boundary: media endpoints are unauthenticated for Plex/Sparkle/VLC but guarded by a private-LAN IP middleware; admin routes require first-boot `scrypt` password setup, signed `HttpOnly` + `SameSite=Strict` cookies, double-submit `X-CSRF-Token`, and a 5/min/IP login rate limiter.
- **Verified Backups, Snapshots & Google Drive `rclone` Sync**: Deterministic `.tar.gz` exports with `manifest.json` SHA-256 digests, hardened archive restore with pre-restore snapshots (retains last 5), and optional `rclone` Google Drive backup (retains newest 10).
- **Verified Self-Updater**: Checks public or private GitHub Releases (PAT stored in `data/secrets.json`, mode `0600`), verifies `SHA256SUMS`, snapshots `app/` (`data/app_backups/`), swaps code atomically, and supports one-click rollback.
- **Zero-Build Frontend**: Single-page vanilla HTML5/CSS3/ES6 dashboard served directly by FastAPI with strict CSP headers.

---

## Tested Hardware
- **USB DVB-S2 Tuner:** **Hauppauge WinTV-Nova-S2** USB Freesat DVB-S2 TV Tuner (enumerates in Linux `lsusb` as `ID 2013:0258 PCTV Systems DVB-S2 Stick 461e`, using the mainline `em28xx` kernel driver — plug-and-play on Debian/Ubuntu/Linux Mint without out-of-tree drivers)
- **Host:** Intel NUC (`x86_64`) running Ubuntu 24.04 LTS
- **Dish / LNB:** Standard UK Astra 28.2°E dish with Universal/Extended Ku-band LNB (`10700–12750 MHz`)

---

## Quick Start (Workstation Mock / Dev Mode)

No DVB-S2 hardware, GitHub network access, or `rclone` is required to develop or test:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Run the full automated test suite
SATBRIDGE_MOCK=1 pytest -v

# Start the appliance locally in mock/dev mode
SATBRIDGE_MOCK=1 python3 -m app.main --dev --host 127.0.0.1 --port 5004
```

Open `http://127.0.0.1:5004/` and complete the first-boot admin password wizard (minimum 10 characters).

---

## Production Installation (Debian / Ubuntu / Linux Mint)

### 1. Prerequisite: Install TSDuck (`tsp`)
`tsduck` is not in the default Ubuntu/Debian `apt` repositories, so install the matching `.deb` from TSDuck's GitHub Releases (example for Ubuntu 24.04 / Linux Mint 22 `amd64`; swap `ubuntu24` for `ubuntu22` or `debian12` if needed):

```bash
# If task-spooler is installed, remove it first as it conflicts on /usr/bin/tsp
sudo apt-get remove -y task-spooler 2>/dev/null || true

URL=$(curl -s https://api.github.com/repos/tsduck/tsduck/releases/latest \
  | grep -oE 'https://[^"]+/tsduck_[0-9][^"]+ubuntu24_amd64\.deb' | head -n 1)
curl -L "$URL" -o /tmp/tsduck.deb
sudo apt-get update && sudo apt-get install -y /tmp/tsduck.deb
tsp --version
```

### 2. Clone & Run the Installer
Ensure any previous tuner software (such as `tvheadend`, `antennas`, or `nextpvr`) is stopped so `/dev/dvb/adapter0` and port `5004` are free:

```bash
git clone https://github.com/skull900r/satbridge.git
cd satbridge
sudo ./install.sh
```

The installer creates the `satbridge` user (`video` group), installs `/opt/satbridge`, sets up `.venv`, applies `0750`/`0600` permissions, enables `satbridge.service` (auto-start on boot), `satbridge-restart.path`, and `satbridge-update.timer` (`03:30` nightly maintenance), and adds private-LAN UFW rules if UFW is active.

### 3. Initial Setup & Scan
1. Open `http://<appliance-lan-ip>:5004/` and set your administrator password (minimum 10 characters).
2. Confirm your **UK Freesat Region** under **Appliance Settings** (default: `England HD: West Midlands`).
3. Click **Scan Freesat Mux (11426.5 H)**. A live timer tracks progress while SatBridge discovers the regional lineup (~12s) and sweeps unique transponders for `/epg.xml` (~2 minutes).
4. Use the **Test** button on any channel row in the lineup table to verify RF lock, TTFB, and 188-byte TS sync.

---

## Client Pairing

### Plex Live TV & DVR
1. Open **Plex Web → Settings → Live TV & DVR → Set Up Plex DVR**.
2. SatBridge auto-announces via SSDP, or click **Don't see your HDHomeRun device?** and enter `http://<appliance-lan-ip>:5004`.
3. For the programme guide:
   - **Recommended:** Enter your **UK Postal Code** and select **Freesat** for Plex's full 14-day guide and show artwork.
   - **Alternative:** Click **Have an XMLTV guide on your server?** and enter `http://<appliance-lan-ip>:5004/epg.xml`.

### Sparkle TV / TiviMate / Kodi / VLC
- **M3U Playlist URL:** `http://<appliance-lan-ip>:5004/playlist.m3u`
- **XMLTV EPG URL** *(auto-populated via `url-tvg` / `x-tvg-url`)*: `http://<appliance-lan-ip>:5004/epg.xml`
- In Sparkle TV, tap **Next → Done** (or **Sources → Synchronize**) after adding the playlist so the initial sync loads all channels, category groups, badges, and EPG data.

---

## Service Verification & Troubleshooting

```bash
# Confirm auto-start and active units
systemctl is-enabled satbridge satbridge-restart.path satbridge-update.timer
sudo systemctl status satbridge --no-pager

# Confirm only SatBridge is listening on port 5004
sudo ss -tulpn | grep 5004

# Test HDHomeRun discovery and live streaming
curl -s http://127.0.0.1:5004/discover.json
curl -s --max-time 5 http://127.0.0.1:5004/stream/101 | wc -c

# View live logs
sudo journalctl -u satbridge -n 30 --no-pager

# Check for stream stalls and automatic recovery events
sudo journalctl -u satbridge --since "1 hour ago" --no-pager | grep -iE "stall|auto-recovery|lost mid-stream|watchdog"
```

### Stream Loss & Auto-Recovery (v1.1.4+)
If a live stream stalls (10 s without TS data) or the tuner errors mid-stream, SatBridge reaps stale `dvbv5-zap`/`tsp` processes and re-tunes automatically (up to 3 times), requesting a USB tuner reset from the 2nd attempt. Each event is logged and shown as the tuner's last error. If it still fails, use **Reset Tuner** (or **Reset USB**) in the dashboard, then restart the Plex stream. Unexplained fan noise is usually a client-side transcode or other busy processes on the host, so check `ps -eo pid,pcpu,comm --sort=-pcpu | head` and `journalctl -k | grep -iE "usb|em28xx|thermal"`.

---

## Publishing a GitHub Release (Public or Private Repo)

1. Bump `__version__` in `app/version.py` (e.g., `1.1.5`) and the matching `current_version` assertion in `tests/test_app.py`, then add a `CHANGELOG.md` entry.
2. Commit, tag, and push:
   ```bash
   git tag -a v1.1.5 -m "Release v1.1.5"
   ./scripts/push_all.sh
   ```
3. GitHub Actions (`.github/workflows/release.yml`) runs `SATBRIDGE_MOCK=1 pytest`, builds `satbridge-v1.1.5.tar.gz` + `SHA256SUMS`, and publishes the GitHub Release.
4. For **private repositories**, generate a fine-grained GitHub PAT with **Contents: Read-only** permission and enter it in **SatBridge Dashboard → Settings → GitHub PAT**. It is stored in `/opt/satbridge/data/secrets.json` (`0600`) and never returned in API responses.

---

## Google Drive Backup Setup (`rclone`)

Because `satbridge.service` runs with `ProtectHome=yes`, store the `rclone` configuration inside `/opt/satbridge/data/rclone.conf`:

```bash
sudo apt-get install -y rclone
rclone config --config /tmp/rclone.conf   # Create a Google Drive remote named 'gdrive'
sudo install -o satbridge -g satbridge -m 0600 /tmp/rclone.conf /opt/satbridge/data/rclone.conf
rm -f /tmp/rclone.conf
```

Then enable **Automatic Google Drive Backup** in the SatBridge dashboard (default remote: `gdrive:Backups/SatBridge/snapshots`). Backups exclude `auth.json` and `secrets.json` by default and automatically prune remote archives older than the newest 10.
