# SatBridge Workspace Rules

These rules apply to all future development sessions in this repository:

1. **Mock-Mode First Verification (`SATBRIDGE_MOCK=1`)**
   - Every hardware, updater, and cloud-sync integration (`tuner.py`, `freesat.py`, `updater.py`, `backup.py`, `ssdp.py`) must preserve full mock-mode support when `SATBRIDGE_MOCK=1` is set (or `--dev` is passed without `/dev/dvb/adapter0`).
   - Run `SATBRIDGE_MOCK=1 pytest` after any code change and ensure all tests pass before committing.

2. **Zero Frontend Build Step**
   - `app/static/index.html` must remain self-contained vanilla HTML5, CSS3, and ES6 JavaScript served directly by FastAPI.
   - Never introduce Node.js, npm, React, TypeScript, Vite, Webpack, or external CDN assets.
   - Maintain strict Content-Security-Policy compatibility (`default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'`).

3. **Security Invariants**
   - **Never use `shell=True`** in `subprocess` or `asyncio.create_subprocess_exec`. Always pass explicit argument lists.
   - **Split Trust Boundary**: Media/HDHomeRun endpoints remain unauthenticated for Plex/VLC but must stay behind the private-LAN IP guard (unless explicitly disabled in `config.json`). All admin/mutating `/api/*` endpoints must require a valid signed session cookie and double-submit `X-CSRF-Token` on `POST`.
   - **Secret Isolation**: Never store passwords or GitHub PATs in `config.json`. Keep password hashes in `data/auth.json` (`0600`) and API tokens in `data/secrets.json` (`0600`). Never return raw tokens in API responses.
   - **Atomic Writes**: All state files (`config.json`, `channels.json`, `epg.xml`, `auth.json`, `secrets.json`) must be written via `tempfile.NamedTemporaryFile` in the same directory followed by `os.replace`.
   - **Zero-Sudo Restarts**: Never invoke `sudo` from the application. Trigger service restarts solely by touching `data/.restart-trigger` for `satbridge-restart.path`.
   - **Archive Sanitization**: Any backup restore or update archive extraction must enforce size limits, inspect every `TarInfo` member (regular files only, no `..`, no absolute paths, strict allowlist), and verify SHA-256 digests before touching live state.
