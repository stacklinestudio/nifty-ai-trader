# Security

The repository is **public**. Treat every committed byte as published.

- Secrets exist only in `.env.local` (git-ignored) or `secrets/` token storage (git-ignored). Never in code, docs,
  commits, chat, screenshots or cloud-synced plain text. `.env.example` lists keys with empty values only.
- Git ignores `.env*` (except `.env.example`), `*.token`, `secrets/`, `credentials/`, `*.db`, `*.sqlite`, `*.csv`,
  `data/private/`, `reports/generated/`, `logs/`, the local token-exchange script `ee.py`, and the Obsidian vault
  folder `NiftyAITrader/`. `tests/test_repository_hygiene.py` enforces the ignore rules and that nothing
  secret-shaped is tracked.
- Piece 21 scanned **all 691 blobs in the full Git history (all branches)** for Anthropic keys, Kite
  key/secret/token assignments, Discord webhooks, Telegram bot tokens and long secret assignments: **no real
  credential was found** (one hit is a synthetic `sk-review...` literal inside a redaction test). Re-run a history scan
  before every push.
- No browser credential automation is implemented. The Kite login is manual, once per day.
- **Dashboard:** binds `127.0.0.1` by default. LAN access requires `DASHBOARD_BIND_HOST` **and** a
  `DASHBOARD_ACCESS_TOKEN` of at least 24 characters, otherwise the server stays on loopback. Non-loopback requests
  must authenticate on every route (HttpOnly, SameSite=Strict session cookie holding an HMAC of the token; Bearer
  header; or a one-time `?token=` that is redirected away). Trust model: any process on the same machine is trusted
  without a token, so never put a reverse proxy or tunnel in front of port 8765. Traffic is plain HTTP; on shared
  Wi-Fi the token can be sniffed, so use LAN access on a home network only. Sessions do not expire server-side;
  rotating the token revokes every session. The dashboard has no write route (POST/PUT/DELETE/PATCH return 501).
- Untrusted text (AI output, reviewer comments, hypotheses, research summaries) is rendered with `textContent` only.
- Dashboard API responses are allowlisted, size-bounded and scrubbed of configured secret values and key/token shapes.
