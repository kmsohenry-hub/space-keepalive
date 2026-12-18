# space-keepalive

Automated GitHub Actions keep-alive workflows for cloud workspaces and services.

## Workflows

1. **`.github/workflows/keepalive.yml`** — Pings Hugging Face Spaces every 10 minutes.
2. **`.github/workflows/lightning-keepalive.yml`** — Dynamic keep-alive every **5 minutes** (with randomized jitter and dynamic endpoint discovery) for **Lightning AI Studio**:
   - Sends a lightweight SSH heartbeat below the idle auto-sleep threshold.
   - Verifies that background services (`hermes gateway` and `cloudflared`) are running and self-heals them via `~/start_hermes_remote.sh` if needed.
   - Dynamically discovers the active HTTPS endpoint from `~/.hermes/current_public_url.txt` and sends randomized HTTP health checks *(URL and credentials are never printed in public logs)*.
   - Optionally wakes the Studio automatically on free `Machine.CPU` if `LIGHTNING_API_KEY` (Service Account key) is configured.

## Required GitHub Actions Secrets (Lightning AI)

| Secret | Required | Purpose |
| :--- | :---: | :--- |
| `LIGHTNING_SSH_PRIVATE_KEY` | Yes | Ed25519 SSH private key authorized on Lightning AI |
| `LIGHTNING_STUDIO_ID` | Yes | Target Lightning AI Studio ID |
| `LIGHTNING_STUDIO_NAME` | Optional | Studio name (used with `LIGHTNING_API_KEY` for auto-wake) |
| `LIGHTNING_TEAMSPACE` | Optional | Teamspace `owner/name` (used with `LIGHTNING_API_KEY`) |
| `LIGHTNING_API_KEY` | Optional | Permanent Service Account key (`lit_sa_...`) to auto-wake on free CPU if stopped |
