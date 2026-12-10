"""Retention cleanup for agy conversation DBs (local patch, not upstream).

agy keeps one SQLite file per conversation under
``<workdir>/.agy-pool/<acct>/home/.gemini/antigravity-cli/conversations/``
and never prunes them (0.5-1 GB/day on a busy box). This module deletes
``*.db`` files (plus their ``-wal``/``-shm``/``-journal`` siblings) that have
not been touched for N days.

Env:
  ANTIGRAVITY_CONVERSATION_RETENTION_DAYS    default 14; 0 or negative disables
  ANTIGRAVITY_CONVERSATION_RETENTION_DRYRUN  1/true/yes: log only, delete nothing
  ANTIGRAVITY_CONVERSATION_RETENTION_DELAY   seconds before the first run (default 60)

Safety: only regular files directly inside a pool account's ``conversations``
dir are ever considered; the dir must resolve inside ``<workdir>/.agy-pool``.
A conversation is skipped if the db or any sibling was modified within the
window, or if any process has any of them open (scan of /proc/*/fd; if /proc
cannot be scanned the run is aborted rather than guessing).
"""
from __future__ import annotations

import logging
import os
import stat
import threading
import time
from pathlib import Path

log = logging.getLogger("agy-shim.retention")

DEFAULT_DAYS = 14
DEFAULT_DELAY = 60.0
INTERVAL = 24 * 3600.0
SIBLING_SUFFIXES = ("-wal", "-shm", "-journal")
# Same layout client._account_dirs()/process.setup_isolated_home() create.
POOL_SUBDIR = ".agy-pool"
CONV_RELPATH = Path("home") / ".gemini" / "antigravity-cli" / "conversations"


def retention_days() -> int:
    raw = os.getenv("ANTIGRAVITY_CONVERSATION_RETENTION_DAYS")
    if raw is None or not raw.strip():
        return DEFAULT_DAYS
    try:
        return int(float(raw.strip()))
    except ValueError:
        log.warning("invalid ANTIGRAVITY_CONVERSATION_RETENTION_DAYS=%r, using %d", raw, DEFAULT_DAYS)
        return DEFAULT_DAYS


def dry_run() -> bool:
    return os.getenv("ANTIGRAVITY_CONVERSATION_RETENTION_DRYRUN", "").strip().lower() in ("1", "true", "yes", "on")


def conversation_dirs(workdir: Path | str) -> list[tuple[str, Path]]:
    """[(account name, real conversations dir)] for each pool account that has one."""
    root = Path(workdir) / POOL_SUBDIR
    if not root.is_dir() or root.is_symlink():
        return []
    root_real = root.resolve()
    out: list[tuple[str, Path]] = []
    for acct in sorted(root.iterdir()):
        if acct.is_symlink() or not acct.is_dir():
            continue
        conv = acct / CONV_RELPATH
        if not conv.is_dir():
            continue
        real = conv.resolve()
        try:
            real.relative_to(root_real)
        except ValueError:
            log.warning("retention: %s resolves outside the pool, skipped", conv)
            continue
        out.append((acct.name, real))
    return out


def open_paths(prefixes: list[Path]) -> set[str] | None:
    """Paths under any of *prefixes* currently open by any process; None if /proc is unusable."""
    proc = Path("/proc")
    if not (proc / "self" / "fd").is_dir():
        return None
    pre = tuple(str(p) + os.sep for p in prefixes)
    found: set[str] = set()
    for pid_dir in proc.iterdir():
        if not pid_dir.name.isdigit():
            continue
        fd_dir = pid_dir / "fd"
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue  # process gone, or not ours (cannot hold our files open as another user anyway)
        for fd in fds:
            try:
                target = os.readlink(fd_dir / fd)
            except OSError:
                continue
            if target.endswith(" (deleted)"):
                target = target[: -len(" (deleted)")]
            if target.startswith(pre):
                found.add(target)
    return found


def _lstat(p: Path):
    try:
        return os.lstat(p)
    except OSError:
        return None


def run_once(workdir: Path | str, days: int | None = None, dry: bool | None = None,
             now: float | None = None) -> dict:
    """One cleanup pass. Returns {'enabled', 'dry_run', 'files', 'conversations', 'bytes', 'accounts', ...}."""
    days = retention_days() if days is None else days
    dry = dry_run() if dry is None else dry
    result = {"enabled": days > 0, "dry_run": dry, "days": days, "files": 0, "conversations": 0,
              "bytes": 0, "skipped_recent": 0, "skipped_open": 0, "accounts": {}}
    if days <= 0:
        log.info("conversation retention disabled (days=%s)", days)
        return result
    now = time.time() if now is None else now
    cutoff = now - days * 86400.0
    dirs = conversation_dirs(workdir)
    opened = open_paths([d for _, d in dirs])
    if opened is None:
        log.warning("conversation retention: cannot scan /proc for open files, run aborted")
        result["aborted"] = True
        return result
    for acct, conv in dirs:
        acc = result["accounts"].setdefault(acct, {"conversations": 0, "files": 0, "bytes": 0})
        try:
            names = sorted(os.listdir(conv))
        except OSError as exc:
            log.warning("retention: cannot list %s: %s", conv, exc)
            continue
        for name in names:
            if not name.endswith(".db") or name == ".db":
                continue
            db = conv / name
            st = _lstat(db)
            if st is None or not stat.S_ISREG(st.st_mode):
                continue
            group = [(db, st)]
            for suf in SIBLING_SUFFIXES:
                sp = conv / (name + suf)
                sst = _lstat(sp)
                if sst is not None and stat.S_ISREG(sst.st_mode):
                    group.append((sp, sst))
            if max(s.st_mtime for _, s in group) >= cutoff:
                result["skipped_recent"] += 1
                continue
            if any(str(p) in opened for p, _ in group):
                result["skipped_open"] += 1
                continue
            freed = files = 0
            # siblings first, db last; re-check mtime right before each unlink
            for p, _s in reversed(group):
                if p.parent != conv:  # belt and braces: never leave the conversations dir
                    continue
                cur = _lstat(p)
                if cur is None or not stat.S_ISREG(cur.st_mode):
                    continue
                if cur.st_mtime >= cutoff:
                    break  # became active meanwhile; stop and keep the rest
                if not dry:
                    try:
                        os.unlink(p)
                    except OSError as exc:
                        log.warning("retention: unlink %s failed: %s", p, exc)
                        continue
                files += 1
                freed += cur.st_size
            if files:
                acc["conversations"] += 1
                acc["files"] += files
                acc["bytes"] += freed
    for st in result["accounts"].values():
        result["conversations"] += st["conversations"]
        result["files"] += st["files"]
        result["bytes"] += st["bytes"]
    per = ", ".join(f"{a}={s['conversations']} convs/{s['files']} files/{s['bytes']} bytes"
                    for a, s in result["accounts"].items())
    log.info("conversation retention %s: days=%d conversations=%d files=%d bytes=%d (%.2f GiB) "
             "skipped_recent=%d skipped_open=%d per_account: %s",
             "DRY-RUN (nothing deleted)" if dry else "done", days, result["conversations"],
             result["files"], result["bytes"], result["bytes"] / 2**30,
             result["skipped_recent"], result["skipped_open"], per or "-")
    return result


def _loop(workdir: Path, delay: float, interval: float) -> None:
    time.sleep(delay)
    while True:
        try:
            run_once(workdir)
        except Exception:  # noqa: BLE001 - never let cleanup kill the thread
            log.exception("conversation retention run failed")
        time.sleep(interval)


def start_background(workdir: Path | str, delay: float | None = None,
                     interval: float = INTERVAL) -> threading.Thread | None:
    """Start the daemon cleanup thread (first run after *delay* s, then every 24 h)."""
    if retention_days() <= 0:
        log.info("conversation retention disabled (ANTIGRAVITY_CONVERSATION_RETENTION_DAYS<=0)")
        return None
    if delay is None:
        try:
            delay = float(os.getenv("ANTIGRAVITY_CONVERSATION_RETENTION_DELAY", DEFAULT_DELAY))
        except ValueError:
            delay = DEFAULT_DELAY
    t = threading.Thread(target=_loop, args=(Path(workdir), delay, interval),
                         name="agy-conversation-retention", daemon=True)
    t.start()
    log.info("conversation retention scheduled: days=%d dry_run=%s first run in %.0fs then every %.0fh",
             retention_days(), dry_run(), delay, interval / 3600)
    return t
