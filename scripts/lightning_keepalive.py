#!/usr/bin/env python3
"""Dynamic keep-alive & health check for a Lightning AI Studio.

Designed to stay well below the Lightning AI idle auto-sleep threshold (~10 min)
with organic jitter, SSH heartbeat activity, service self-healing (Hermes gateway
+ Cloudflare tunnel), dynamic URL discovery, and optional free-CPU wake-up via
`LIGHTNING_API_KEY` (Service Account key).

All sensitive identifiers and live tunnel URLs are kept masked in stdout/summary
so logs remain safe even in a public repository.
"""

from __future__ import annotations

import os
import random
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

USER_AGENTS = (
    "Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 Chrome/131.0 Mobile Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36",
    "Hermes-HealthCheck/1.0 (+keepalive)",
)

PROBE_PATHS = ("/", "/login", "/api/health", "/favicon.ico")


def _log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
    print(f"[{ts}] {msg}", flush=True)


def _write_summary(lines: list[str]) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def _ensure_studio_awake_via_sdk() -> str:
    """Optionally wake the Studio on free Machine.CPU if LIGHTNING_API_KEY is configured."""
    api_key = (os.environ.get("LIGHTNING_API_KEY") or "").strip()
    studio_name = (os.environ.get("LIGHTNING_STUDIO_NAME") or "").strip()
    teamspace = (os.environ.get("LIGHTNING_TEAMSPACE") or "").strip()
    if not (api_key and studio_name and teamspace):
        return "skipped (no LIGHTNING_API_KEY configured)"

    try:
        from lightning_sdk import Machine, Studio  # type: ignore[import-not-found]
    except ImportError:
        return "skipped (lightning-sdk not installed)"

    studio = Studio(name=studio_name, teamspace=teamspace)
    status = str(getattr(studio, "status", "unknown"))
    _log(f"SDK studio status: {status}")
    if "running" not in status.lower():
        _log("Studio is not running; waking on free Machine.CPU...")
        studio.start(machine=Machine.CPU)
        studio.refresh()
        return f"woken -> {studio.status}"
    return f"already {status}"


def _ssh_heartbeat_and_discover(studio_id: str, ssh_key_pem: str) -> tuple[bool, str | None, str]:
    """Send a lightweight dynamic heartbeat via SSH, ensure Hermes is up, and return its URL."""
    with tempfile.TemporaryDirectory() as tmpdir:
        key_path = Path(tmpdir) / "id_ed25519"
        key_path.write_text(ssh_key_pem.strip() + "\n", encoding="utf-8")
        key_path.chmod(0o600)

        remote = f"s_{studio_id}@ssh.lightning.ai"
        remote_script = r"""
set -e
export PATH="$HOME/.local/bin:$PATH"
TS=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
mkdir -p "$HOME/.hermes"
printf '%s\n' "$TS" > "$HOME/.hermes/.keepalive_heartbeat"

GW_OK=0
CF_OK=0
pgrep -f "gateway run" >/dev/null 2>&1 && GW_OK=1 || true
pgrep -f "cloudflared tunnel" >/dev/null 2>&1 && CF_OK=1 || true

HEALED=0
if [ "$GW_OK" -eq 0 ] || [ "$CF_OK" -eq 0 ]; then
  if [ -x "$HOME/start_hermes_remote.sh" ]; then
    bash "$HOME/start_hermes_remote.sh" >/dev/null 2>&1 || true
    HEALED=1
    pgrep -f "gateway run" >/dev/null 2>&1 && GW_OK=1 || true
    pgrep -f "cloudflared tunnel" >/dev/null 2>&1 && CF_OK=1 || true
  fi
fi

URL=""
if [ -f "$HOME/.hermes/current_public_url.txt" ]; then
  URL=$(head -n 1 "$HOME/.hermes/current_public_url.txt" | tr -d '\r\n')
fi

LOAD=$(cut -d' ' -f1-3 /proc/loadavg 2>/dev/null || echo "n/a")
echo "META:gw=${GW_OK}:cf=${CF_OK}:healed=${HEALED}:load=${LOAD}"
if [ -n "$URL" ]; then
  echo "URL:${URL}"
fi
"""
        cmd = [
            "ssh",
            "-i",
            str(key_path),
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "ConnectTimeout=15",
            "-o",
            "ServerAliveInterval=10",
            "-o",
            "LogLevel=ERROR",
            remote,
            "bash -s",
        ]
        proc = subprocess.run(
            cmd,
            input=remote_script,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if proc.returncode != 0:
            return False, None, f"ssh_exit_{proc.returncode}"

        meta = "ok"
        discovered_url: str | None = None
        for line in proc.stdout.splitlines():
            if line.startswith("META:"):
                meta = line[5:].strip()
            elif line.startswith("URL:"):
                discovered_url = line[4:].strip()
        return True, discovered_url, meta


def _ping_http(url: str) -> str:
    """Send a dynamic HTTPS probe to the discovered tunnel endpoint without leaking the URL."""
    path = random.choice(PROBE_PATHS)
    nonce = f"{int(time.time())}-{random.randint(1000, 9999)}"
    parsed = urllib.parse.urlsplit(url)
    target = f"{parsed.scheme}://{parsed.netloc}{path}?hb={nonce}"
    req = urllib.request.Request(
        target,
        method="GET",
        headers={
            "User-Agent": random.choice(USER_AGENTS),
            "Cache-Control": "no-cache",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return f"HTTP {resp.status} ({path})"
    except urllib.error.HTTPError as exc:
        # 302 / 401 / 404 still confirm both tunnel and Hermes gateway are alive
        return f"HTTP {exc.code} ({path})"
    except Exception as exc:
        return f"HTTP error ({type(exc).__name__})"


def main() -> int:
    # Dynamic pre-probe jitter (3s - 35s) keeps timing organic while staying well under idle sleep
    jitter_s = round(random.uniform(3.0, 35.0), 1)
    _log(f"Applying dynamic jitter: {jitter_s}s")
    time.sleep(jitter_s)

    sdk_result = _ensure_studio_awake_via_sdk()
    _log(f"SDK check: {sdk_result}")

    studio_id = (os.environ.get("LIGHTNING_STUDIO_ID") or "").strip()
    ssh_key = os.environ.get("LIGHTNING_SSH_PRIVATE_KEY") or ""
    if not studio_id or not ssh_key.strip():
        _log("Missing LIGHTNING_STUDIO_ID or LIGHTNING_SSH_PRIVATE_KEY secret.")
        return 1

    ok, public_url, meta = False, None, "not_attempted"
    attempts = 3 if sdk_result.startswith("woken") else 2
    for attempt in range(1, attempts + 1):
        ok, public_url, meta = _ssh_heartbeat_and_discover(studio_id, ssh_key)
        if ok:
            break
        if attempt < attempts:
            _log(f"SSH attempt {attempt}/{attempts} failed ({meta}); retrying in 5s...")
            time.sleep(5)
    if not ok:
        _log(f"SSH heartbeat failed ({meta}). Studio may be sleeping (add LIGHTNING_API_KEY secret for auto-wake).")
        _write_summary([
            "### Lightning AI Keep-Alive",
            f"- **Jitter:** `{jitter_s}s`",
            f"- **SDK wake check:** `{sdk_result}`",
            f"- **SSH heartbeat:** failed (`{meta}`)",
        ])
        return 1

    _log(f"SSH heartbeat OK ({meta})")

    http_status = "skipped (no dynamic URL found)"
    if public_url and public_url.startswith("https://"):
        # Perform 1 to 2 lightly spaced dynamic HTTP pings to keep both tunnel & gateway active
        http_status = _ping_http(public_url)
        _log(f"Dynamic endpoint probe #1: {http_status} (URL masked for public repo safety)")
        if random.random() < 0.6:
            pause = round(random.uniform(8.0, 22.0), 1)
            time.sleep(pause)
            http_status_2 = _ping_http(public_url)
            _log(f"Dynamic endpoint probe #2 (+{pause}s): {http_status_2}")
            http_status = f"{http_status} -> {http_status_2}"

    _write_summary([
        "### Lightning AI Keep-Alive",
        f"- **Timestamp (UTC):** `{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}`",
        f"- **Dynamic jitter:** `{jitter_s}s`",
        f"- **SDK check:** `{sdk_result}`",
        f"- **SSH heartbeat & self-heal:** `{meta}`",
        f"- **Dynamic HTTP probe:** `{http_status}` *(URL masked)*",
    ])
    return 0


if __name__ == "__main__":
    sys.exit(main())
