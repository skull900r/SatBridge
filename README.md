# SatBridge — Secure, Self-Updating UK Freesat DVB-S2 to Plex/IPTV Appliance

**SatBridge** is a self-hosted, least-privilege Linux appliance (`/opt/satbridge`) that turns a USB DVB-S2 satellite tuner (`/dev/dvb/adapter0`) into an HDHomeRun-compatible network tuner, IPTV M3U streamer, and XMLTV EPG source for **Plex Live TV & DVR**, **Jellyfin**, and **VLC**.

## Key Features
- **Single-Mux Freesat Discovery (`11426.5 MHz H`)**: Parses Astra 28.2°E NIT, Freesat BAT, SDT, and Huffman-encoded EPG via `tsduck` (`tsp`), automatically filtering out encrypted channels and mapping official UK regional HD LCNs (default: `England HD: West Midlands`).
- **Plex DVR & IPTV Ready**: Exposes `/discover.json`, `/device.xml`, `/lineup_status.json`, `/lineup.json`, `/playlist.m3u`, `/epg.xml`, `/stream/{lcn}`, and an asyncio UPnP/SSDP responder (`239.255.255.250:1900`).
- **Modern Security Model**:
  - Runs as unprivileged `satbridge:satbridge` (`SupplementaryGroups=video`) with strict systemd sandboxing (`NoNewPrivileges=yes`, `ProtectSystem=strict`, `ProtectHome=yes`, empty `CapabilityBoundingSet`).
  - Zero-sudo restarts via root-owned `satbridge-restart.path` watching `/opt/satbridge/data/.restart-trigger`.
  - Split trust boundary: media endpoints are unauthenticated for Plex/VLC but guarded by a private-LAN IP middleware; admin routes require first-boot `scrypt` password setup, signed `HttpOnly` + `SameSite=Strict` cookies, double-submit `X-CSRF-Token`, and a 5/min/IP login rate limiter.
- **Verified Backups, Snapshots & Google Drive `rclone` Sync**: Deterministic `.tar.gz` exports with `manifest.json` SHA-256 digests, hardened archive restore with pre-restore snapshots (retains last 5), and optional `rclone` Google Drive backup (retains newest 10).
- **Verified Self-Updater**: Checks public or private GitHub Releases (PAT stored in `data/secrets.json`, mode `0600`), verifies `SHA256SUMS`, snapshots `app/` (`data/app_backups/`), swaps code atomically, and supports one-click rollback.
- **Zero-Build Frontend**: Single-page vanilla HTML5/CSS3/ES6 dashboard served directly by FastAPI with strict CSP headers.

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

```bash
git clone https://github.com/skull900r/satbridge.git
cd satbridge
sudo ./install.sh
```

The installer creates the `satbridge` user, installs `/opt/satbridge`, sets up `.venv`, applies `0750`/`0600` permissions, enables `satbridge.service`, `satbridge-restart.path`, and `satbridge-update.timer`, and adds private-LAN UFW rules if UFW is active.

---

## Plex Live TV & DVR Pairing

1. Open **Plex Web → Settings → Live TV & DVR → Set Up Plex DVR**.
2. SatBridge auto-announces via SSDP, or click **Don't see your HDHomeRun device?** and enter `http://<appliance-lan-ip>:5004`.
3. When prompted for an Electronic Program Guide, choose **Have an XMLTV guide on your server?** and enter:
   `http://<appliance-lan-ip>:5004/epg.xml`

---

## Publishing a GitHub Release (Public or Private Repo)

1. Bump `__version__` in `app/version.py` (e.g., `1.1.0`).
2. Commit, tag, and push:
   ```bash
   git tag -a v1.1.0 -m "Release v1.1.0"
   ./scripts/push_all.sh
   ```
3. GitHub Actions (`.github/workflows/release.yml`) runs `SATBRIDGE_MOCK=1 pytest`, builds `satbridge-v1.1.0.tar.gz` + `SHA256SUMS`, and publishes the GitHub Release.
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
