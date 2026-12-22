"""Background runner (started by termux/run.sh):
- web UI thread on 127.0.0.1:8765 (restarts itself if it ever dies)
- light sync every 30 min (new messages only) + warm-up at 09:35 / 15:35 Cairo.
  Scheduled channel sync stops by 09:55 / 15:55 and does not start during
  Muse's 10:00 / 16:00 digest window, so account 17 is never used concurrently.
- queued jobs (full photos, website upload) are picked up within a minute even if the UI could not start them
- one instance only (python file lock - no dependency on the `flock` command, which Termux does not ship by default)
The wait is recomputed after every wake (old bug: a stale wait skipped the pull)."""
import asyncio, fcntl, sys, threading, time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from app.core import DB_PATH

TZ = ZoneInfo("Africa/Cairo"); SLOTS = [(10, 0), (16, 0)]; SYNC_EVERY = 30 * 60
WARM = [(9, 35), (15, 35)]          # finish/defer before Muse digest
WARM_WINDOW = timedelta(minutes=20)
DIGEST_GUARD_BEFORE = timedelta(minutes=5)
DIGEST_GUARD_AFTER = timedelta(minutes=15)

def next_slot(now=None):
    now = now or datetime.now(TZ)
    for h, m in SLOTS:
        t = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if t > now: return t
    return (now + timedelta(days=1)).replace(hour=SLOTS[0][0], minute=0, second=0, microsecond=0)

def _warm_points(now):
    return [now.replace(hour=h, minute=m, second=0, microsecond=0) for h, m in WARM]

def warm_due(now, last_sync):
    """Warm-up at 09:35/15:35, only until five minutes before the digest."""
    if digest_guard_until(now): return False
    for w in _warm_points(now):
        if w <= now < w + WARM_WINDOW and (last_sync is None or last_sync < w - timedelta(minutes=8)): return True
    return False

def digest_guard_until(now=None):
    """End of the no-scheduled-sync window around 10:00/16:00, or None."""
    now = now or datetime.now(TZ)
    for day_off in (-1, 0, 1):
        day = (now + timedelta(days=day_off)).date()
        for h, m in SLOTS:
            slot = datetime(day.year, day.month, day.day, h, m, tzinfo=TZ)
            if slot - DIGEST_GUARD_BEFORE <= now < slot + DIGEST_GUARD_AFTER:
                return slot + DIGEST_GUARD_AFTER
    return None

def sync_deadline(now=None):
    """Hard stop for a scheduled sync: five minutes before next digest."""
    now = now or datetime.now(TZ)
    slot = next_slot(now)
    deadline = slot - DIGEST_GUARD_BEFORE
    return deadline if deadline > now else None

def seconds_until_next(now=None, last_sync=None):
    now = now or datetime.now(TZ)
    guard = digest_guard_until(now)
    if guard: return max(0, (guard - now).total_seconds())
    if last_sync is None or warm_due(now, last_sync): return 0
    wait = SYNC_EVERY - (now - last_sync).total_seconds()
    ahead = [w for w in _warm_points(now) if w > now] or [min(_warm_points(now)) + timedelta(days=1)]
    wait = min(wait, (min(ahead) - now).total_seconds())
    return max(0, wait)

def acquire_lock(db_path=DB_PATH):
    """Returns the open lock file (keep a reference!) or None when another scheduler already runs."""
    p = Path(db_path).parent / "run.lock"; p.parent.mkdir(parents=True, exist_ok=True)
    f = open(p, "w")
    try: fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError: f.close(); return None
    return f

def _ui_forever():
    from app.ui import serve
    while True:
        try: serve()
        except Exception as e: print("ui crashed", type(e).__name__, "- restarting", flush=True)
        time.sleep(5)

def _net_jobs_forever():
    """AI prep + website upload run on their own thread every 15 s: they never wait for a channel scan."""
    from app.sync import run_net_jobs
    while True:
        try: asyncio.run(run_net_jobs(DB_PATH))
        except Exception as e: print("net jobs failed", type(e).__name__, str(e)[:120], flush=True)
        time.sleep(15)

def _pending_jobs(db_path):
    try:
        from app.core import db
        c = db(db_path)
        try: return c.execute("SELECT count(*) FROM jobs WHERE status IN ('pending','failed')").fetchone()[0]
        finally: c.close()
    except Exception: return 0

def main():
    lock = acquire_lock()
    if lock is None:
        print("already running", flush=True); sys.exit(99)
    # Repair a kill mid-update and apply a staged DB restore BEFORE any
    # worker or the UI opens the database. After the lock, so a second
    # wake-up process can never restore under the running instance.
    try:
        from app.updater import recover_interrupted
        for action in recover_interrupted():
            print("update recovery:", action, flush=True)
    except Exception as e:
        print("update recovery failed", type(e).__name__, flush=True)
    try:
        from app.reliability import apply_pending_restore
        restored = apply_pending_restore(DB_PATH)
        if restored is not None:
            print("pending restore:", restored, flush=True)
    except Exception as e:
        print("pending restore failed", type(e).__name__, flush=True)
    from app.sync import sync_once
    threading.Thread(target=_ui_forever, daemon=True).start()
    threading.Thread(target=_net_jobs_forever, daemon=True).start()
    last = None
    while True:
        wait = seconds_until_next(last_sync=last)
        if wait > 0:
            # wake often: queued downloads/uploads must not wait for the next sync
            if _pending_jobs(DB_PATH):
                try: asyncio.run(sync_once(db_path=DB_PATH, jobs_only=True))
                except Exception as e: print("jobs failed", type(e).__name__, flush=True)
            time.sleep(min(wait, 60)); continue  # wake, recompute from scratch
        ok = False; delay = 300
        try:
            import subprocess
            subprocess.run(["termux-wake-lock"], capture_output=True, timeout=5)
        except Exception:
            pass
        try:
            res = asyncio.run(sync_once(db_path=DB_PATH, deadline=sync_deadline()))
            ok = not (isinstance(res, dict) and (res.get("skipped") or res.get("failed") or res.get("truncated") or res.get("deferred")))
            if isinstance(res, dict) and (res.get("failed") or res.get("truncated")):
                delay = 600
        except Exception as e:
            # Includes not-logged-in: UI stays up, scheduler survives and
            # retries with backoff instead of collapsing before login.
            print("sync failed", type(e).__name__, str(e)[:160], flush=True)
            delay = 900 if "مسجلة دخول" in str(e) else 300
        finally:
            try:
                import subprocess
                subprocess.run(["termux-wake-unlock"], capture_output=True, timeout=5)
            except Exception:
                pass
        last = datetime.now(TZ) if ok else datetime.now(TZ) - timedelta(seconds=SYNC_EVERY - delay)

if __name__ == "__main__":
    main()
