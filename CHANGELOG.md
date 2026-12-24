# Changelog

All notable changes to **SatBridge** are documented in this file.

## [1.1.6] - 2026-12-24
### Fixed
- **OS/Python Upgrade Virtualenv Recovery (`install.sh`):** [`install.sh`](install.sh) now detects missing, broken, or Python minor-version-mismatched `/opt/satbridge/.venv` environments (including stale `python` symlinks after distro upgrades), backs up the old venv until reinstall completes, installs packages via `python -m pip`, and resets/restarts `satbridge.service` when the venv is rebuilt.

## [1.1.5] - 2026-12-13
### Fixed
- **Channel-Switch Cleanup Race (`Device or resource busy`):** [`_cleanup_stream`](app/tuner.py) now holds the tuner lock until `dvbv5-zap`/`tsp` exit and orphan processes are reaped before marking the tuner `idle`, and `stream_channel` enforces a 0.3s `em28xx` settle window after any release so rapid channel changes no longer collide on `/dev/dvb/adapter0/frontend0`.
- **TSDuck (`tsp`) Fault Capture:** [`stream_channel`](app/tuner.py) now captures `tsp` `stderr` into logs and `Last Fault` instead of discarding it to `DEVNULL`.

### Added
- **Active Client & Data Streamed Telemetry:** The dashboard tuner card now displays the connected client IP (`Active Client`) and formatted byte counter (`Data Streamed`).

## [1.1.4] - 2026-12-12
### Added
- **Mid-stream auto-recovery:** if a live stream stalls (10s without TS data) or the tuner errors after data was flowing, SatBridge now reaps stale tuner processes and re-tunes automatically (up to 3 times), requesting a USB tuner reset from the 2nd attempt. Previously the stream just ended and needed a manual Reset Tuner and Plex restart. Each event is logged and shown as the tuner's last error.

## [1.1.3] - 2026-12-11
### Fixed
- **Release workflow:** `secrets` context in a step-level `if` invalidated `release.yml`; moved to job `env` so tag pushes build and attach `satbridge-vX.Y.Z.tar.gz` + `SHA256SUMS` for in-app updates.

## [1.1.2] - 2026-12-11
### Fixed
- **Regional LCN Precedence (`0xFFFF` vs. Regional Match):** [`parse_tsduck_tables_json`](app/freesat.py) now sorts exact regional BAT matches (`reg_word == region_id`) ahead of `0xFFFF` wildcard fallbacks before LCN deduplication, ensuring regional channels like `BBC ONE WMHD` (`region_id=5`) win LCN `101` over `BBC ONE Ln HD`.

## [1.1.1] - 2026-12-11
### Fixed
- **Stale `STREAMING` State Self-Healing:** [`_cleanup_stream`](app/tuner.py) now resets tuner state synchronously before awaiting subprocess termination so ASGI cancellation cannot leave `State: STREAMING` stuck, and `get_status()` self-heals any stale `STREAMING` state with no active `dvbv5-zap`/`tsp` process.
- **West Midlands Freesat Region ID:** Updated `england_hd_west_midlands` `region_id` from `11` (Yorkshire) to `5` in `app/config.py` so `BBC ONE WMHD` (`sid=8941`) maps to LCN `101`.

## [1.1.0] - 2026-12-11
### Added
- **Clean SPTS Streaming Pipeline (`dvbv5-zap -l EXTENDED` → `tsp -P zap`):** Tunes UK Freesat DVB-S2 transponders (`10700–12750 MHz`) and filters the hardware demux down to a single-program transport stream (SPTS) per channel for Plex Live TV & DVR and Sparkle TV.
- **Live Freesat Discovery & Multi-Mux EIT EPG:** Parses TSDuck `#nodes` NIT, SDT, and Freesat BAT (`0xD3`) descriptors from `11426.5 H` and sweeps `PID 18 & 3842` across unique transponders to populate `/epg.xml`.
- **Sparkle TV / IPTV Enrichment:** Added `url-tvg` and `x-tvg-url` headers to `/playlist.m3u`, Freesat LCN category `group-title` mapping (`Entertainment`, `News`, `Movies`, `Lifestyle`, `Music`, `Kids`, `Radio`), and per-channel broadcaster-colored SVG badges (`/static/logos/ch/{lcn}.svg`).
- **In-App Diagnostics & Self-Healing:**
  - Client-disconnect (`request.is_disconnected()`) and 10-second stream stall watchdog.
  - Pure-Python `/proc` orphan reaper for `dvbv5-zap`/`tsp` on `Device or resource busy` and service shutdown.
  - Per-channel **Test** probe (`POST /api/diagnostics/probe/{lcn}`), `Last Tune / Heal` & `Last Fault` telemetry, **Reset Tuner** (`POST /api/tuner/reset`), and live scan elapsed timer.
  - In-app **System & Tuner Logs** viewer (`GET /api/logs`) and zero-sudo **Reset USB** hardware reset (`satbridge-usb-reset.path` + `POST /api/tuner/usb-reset`).
- **Documentation:** Added Tested Hardware (`Hauppauge WinTV-Nova-S2` / `2013:0258 PCTV 461e`), TSDuck `.deb` setup, and Plex/Sparkle TV pairing guides to `README.md`.

## [1.0.0] - 2026-12-08
### Added
- Initial release of **SatBridge** UK Freesat DVB-S2 to Plex/IPTV appliance.
- Least-privilege `systemd` sandboxing (`satbridge` user, `NoNewPrivileges=yes`, `ProtectSystem=strict`, `ProtectHome=yes`, zero-sudo `satbridge-restart.path`).
- Split trust boundary: private-LAN IP middleware on HDHomeRun/media endpoints and `scrypt` + `HttpOnly` session + double-submit `X-CSRF-Token` + sliding-window rate limiting on admin endpoints.
- Verified `.tar.gz` backup/restore with `manifest.json` SHA-256 digests, local snapshots, and optional `rclone` Google Drive sync.
- Public & private PAT GitHub Release self-updater with `SHA256SUMS` verification and rollback.
- Full `SATBRIDGE_MOCK=1` workstation mock mode and `pytest` integration suite.
