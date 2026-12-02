# Claude Duet Deep Radar 24/7 (GitHub Actions Worker)

Stateless, zero-secret scheduled HTTP deep-radar worker running on GitHub Actions.

- Scans public zero-login feeds (`ArcticShift Reddit`, optional `Reddit Official OAuth` for 0s lag, `GitHub Issues`, `HN Algolia`, `Telegram Web t.me/s`, public `Skool` pages, `dev-null.sh`, plus `t.co` expansion).
- Sends only newly discovered invite codes & vetted offer leads directly to the configured Cloud Radar hub via encrypted GitHub Actions Secrets (`CLOUD_RADAR_URL`, `SYNC_API_SECRET`, optional `GEMINI_API_KEY`, optional `REDDIT_CLIENT_ID`, optional `REDDIT_CLIENT_SECRET`).
- Stores no credentials, accounts, or invite code ledgers inside the repository or cache (`--no-ledger-backup`).
