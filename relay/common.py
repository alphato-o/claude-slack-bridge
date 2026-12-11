"""Shared helpers for the relay daemon (relay.py) and its CLI (relayctl.py). Stdlib only."""

import fcntl
import json
import os
import re
from pathlib import Path

# Refused in anything we post. A last line of defence against pasting a credential into
# Slack by accident; it is not a substitute for judgement in the session.
SECRET_RE = re.compile(
    r"xox[abpeors]-[\w-]{10,}|xapp-[\w-]{10,}|\b[rs]k_live_\w{10,}|sk-ant-[\w-]{10,}"
    r"|\bgh[pousr]_\w{20,}|\bya29\.[\w-]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY"
)

EVENT_ID_RE = re.compile(r"^(evt|sys)_[\w-]+$")


class Config:
    def __init__(self, path: str | Path) -> None:
        raw = json.loads(Path(path).expanduser().read_text())
        self.dir = Path(raw["dir"]).expanduser()
        self.bot_token_file = Path(raw["bot_token_file"]).expanduser()
        self.app_token_file = Path(raw["app_token_file"]).expanduser()
        self.channels: dict[str, dict] = raw["channels"]
        self.users: dict[str, dict] = raw.get("users", {})
        self.file_roots = [Path(p).expanduser().resolve() for p in raw.get("file_roots", [])]
        self.forbid_chars: str = raw.get("forbid_chars", "")
        self.alert_command: list[str] = raw.get("alert_command", [])
        self.alert_after: int = raw.get("alert_after_seconds", 300)
        for d in ("inbox", "outbox", "sent", "failed", "files"):
            (self.dir / d).mkdir(parents=True, exist_ok=True)


def write_json(path: Path, data: dict) -> None:
    """Atomic publish: readers only ever see a complete file."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    tmp.rename(path)


def done_ids(cfg: Config) -> set[str]:
    try:
        return set((cfg.dir / "done").read_text().split())
    except FileNotFoundError:
        return set()


def mark_done(cfg: Config, event_id: str) -> None:
    if event_id not in done_ids(cfg):
        with open(cfg.dir / "done", "a") as fh:
            fh.write(event_id + "\n")


def pending(cfg: Config) -> list[Path]:
    """Inbox events not yet in the done ledger, oldest first."""
    done = done_ids(cfg)
    files = [f for f in (cfg.dir / "inbox").glob("*.json") if f.stem not in done]
    return sorted(files, key=sent_at)


def sent_at(f: Path) -> float:
    """When a message was sent, from its id. Not mtime: catch-up can deliver out of order."""
    m = re.match(r"evt_(\d+)_(\d+)$", f.stem)
    return float(f"{m[1]}.{m[2]}") if m else f.stat().st_mtime


def try_ear_lock(cfg: Config, mode: int = fcntl.LOCK_EX):
    """Take the ear's singleton lock, or return None if an ear is already listening.

    flock rather than a lock directory: the kernel drops it however the process dies
    (SIGKILL, reboot, harness restart), so a dead ear can never leave a stale lock that
    makes the next arm look successful while nothing is listening.
    """
    fh = open(cfg.dir / ".ear.lock", "a")
    try:
        fcntl.flock(fh, mode | fcntl.LOCK_NB)
        return fh
    except OSError:
        fh.close()
        return None


def ear_armed(cfg: Config) -> bool:
    # Shared, so two probes at once do not mistake each other for an ear.
    fh = try_ear_lock(cfg, fcntl.LOCK_SH)
    if fh is None:
        return True
    fh.close()
    return False


def text_problem(cfg: Config, text: str) -> str | None:
    if SECRET_RE.search(text):
        return "text looks like it contains a credential"
    bad = sorted({c for c in text if c in cfg.forbid_chars})
    if bad:
        return "text contains forbidden characters: " + " ".join(f"U+{ord(c):04X}" for c in bad)
    return None
