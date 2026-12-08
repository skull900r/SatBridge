# SatBridge Workspace Rules

These rules apply to all future development sessions in this repository:

1. **Mock-Mode Test Verification (`SATBRIDGE_MOCK=1 pytest`)**
   - Always run `SATBRIDGE_MOCK=1 pytest` after any code changes and fix any failures before finishing.
   - Preserve full mock-mode support in `tuner.py`, `freesat.py`, `updater.py`, `backup.py`, and `ssdp.py` so end-to-end testing works without `/dev/dvb/adapter0`, GitHub network access, or `rclone`.

2. **Zero-Build Vanilla Frontend**
   - Keep `app/static/index.html` as self-contained vanilla HTML5, CSS3, and ES6 JavaScript served directly by FastAPI.
   - Never introduce Node.js, npm, React, TypeScript, Vite, Webpack, or external CDN/bundler dependencies.
   - Maintain strict Content-Security-Policy compatibility (`default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'`).

3. **Subprocess & Secret Security Invariants**
   - Never introduce `shell=True` in `subprocess` or `asyncio.create_subprocess_exec`. Always pass explicit argument lists and validate LCNs, regions, GitHub repos, and `rclone` paths against strict allowlists.
   - Never hardcode credentials or expose raw secrets/tokens in API responses. Store password hashes in `data/auth.json` (`0600`) and API tokens in `data/secrets.json` (`0600`).
   - Maintain the split trust boundary: media endpoints remain behind the private-LAN IP middleware; admin/mutating `/api/*` endpoints require signed `HttpOnly` session cookies and double-submit `X-CSRF-Token` validation on `POST`.

4. **Systemd Sandboxing Compatibility**
   - Preserve `systemd` hardening compatibility (`ProtectHome=yes`, `NoNewPrivileges=yes`, `ProtectSystem=strict`, `CapabilityBoundingSet=`, and `/opt/satbridge/data/` state isolation).
   - Never invoke `sudo` from application code; trigger service restarts solely by touching `/opt/satbridge/data/.restart-trigger` for `satbridge-restart.path`.
   - Keep `rclone.conf` and all runtime state/snapshots under `/opt/satbridge/data/` using atomic writes (`tempfile` + `os.replace`).
