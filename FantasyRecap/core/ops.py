"""
Operational Reliability Utilities: Atomic Process Locking, Logging & Ops Alerts
===============================================================================
- `ProcessLock`: Uses `fcntl.flock` on macOS/Linux so stale PID files and PID
  recycling can never block or double-fire cron-scheduled orchestrator runs.
- `notify_ops`: Sends structured error/warning/health alerts to an optional
  `DISCORD_WEBHOOK_OPS` channel without polluting league-facing channels.
"""

import fcntl
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional
import requests

from FantasyRecap.core.manifest import PROJECT_ROOT

_LEVEL_COLORS = {
    "error": 0xE74C3C,
    "warning": 0xF39C12,
    "info": 0x3498DB,
    "success": 0x2ECC71,
}


def get_logger(name: str, level: int = logging.INFO) -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        fmt = logging.Formatter("[%(asctime)s] %(levelname)s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
        handler.setFormatter(fmt)
        logger.addHandler(handler)
    logger.setLevel(level)
    return logger


class ProcessLock:
    """
    Non-blocking atomic OS file lock backed by `fcntl.flock(LOCK_EX | LOCK_NB)`.
    Automatically released by the kernel if the process exits or is killed.
    """

    def __init__(self, lock_path: Path):
        self.lock_path = Path(lock_path)
        self._fp = None
        self.acquired = False

    def acquire(self) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fp = open(self.lock_path, "a+")
        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fp.close()
            self.acquired = False
            return False
        fp.seek(0)
        fp.truncate()
        fp.write(f"{os.getpid()}\n")
        fp.flush()
        self._fp = fp
        self.acquired = True
        return True

    def release(self) -> None:
        if self._fp is not None:
            try:
                fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                self._fp.close()
            except OSError:
                pass
            self._fp = None
        self.acquired = False

    @classmethod
    def is_locked(cls, lock_path: Path) -> bool:
        """Non-destructively checks whether another live process currently holds the lock."""
        p = Path(lock_path)
        if not p.exists():
            return False
        fp = open(p, "a+")
        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
            return False
        except BlockingIOError:
            return True
        finally:
            fp.close()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()
        return False


def _get_commissioner_discord_id() -> str:
    """Returns `DISCORD_OPS_USER_ID` or Nick Christus's canonical Discord ID from `league_manifest.json`."""
    env_uid = os.getenv("DISCORD_OPS_USER_ID", "").strip()
    if env_uid:
        return env_uid
    try:
        from FantasyRecap.core.manifest import load_manifest
        for t in load_manifest().get("teams", []):
            if "nick" in (t.get("owner") or "").lower() and t.get("discord_id"):
                return str(t["discord_id"]).strip()
    except Exception:
        pass
    return ""


def _ops_cooldown_allows(title: str, cooldown_sec: int, cooldown_file: Path) -> bool:
    """Prevents repeating cron failures from spamming DMs/webhooks more than once per `cooldown_sec`."""
    if cooldown_sec <= 0:
        return True
    now = time.time()
    data = {}
    try:
        if cooldown_file.exists():
            data = json.loads(cooldown_file.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    last_ts = float(data.get(title, 0.0) or 0.0)
    if (now - last_ts) < cooldown_sec:
        return False
    data[title] = now
    try:
        cooldown_file.parent.mkdir(parents=True, exist_ok=True)
        cooldown_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception:
        pass
    return True


def notify_ops(
    title: str,
    message: str,
    *,
    level: str = "error",
    fields: Optional[List[dict]] = None,
    cooldown_sec: int = 7200,
) -> bool:
    """
    Posts a private operational alert to `DISCORD_WEBHOOK_OPS` if configured, OR falls back
    to sending a private Discord DM directly to the Commissioner via `DISCORD_BOT_TOKEN`
    (never leaking stack traces into public league channels!).
    Throttles identical alert titles to once per `cooldown_sec` (default 2 hours).
    Never sends live alerts during unit test runs (`unittest` / `pytest` / `BFL_DISABLE_OPS_ALERTS=1`).
    """
    if os.getenv("BFL_DISABLE_OPS_ALERTS") == "1" or "unittest" in sys.modules or "pytest" in sys.modules:
        return False

    cooldown_file = Path(__file__).resolve().parent.parent / "live_state" / "ops_alert_cooldowns.json"
    if not _ops_cooldown_allows(title, cooldown_sec, cooldown_file):
        return False

    embed = {
        "title": title[:256],
        "description": message[:3900],
        "color": _LEVEL_COLORS.get(level.lower(), 0x95A5A6),
        "fields": fields or [],
        "footer": {"text": f"BFL Ops • {PROJECT_ROOT.name}"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    webhook = os.getenv("DISCORD_WEBHOOK_OPS", "").strip()
    if webhook:
        payload = {"username": "BFL Bot Ops", "embeds": [embed]}
        try:
            resp = requests.post(webhook, json=payload, timeout=8)
            return resp.status_code in (200, 204)
        except Exception:
            return False

    # Private DM fallback to Commissioner via Discord Bot Token (zero public-channel leaks!)
    bot_token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    uid = _get_commissioner_discord_id()
    if not bot_token or not uid:
        return False
    headers = {"Authorization": f"Bot {bot_token}", "Content-Type": "application/json"}
    try:
        dm_r = requests.post(
            "https://discord.com/api/v10/users/@me/channels",
            headers=headers,
            json={"recipient_id": uid},
            timeout=8,
        )
        if dm_r.status_code not in (200, 201):
            return False
        chan_id = dm_r.json().get("id")
        if not chan_id:
            return False
        msg_r = requests.post(
            f"https://discord.com/api/v10/channels/{chan_id}/messages",
            headers=headers,
            json={"embeds": [embed]},
            timeout=8,
        )
        return msg_r.status_code in (200, 201)
    except Exception:
        return False
