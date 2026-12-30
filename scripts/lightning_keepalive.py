#!/usr/bin/env python3
"""Dynamic keep-alive & self-healing wake loop for a Lightning AI Studio.

Fast path (Studio already running):
  SSH heartbeat -> verify/self-heal Hermes + cloudflared -> dynamic HTTP probe.
  Avoids touching OAuth tokens while the Studio is healthy.

Auto-wake path (after Lightning AI's 4-hour free-tier stop):
  Uses dedicated human OAuth session (`LIGHTNING_LOGIN_JSON`, base64) so free
  Machine.CPU + private Studio ownership work without 403/400 errors. Falls back
  to `LIGHTNING_API_KEY` if no login JSON is configured. When `lightning-sdk`
  rotates the refresh token on disk, writes the updated base64 payload to
  `$RUNNER_TEMP/updated_login.b64` so the workflow persists it back to Secrets.
"""

from __future__ import annotations

import base64
import hashlib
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


def _prepare_login_file() -> tuple[Path | None, str | None]:
    """Decode LIGHTNING_LOGIN_JSON (base64 or raw JSON) into a 0600 file."""
    raw = (os.environ.get("LIGHTNING_LOGIN_JSON") or "").strip()
    if not raw:
        return None, None

    if raw.startswith("{"):
        decoded = raw.encode("utf-8")
    else:
        decoded = base64.b64decode(raw)

    base_dir = Path(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir())
    login_path = base_dir / "lightning_login.json"
    login_path.write_bytes(decoded)
    login_path.chmod(0o600)
    os.environ["LIGHTNING_LOGIN_PATH"] = str(login_path)
    # Dedicated human OAuth session takes precedence over Service Account key
    os.environ.pop("LIGHTNING_API_KEY", None)
    return login_path, hashlib.sha256(decoded).hexdigest()


def _export_updated_login(login_path: Path | None, initial_sha: str | None) -> bool:
    """If lightning-sdk refreshed login.json, stage updated base64 for secret persistence."""
    if not login_path or not login_path.is_file():
        return False
    current = login_path.read_bytes()
    if hashlib.sha256(current).hexdigest() == initial_sha:
        return False
    out_dir = Path(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir())
    out_file = out_dir / "updated_login.b64"
    out_file.write_text(base64.b64encode(current).decode("ascii"), encoding="utf-8")
    out_file.chmod(0o600)
    _log("OAuth login.json was refreshed; staged updated token for GitHub Secret persistence.")
    return True


def _wake_studio_via_sdk() -> tuple[bool, str]:
    """Wake the Studio on free Machine.CPU with retry and status wait (up to 150s)."""
    studio_name = (os.environ.get("LIGHTNING_STUDIO_NAME") or "").strip()
    teamspace = (os.environ.get("LIGHTNING_TEAMSPACE") or "").strip()
    has_login = bool((os.environ.get("LIGHTNING_LOGIN_JSON") or "").strip())
    has_api_key = bool((os.environ.get("LIGHTNING_API_KEY") or "").strip())

    if not (studio_name and teamspace and (has_login or has_api_key)):
        return False, "skipped (missing LIGHTNING_LOGIN_JSON / LIGHTNING_API_KEY or studio info)"

    login_path, initial_sha = _prepare_login_file()
    try:
        from lightning_sdk import Machine, Studio  # type: ignore[import-not-found]
    except ImportError:
        return False, "error (lightning-sdk not installed)"

    try:
        owner = (os.environ.get("LIGHTNING_ORG") or "kmsohenry-org").strip()
        studio = Studio(name=studio_name, teamspace=teamspace, owner=owner)
        status = str(getattr(studio, "status", "unknown"))
        _log(f"SDK studio status: {status}")

        if "running" not in status.lower():
            last_err: Exception | None = None
            for attempt in (1, 2):
                try:
                    _log(f"Waking Studio on free Machine.CPU (attempt {attempt}/2)...")
                    studio.start(machine=Machine.CPU)
                    last_err = None
                    break
                except Exception as exc:
                    last_err = exc
                    _log(f"start() attempt {attempt}/2 raised {type(exc).__name__}: {exc}")
                    if attempt == 1:
                        time.sleep(5)
                        try:
                            studio.refresh()
                            if "running" in str(getattr(studio, "status", "")).lower():
                                last_err = None
                                break
                        except Exception:
                            pass
            if last_err is not None:
                if "private Studio access" not in str(last_err):
                    return False, f"start_failed ({type(last_err).__name__}: {last_err})"
                _log("Private Studio cannot be started by service account; using service-account copy...")
                try:
                    copy = Studio(name="hermes-studio-sa", teamspace=teamspace, owner=owner)
                    _log(f"Existing copy: {copy.name} status={copy.status}")
                    if "fail" in str(copy.status).lower():
                        _log("Copy failed; deleting it and duplicating again...")
                        copy.delete()
                        time.sleep(5)
                        copy = studio.duplicate(name="hermes-studio-sa")
                        _log(f"Re-duplicated Studio as {copy.name} status={copy.status}")
                except Exception:
                    copy = studio.duplicate(name="hermes-studio-sa")
                    _log(f"Duplicated Studio as {copy.name} status={copy.status}")
                os.environ["LIGHTNING_STUDIO_ID"] = str(copy.id)
                os.environ["LIGHTNING_STUDIO_NAME"] = str(copy.name)
                deadline_copy = time.time() + 240.0
                while time.time() < deadline_copy:
                    copy.refresh()
                    status_copy = str(getattr(copy, "status", "unknown"))
                    _log(f"Copy status: {status_copy}")
                    if "running" in status_copy.lower():
                        return True, f"service-account copy running -> {status_copy}"
                    if "stopped" in status_copy.lower():
                        try:
                            copy.start(machine=Machine.CPU)
                        except Exception as exc:
                            _log(f"Copy start not ready yet: {type(exc).__name__}: {exc}")
                    time.sleep(10)
                return False, "copy_wake_timeout"

        deadline = time.time() + 150.0
        while time.time() < deadline:
            studio.refresh()
            status = str(getattr(studio, "status", "unknown"))
            if "running" in status.lower():
                return True, f"woken -> {status}"
            time.sleep(5)
        return False, f"wake_timeout (last status={status})"
    except Exception as exc:
        return False, f"sdk_error ({type(exc).__name__}: {exc})"
    finally:
        _export_updated_login(login_path, initial_sha)


def _ssh_heartbeat_and_discover(
    studio_id: str,
    ssh_key_pem: str,
    *,
    force_heal: bool = False,
) -> tuple[bool, str | None, str]:
    """Send a lightweight dynamic heartbeat via SSH, self-heal Hermes, and read live URL."""
    with tempfile.TemporaryDirectory() as tmpdir:
        key_path = Path(tmpdir) / "id_ed25519"
        key_path.write_text(ssh_key_pem.strip() + "\n", encoding="utf-8")
        key_path.chmod(0o600)

        remote = f"s_{studio_id}@ssh.lightning.ai"
        force_flag = "1" if force_heal else "0"
        remote_script = f"""
set -e
export PATH="$HOME/.local/bin:$PATH"
TS=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
mkdir -p "$HOME/.hermes"
printf '%s\\n' "$TS" > "$HOME/.hermes/.keepalive_heartbeat"

GW_OK=0
TUN_OK=0
pgrep -f "[g]ateway run" >/dev/null 2>&1 && GW_OK=1 || true
pgrep -x cloudflared >/dev/null 2>&1 && TUN_OK=1 || true

HEALED=0
if [ "{force_flag}" -eq 1 ] || [ "$GW_OK" -eq 0 ] || [ "$TUN_OK" -eq 0 ]; then
  if [ -x "$HOME/start_hermes_remote.sh" ]; then
    bash "$HOME/start_hermes_remote.sh" >/dev/null 2>&1 || true
    HEALED=1
    pgrep -f "[g]ateway run" >/dev/null 2>&1 && GW_OK=1 || true
    pgrep -x cloudflared >/dev/null 2>&1 && TUN_OK=1 || true
  fi
fi

TMUX_OK=0
if command -v tmux >/dev/null 2>&1; then
  tmux has-session -t hermes 2>/dev/null || tmux new-session -d -s hermes 2>/dev/null || true
  tmux has-session -t hermes 2>/dev/null && TMUX_OK=1 || true
fi

URL=""
if [ -f "$HOME/.hermes/current_public_url.txt" ]; then
  URL=$(head -n 1 "$HOME/.hermes/current_public_url.txt" | tr -d '\\r\\n')
fi

LOAD=$(cut -d' ' -f1-3 /proc/loadavg 2>/dev/null || echo "n/a")
echo "META:gw=${{GW_OK}}:tun=${{TUN_OK}}:healed=${{HEALED}}:tmux=${{TMUX_OK}}:load=${{LOAD}}"
if [ -n "$URL" ]; then
  echo "URL:${{URL}}"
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
        try:
            proc = subprocess.run(
                cmd,
                input=remote_script,
                capture_output=True,
                text=True,
                timeout=150,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return False, None, "ssh_timeout"

        if proc.returncode != 0:
            err_hint = (proc.stderr or "").strip().splitlines()[-1:] or [""]
            return False, None, f"ssh_exit_{proc.returncode}:{err_hint[0][:80]}"

        meta = "ok"
        discovered_url: str | None = None
        for line in proc.stdout.splitlines():
            if line.startswith("META:"):
                meta = line[5:].strip()
            elif line.startswith("URL:"):
                discovered_url = line[4:].strip()
        return True, discovered_url, meta


def _ping_http(url: str) -> str:
    """Send a dynamic HTTPS probe to the discovered endpoint without leaking the URL."""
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
        return f"HTTP {exc.code} ({path})"
    except Exception as exc:
        return f"HTTP error ({type(exc).__name__})"


def main() -> int:
    # 1. Fail-fast secret validation before jitter
    studio_id = (os.environ.get("LIGHTNING_STUDIO_ID") or "").strip()
    ssh_key = os.environ.get("LIGHTNING_SSH_PRIVATE_KEY") or ""
    if not studio_id or not ssh_key.strip():
        _log("Missing LIGHTNING_STUDIO_ID or LIGHTNING_SSH_PRIVATE_KEY secret.")
        return 1

    # 2. Dynamic pre-probe jitter (3s - 30s)
    jitter_s = round(random.uniform(3.0, 30.0), 1)
    _log(f"Applying dynamic jitter: {jitter_s}s")
    time.sleep(jitter_s)

    # 3. Fast path: try SSH first (avoids touching OAuth login when Studio is already Running)
    sdk_result = "not needed (Studio already awake)"
    ok, public_url, meta = _ssh_heartbeat_and_discover(studio_id, ssh_key)

    # 4. Auto-wake path: only if SSH fails (e.g., after the 4-hour free-tier stop)
    if not ok:
        _log(f"Initial SSH failed ({meta}); triggering SDK auto-wake...")
        woke, sdk_result = _wake_studio_via_sdk()
        _log(f"SDK auto-wake result: {sdk_result}")
        if woke:
            studio_id = (os.environ.get("LIGHTNING_STUDIO_ID") or studio_id).strip()
            for attempt in range(1, 5):
                ok, public_url, meta = _ssh_heartbeat_and_discover(studio_id, ssh_key)
                if ok:
                    break
                _log(f"Post-wake SSH attempt {attempt}/4 failed ({meta}); retrying in 8s...")
                time.sleep(8)

    if not ok:
        _log(f"Keep-alive failed: sdk={sdk_result} | ssh={meta}")
        _write_summary([
            "### Lightning AI Keep-Alive (FAILED)",
            f"- **Jitter:** `{jitter_s}s`",
            f"- **SDK wake:** `{sdk_result}`",
            f"- **SSH heartbeat:** `{meta}`",
        ])
        return 1

    _log(f"SSH heartbeat OK ({meta})")

    http_status = "skipped (no dynamic URL found)"
    if public_url and public_url.startswith("https://"):
        http_status = _ping_http(public_url)
        _log(f"Dynamic endpoint probe #1: {http_status} (URL masked for public repo safety)")
        if any(bad in http_status for bad in ("HTTP 530", "HTTP 502", "HTTP 503", "HTTP error")):
            _log("Endpoint unhealthy (530/502/503); rotating tunnel via start_hermes_remote.sh...")
            _ssh_heartbeat_and_discover(
                studio_id,
                ssh_key,
                force_heal=True,
            )
            time.sleep(5)
            http_status = _ping_http(public_url)
            _log(f"Dynamic endpoint probe after heal: {http_status}")
        elif random.random() < 0.5:
            pause = round(random.uniform(8.0, 18.0), 1)
            time.sleep(pause)
            http_status_2 = _ping_http(public_url)
            _log(f"Dynamic endpoint probe #2 (+{pause}s): {http_status_2}")
            http_status = f"{http_status} -> {http_status_2}"

    _write_summary([
        "### Lightning AI Keep-Alive",
        f"- **Timestamp (UTC):** `{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}`",
        f"- **Dynamic jitter:** `{jitter_s}s`",
        f"- **SDK wake:** `{sdk_result}`",
        f"- **SSH heartbeat & self-heal:** `{meta}`",
        f"- **Dynamic HTTP probe:** `{http_status}` *(URL masked)*",
    ])
    return 0


if __name__ == "__main__":
    sys.exit(main())
