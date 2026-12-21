"""Single background Telegram sync process. acct17 only, read-only.

The UI never imports Telethon. This module is the only place that opens the
Telegram session (plus one-time login), guarded by a file lock so scheduled
and manual syncs can never run concurrently on the same session.
"""
import asyncio, fcntl, json, os, re, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from app.core import DB_PATH, db, ingest, channel_section, cleanup, cleanup_full, rehash_all, get_setting, set_setting, dhash_image, set_sync_progress, retention_days, clear_sync_cancel, sync_cancel_requested, normalize_thumb, thumb_dimensions, THUMB_TARGET_PX, THUMB_MIN_CLEAR_PX, is_original_photo
from app.telegram_reader import PREVIEW_FOLDERS, folder_channels, dialog_scan, group_messages, tiny_thumb, tiny_thumb_options, tiny_thumb_cost, MAX_TINY_THUMB_BYTES
from app.core import men_kids, burn_group_reason, exclusion_reason
from app.reliability import (ensure_reliability_schema, claim_job, complete_job, fail_job,
                             due_jobs, record_channel_success, record_channel_failure,
                             failed_channel_ids, backup_database)
MENKIDS_CHANNELS = ("FOOT WEAR PRADA MEN & KIDS", "JESSY kids&mens", "QUEEN KIDS&MEN")
MAX_MESSAGES_PER_CHANNEL = 5000
MAX_DISCOUNT_THUMBS = 12
def label_discount_photo(src, out, size_text, price_egp):
    """Write available size + final selling price exactly as entered."""
    from PIL import Image, ImageDraw, ImageFont
    img = Image.open(src).convert("RGB"); draw = ImageDraw.Draw(img)
    price = str(int(price_egp)) if float(price_egp).is_integer() else str(price_egp)
    label = f"{size_text}  |  {price} EGP" if size_text else f"{price} EGP"
    try: font = ImageFont.truetype(str(Path(__file__).resolve().parent.parent/"assets"/"font.ttf"), max(28, img.width // 18))
    except Exception: font = ImageFont.load_default()
    bbox = draw.textbbox((0, 0), label, font=font)
    w, h = bbox[2] - bbox[0] + 24, bbox[3] - bbox[1] + 16
    draw.rectangle([10, 10, 10 + w, 10 + h], fill=(200, 0, 0))
    draw.text((22, 18), label, fill=(255, 255, 255), font=font)
    img.save(out, quality=90); return out


def _thumb_resize(path, max_px=THUMB_TARGET_PX):
    return normalize_thumb(path, max_px)

def _thumb_msg_id(path):
    """Photo message id encoded in a thumbs/{channel}_{msg}.jpg name."""
    m = re.search(r"_(\d+)\.jpg$", str(path or ""))
    return int(m.group(1)) if m else None

def _thumb_dim(path):
    dims = thumb_dimensions(path)
    return max(dims) if dims else 0

def _valid_thumb(path, allow_shrink=False):
    """A stored thumb is valid only as a clear <=200px image.

    Fresh downloads arrive as Telegram's capped ~320px 'm' sample
    (Telegram has no 200px size) and are shrunk locally to 200px.
    An existing stripped ~40px preview is blurry, so it is invalid
    and gets repaired; a ~100px 's' sample is accepted when that is
    the largest sample Telegram has (never upscaled). Oversized or
    corrupt results are rejected, never accepted as-is."""
    try:
        path = Path(path)
        if not path.exists() or path.stat().st_size <= 0:
            return False
        if path.stat().st_size > MAX_TINY_THUMB_BYTES and not allow_shrink:
            return False
        if not normalize_thumb(path):
            return False
        return THUMB_MIN_CLEAR_PX <= _thumb_dim(path) <= THUMB_TARGET_PX
    except Exception:
        return False

def _shrink_existing_thumbs(thumbs):
    """Local-only: shrink every stored thumb over 200px (no network)."""
    try:
        for f in thumbs.glob("*.jpg"):
            if f.stat().st_size > 6000:
                normalize_thumb(f)
    except Exception: pass

def _overlap_min_id(conn, cid, last, posts):
    """Start of the last N stored POSTS of a channel (their photo messages come before the caption id),
    so a post split between two syncs (photos first, caption later) is re-read whole and joined."""
    rows = conn.execute("SELECT id,msg_id FROM items WHERE channel_id=? ORDER BY msg_id DESC LIMIT ?", (cid, posts)).fetchall()
    if not rows: return max(0, (last or 0) - 40)
    ids = [r["msg_id"] for r in rows]
    for r in rows:
        ids += [x[0] for x in conn.execute("SELECT msg_id FROM photos WHERE item_id=?", (r["id"],))]
    return max(0, min(ids) - 1)

class SyncCancelled(Exception):
    """User pressed stop; unwind without marking the sync done."""
class SyncDeferred(Exception):
    """Digest guard reached; keep arrived data and resume later."""

async def _download_thumb(client, msg, dest, force=False):
    """Download one clear cover sample and store it at <=200px.

    Telegram has no 200px size, so this asks only for its capped
    'm' (~320px) sample — or 's' (~100px) when that is all there
    is — never the blurry stripped preview and never x/y/full
    (that burned ~2GB). The result is shrunk locally to 200px.
    force=True re-downloads over an existing smaller thumb (the
    one-time 200px upgrade) via a temp file, so a failure keeps
    the old picture instead of blanking the card."""
    dest = Path(dest)
    if not force and _valid_thumb(dest, allow_shrink=True):
        return str(dest)
    options = tiny_thumb_options(msg)
    if not options: return None
    if force and _valid_thumb(dest, allow_shrink=True) \
            and _sample_dim(msg) <= _thumb_dim(dest):
        return str(dest)  # Telegram has nothing clearer; save the data
    tmp = dest.with_name(dest.stem + ".tmp.jpg")
    for attempt in range(3):
        size = options[min(attempt, len(options) - 1)]
        try:
            await client.download_media(msg, file=str(tmp), thumb=size)
            if _valid_thumb(tmp):
                tmp.replace(dest)
                return str(dest)
            try: tmp.unlink(missing_ok=True)
            except Exception: pass
        except asyncio.CancelledError:
            try: tmp.unlink(missing_ok=True)
            except Exception: pass
            raise
        except Exception:
            try: tmp.unlink(missing_ok=True)
            except Exception: pass
        if attempt < 2:
            await asyncio.sleep(0.35 * (attempt + 1))
    return None

def _sample_dim(msg):
    size = tiny_thumb(msg)
    if size is None: return 0
    if isinstance(size, str): return 320 if size == "m" else 100
    return max(int(getattr(size, "w", 0) or 0), int(getattr(size, "h", 0) or 0))

async def _download_cover(client, msgs, cid, thumbs, force=False):
    """One cover thumb per model: album photos whose sample can
    reach 200px go first, the rest are fallbacks only. Never every
    album photo, never a larger-than-'m' size."""
    cand = [m for m in msgs if getattr(m, "photo", None)]
    cand.sort(key=lambda m: 0 if _sample_dim(m) >= THUMB_TARGET_PX else 1)
    for msg in cand:
        path = await _download_thumb(client, msg, thumbs / f"{cid}_{msg.id}.jpg",
                                     force=force)
        if path and (not force or _thumb_dim(path) >= THUMB_TARGET_PX
                     or msg is cand[-1]):
            return path, msg.id
    return None, None

REPAIR_MAX_ITEMS = 600          # per sync, across ALL channels
REPAIR_MAX_BYTES = 12_000_000   # ~320px-sample budget per sync (~600 covers)
REPAIR_BACKOFF_MIN = (0, 0, 15, 60, 180, 360)  # by consecutive failures

def _repair_due(row, now, bypass):
    if bypass or not row["thumb_tried_at"]:
        return True
    try:
        tried = datetime.fromisoformat(str(row["thumb_tried_at"]).replace("Z", "+00:00"))
    except Exception:
        return True
    attempts = int(row["thumb_attempts"] or 0)
    delay = REPAIR_BACKOFF_MIN[min(attempts, len(REPAIR_BACKOFF_MIN) - 1)]
    return now >= tried + timedelta(minutes=delay)

def _fair_repair_queue(missing, cap=REPAIR_MAX_ITEMS):
    """Round-robin across channels so the first channels in the list can
    never starve the rest (the old per-channel repair stopped at a
    global cap, so later channels stayed blank sync after sync)."""
    by_channel = {}
    for r in missing:
        by_channel.setdefault(r["channel_id"], []).append(r)
    for rows in by_channel.values():
        rows.sort(key=lambda r: (str(r["posted_at"] or ""), r["id"]), reverse=True)
    # Channels whose models waited longest go first.
    order = sorted(by_channel, key=lambda cid: min(str(r["thumb_tried_at"] or "") for r in by_channel[cid]))
    queue = []
    while len(queue) < cap and any(by_channel.values()):
        for cid in order:
            if by_channel[cid] and len(queue) < cap:
                queue.append(by_channel[cid].pop(0))
    return queue

async def _repair_missing_thumbs(client, conn, entities, thumbs, cutoff,
                                 explicit_days, attempted_item_ids,
                                 check_stop, prog=None):
    """Repair every missing cover thumb in the window, all channels.

    Runs at the end of EVERY sync (automatic, manual-all and manual-
    selected alike) so no channel ever needs a manual update just for
    its pictures. Local files are adopted first with zero network;
    only then are tiny samples fetched, fairly across channels, under
    a per-sync item/byte budget. Whatever does not fit stays queued
    for the next sync — oldest-waiting channels first."""
    stats = {"thumb_repaired": 0, "thumb_local": 0, "thumb_deferred": 0,
             "thumb_missing": 0}
    now = datetime.now(timezone.utc)
    # First run of the fixed sampler: ignore old backoff marks once, so
    # models that failed only because 's' did not exist heal at once.
    upgrade200 = not get_setting(conn, "thumb_200_v1")
    bypass = explicit_days or upgrade200 or not get_setting(conn, "thumb_repair_v3")
    rows = conn.execute(
        "SELECT i.id,i.channel_id,i.msg_id,i.grouped_id,i.photo_count,i.thumb,"
        "i.thumb_attempts,i.thumb_tried_at,i.posted_at FROM items i "
        "WHERE i.posted_at>=? AND i.status!='ignored' AND (i.photo_count>0 "
        "OR i.grouped_id IS NOT NULL OR EXISTS(SELECT 1 FROM photos p WHERE p.item_id=i.id)) "
        "ORDER BY i.posted_at DESC,i.id DESC", (cutoff.isoformat(),)).fetchall()
    photos_by_item = {}
    for pr in conn.execute("SELECT item_id,msg_id,thumb FROM photos ORDER BY item_id,msg_id"):
        photos_by_item.setdefault(pr["item_id"], []).append(pr)
    missing = []
    for r in rows:
        # Do not skip models attempted during ingest: repair can
        # reconstruct split albums and try alternate capped samples.
        # This is the R6405 pattern (3 photos, blank cover).
        photo_rows = photos_by_item.get(r["id"], [])
        # Adopt any valid tiny file already on the phone: the item row,
        # a photos row, or the conventional filename. No network.
        local = None
        paths = [r["thumb"]] + [p["thumb"] for p in photo_rows] + \
            [str(thumbs / f"{r['channel_id']}_{p['msg_id']}.jpg") for p in photo_rows] + \
            [str(thumbs / f"{r['channel_id']}_{r['msg_id']}.jpg")]
        for path in paths:
            if path and _valid_thumb(path, allow_shrink=True):
                local = str(path); break
        if local and not (upgrade200 and _thumb_dim(local) < THUMB_TARGET_PX):
            if r["thumb"] != local:
                conn.execute("UPDATE items SET thumb=?,photo_hash=?,thumb_attempts=0 WHERE id=?",
                             (local, dhash_image(local), r["id"]))
                stats["thumb_local"] += 1
            continue
        if _repair_due(r, now, bypass):
            d = dict(r); d["photo_msg_ids"] = [p["msg_id"] for p in photo_rows]
            d["existing_thumb"] = local  # keep showing it if upgrade fails
            missing.append(d)
    conn.commit()
    stats["thumb_missing"] = len(missing)
    queue = _fair_repair_queue(missing)
    stats["thumb_deferred"] += len(missing) - len(queue)
    if prog:
        prog(phase="بيصلح الصور الناقصة", current=f"{len(queue)} موديل")
    by_channel = {}
    for r in queue:
        by_channel.setdefault(r["channel_id"], []).append(r)
    spent = 0
    budget_lock = asyncio.Lock()
    for cid, items in by_channel.items():
        check_stop()
        ent = entities.get(cid)
        if ent is None:
            try:
                ent = await asyncio.wait_for(client.get_entity(cid), 60)
            except Exception:
                ent = None
        if ent is None:
            now_iso = datetime.now(timezone.utc).isoformat()
            for r in items:
                conn.execute("UPDATE items SET thumb=?,thumb_attempts=COALESCE(thumb_attempts,0)+1,thumb_tried_at=? WHERE id=?",
                             (r.get("existing_thumb"), now_iso, r["id"]))
            conn.commit(); continue
        msg_by_id = {}
        async def fetch(ids):
            ids = [i for i in dict.fromkeys(ids) if i not in msg_by_id]
            for i in range(0, len(ids), 100):
                check_stop()
                try:
                    got = await client.get_messages(ent, ids=ids[i:i + 100])
                except Exception:
                    got = None
                if got is None:
                    continue
                if not isinstance(got, (list, tuple)):
                    got = [got]
                for gm in got:
                    if gm is not None and getattr(gm, "id", None) is not None:
                        msg_by_id[gm.id] = gm
        await fetch([pmid for r in items for pmid in (r["photo_msg_ids"] or [r["msg_id"]])])
        # Albums ingested before photo rows existed (or split by a sync
        # window) may have no usable candidate: reconstruct the album
        # from its grouped_id neighbours instead of failing forever on
        # the caption message, which has no photo of its own.
        need_hood = []
        for r in items:
            cand = [msg_by_id[i] for i in (r["photo_msg_ids"] or [r["msg_id"]]) if i in msg_by_id]
            usable = [m for m in cand if getattr(m, "photo", None) and tiny_thumb(m) is not None]
            if not usable and r["grouped_id"] is not None:
                need_hood.append(r)
        if need_hood:
            await fetch([mid for r in need_hood
                         for mid in range(r["msg_id"] - 15, r["msg_id"] + 16)])
        sem = asyncio.Semaphore(3)
        results = {}
        async def repair_one(r):
            nonlocal spent
            cand_ids = list(r["photo_msg_ids"] or [r["msg_id"]])
            cand = [msg_by_id[i] for i in cand_ids if i in msg_by_id]
            if r["grouped_id"] is not None:
                hood = [m for m in msg_by_id.values()
                        if getattr(m, "grouped_id", None) == r["grouped_id"]
                        and getattr(m, "photo", None) and m.id not in cand_ids]
                cand += sorted(hood, key=lambda m: m.id)
            cand = [m for m in cand if getattr(m, "photo", None)]
            if not cand:
                results[r["id"]] = (None, None, False); return
            est = min((tiny_thumb_cost(tiny_thumb(m)) for m in cand
                       if tiny_thumb(m) is not None), default=None)
            if est is None:
                results[r["id"]] = (None, None, False); return
            async with budget_lock:
                if spent + est > REPAIR_MAX_BYTES:
                    results[r["id"]] = (None, None, True); return  # deferred, not failed
                spent += est
            async with sem:
                thumb, pmid = await _download_cover(client, cand, cid, thumbs, force=bool(r.get("existing_thumb")))
            results[r["id"]] = (thumb, pmid, False)
        tasks = [asyncio.ensure_future(repair_one(r)) for r in items]
        try:
            while not all(t.done() for t in tasks):
                check_stop()
                await asyncio.wait(tasks, timeout=0.25)
        except BaseException:
            for t in tasks: t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        now_iso = datetime.now(timezone.utc).isoformat()
        for r in items:
            thumb, pmid, deferred = results.get(r["id"], (None, None, False))
            if deferred:
                stats["thumb_deferred"] += 1
            elif thumb:
                stats["thumb_repaired"] += 1
                conn.execute("UPDATE items SET thumb=?,photo_hash=?,thumb_attempts=0,thumb_tried_at=? WHERE id=?",
                             (thumb, dhash_image(thumb), now_iso, r["id"]))
                conn.execute("INSERT INTO photos(item_id,msg_id,thumb,photo_hash) VALUES(?,?,?,?) "
                             "ON CONFLICT(item_id,msg_id) DO UPDATE SET thumb=excluded.thumb,photo_hash=excluded.photo_hash",
                             (r["id"], pmid, thumb, dhash_image(thumb)))
            else:
                conn.execute("UPDATE items SET thumb=?,thumb_attempts=COALESCE(thumb_attempts,0)+1,thumb_tried_at=? WHERE id=?",
                             (r.get("existing_thumb"), now_iso, r["id"]))
        conn.commit()
    set_setting(conn, "thumb_repair_v3", "1")
    if upgrade200 and not stats["thumb_deferred"]:
        # One full pass done: remaining <200 thumbs have no clearer
        # Telegram sample; do not re-download them every sync.
        set_setting(conn, "thumb_200_v1", "1")
    stats["thumb_missing"] = max(0, stats["thumb_missing"] - stats["thumb_repaired"])
    return stats

def _try_lock(path):
    f = open(path, "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB); return f
    except BlockingIOError:
        f.close(); return None

async def run_net_jobs(db_path=DB_PATH):
    """AI preparation + website upload. Internet only: no Telegram session, no channel scan, so it has its
    own lock and NEVER waits for a running sync (before, 'حالة الرفع' sat idle until a scan finished)."""
    lock_f = _try_lock(Path(db_path).parent / "jobs_net.lock")
    if lock_f is None: return {"net": "busy"}
    conn = db(db_path)
    try:
        if not conn.execute("SELECT 1 FROM jobs WHERE status IN ('pending','failed') AND kind IN (?,?) LIMIT 1", NET_KINDS).fetchone():
            return {"net": 0}
        await process_jobs(None, conn, db_path, kinds=NET_KINDS)
        try: cleanup_full(conn)
        except Exception: pass
        return {"net": "done"}
    finally:
        conn.close(); lock_f.close()

async def run_jobs_only(db_path=DB_PATH):
    """Fast path after 'خلصت' / approve: queued original-photo downloads (need Telegram), then AI/upload."""
    out = {}
    probe = db(db_path)
    try: has_dl = bool(probe.execute("SELECT 1 FROM jobs WHERE status IN ('pending','failed') AND kind IN ('download_full','download_thumbs') LIMIT 1").fetchone())
    finally: probe.close()
    if has_dl:
        lock_f = _try_lock(Path(db_path).parent / "sync.lock")
        if lock_f is not None:   # busy = a running sync downloads them itself between channels
            conn = db(db_path); client = None
            try:
                from app.tg_client import get_client
                client = get_client(); await client.connect()
                if not await client.is_user_authorized(): raise RuntimeError("جلسة تليجرام مش مسجلة دخول — سجل من الإعدادات")
                await process_jobs(client, conn, db_path, kinds=("download_thumbs", "download_full"))
                out["downloads"] = "done"
            finally:
                if client is not None:
                    try: await client.disconnect()
                    except Exception: pass
                conn.close(); lock_f.close()
    out.update(await run_net_jobs(db_path))
    return out

async def sync_once(db_path=DB_PATH, days=None, channel_ids=None, jobs_only=False, deadline=None):
    from app.tg_client import get_client
    if jobs_only: return await run_jobs_only(db_path)
    lock_path = Path(db_path).parent / "sync.lock"; lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_f = open(lock_path, "w")
    try:
        fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return {"skipped": "sync already running"}
    clear_sync_cancel(db_path)  # a stop pressed while idle must not kill this run
    conn = db(db_path)
    try: rehash_all(conn)  # one-time local upgrade of the image-search hashes
    except Exception: pass
    explicit_days = days is not None
    # Scheduled sync is a short digest-window pull (one day max), not a
    # retention-window refetch. Retention only controls local cleanup.
    days = min(365, max(1, int(days))) if explicit_days else 1
    # One-time regroup after the direction fix (DoraForBags price
    # shift): re-read the whole window for every channel once, so
    # already-wrong cards heal on the next ordinary update — the
    # user must not update channel by channel. Only cover thumbs of
    # models whose photos actually change are re-downloaded.
    regroup_all = not get_setting(conn, "grouping_v2")
    stats = {"channels": 0, "messages": 0, "new": 0, "failed": [], "truncated": [], "thumb_count": 0, "thumb_bytes": 0, "cap_messages_per_channel": MAX_MESSAGES_PER_CHANNEL, "window_days": days}
    started = datetime.now(timezone.utc).isoformat()
    def prog(phase="", done=0, total=0, current="", status="running", error=""):
        try: set_sync_progress(conn, status=status, phase=phase, done=done, total=total,
                               current=current, new=stats["new"], messages=stats["messages"],
                               error=error, started_at=started,
                               failed_channels=len(stats.get("failed") or [])+len(stats.get("truncated") or []),
                               thumb_count=stats.get("thumb_count",0), thumb_bytes=stats.get("thumb_bytes",0),
                               cap_messages_per_channel=MAX_MESSAGES_PER_CHANNEL, window_days=days)
        except Exception: pass
    def check_stop():
        if sync_cancel_requested(db_path): raise SyncCancelled()
        if deadline is not None:
            dl = deadline if getattr(deadline, "tzinfo", None) else deadline.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) >= dl.astimezone(timezone.utc): raise SyncDeferred()
    prog(phase="بيجهز القنوات")
    client = get_client()
    try:
        await client.connect(); check_stop()
        if not await client.is_user_authorized(): raise RuntimeError("جلسة تليجرام مش مسجلة دخول — سجل من الإعدادات")
        folders = await folder_channels(client, PREVIEW_FOLDERS); check_stop()
        tops = {}
        names, jard, entities = await dialog_scan(client, [c for v in folders.values() for c in v], tops=tops)
        chosen = {}
        for folder, ids in folders.items():
            for cid in ids:
                if cid in chosen and folder != "جرد": continue
                chosen[cid] = folder
        for cid in jard: chosen.setdefault(cid, "جرد")
        if channel_ids:
            wanted = {int(x) for x in channel_ids}
            chosen = {cid: folder for cid, folder in chosen.items() if cid in wanted}
        now_dt = datetime.now(timezone.utc)
        cutoff = now_dt - timedelta(days=days)
        thumbs = Path(db_path).parent / "thumbs"; thumbs.mkdir(parents=True, exist_ok=True); _shrink_existing_thumbs(thumbs)
        total_ch = len(chosen); prog(phase="بيسحب القنوات", total=total_ch)
        attempted_item_ids = set()
        # The user is waiting for these (after 'خلصت'): downloads/uploads BEFORE the long channel scan.
        await process_jobs(client, conn, db_path, kinds=("download_thumbs", "download_full"))
        for idx, (cid, folder) in enumerate(chosen.items()):
            check_stop()
            if idx and idx % 2 == 0 and conn.execute("SELECT 1 FROM jobs WHERE status IN ('pending','failed') AND kind='download_full' LIMIT 1").fetchone():
                await process_jobs(client, conn, db_path, kinds=("download_thumbs", "download_full"))
            prog(phase="بيسحب القنوات", done=idx, total=total_ch,
                 current=names.get(cid) or jard.get(cid) or "")
            try:
                ent = entities.get(cid) or await asyncio.wait_for(client.get_entity(cid), 60)
                name = names.get(cid) or jard.get(cid) or getattr(ent, "title", str(cid))
                # Men/kids channels are NOT skipped silently: their posts are
                # ingested as excluded with a visible reason (reviewable in
                # search), never selectable, and never in the digest.
                sec = channel_section(folder, name)
                row = conn.execute("SELECT last_msg_id,COALESCE(backfill_done,0) FROM channels WHERE id=?", (cid,)).fetchone()
                last = row[0] if row else 0
                # resume from the last updated model itself (old DBs may
                # have items but a zero last_msg_id -> would refetch 15d)
                last = max(last or 0, conn.execute(
                    "SELECT COALESCE(max(msg_id),0) FROM items WHERE channel_id=?", (cid,)).fetchone()[0])
                conn.execute("INSERT INTO channels(id,name,folder,kind,section) VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,folder=excluded.folder,kind=excluded.kind,section=excluded.section", (cid, name, folder, sec, sec)); conn.commit()
                # Data saver: the dialogs pass already tells the newest message id of every channel.
                # A channel with nothing new is NOT read again (the old code re-read ~80 messages of
                # every channel on every sync). Caption edits are still caught by a small re-read
                # (30 messages) of quiet channels every 6 hours.
                top = tops.get(cid, 0)
                has_news = not (last and top and top <= last)
                full_scope = explicit_days or regroup_all or bool(channel_ids) or not last
                if not has_news and not full_scope:
                    due = now_dt - timedelta(hours=12)
                    ref = get_setting(conn, f"refreshed_{cid}")
                    try: fresh = bool(ref) and datetime.fromisoformat(ref) > due
                    except Exception: fresh = False
                    if fresh:
                        stats["unchanged"] = stats.get("unchanged", 0) + 1
                        prog(phase="بيسحب القنوات", done=idx + 1, total=total_ch, current="")
                        continue
                try: base_posts = max(3, min(40, int(get_setting(conn, 'sync_overlap_posts', 10))))  # re-read the last N POSTS for grouping
                except Exception: base_posts = 10
                ctx_min = _overlap_min_id(conn, cid, last, base_posts if has_news else max(3, base_posts // 2))
                msgs = []; backfill_done = bool(row[1]) if row else False; reached_cutoff=False
                # Overlap context, always: a sync can stop mid-model
                # (photos arrived, caption not yet) or a manual window
                # can start mid-model. Without the messages just
                # before the edge, grouping sees a photoless caption
                # or orphan photos and can attach the WRONG model's
                # photos. Fetch 80 messages / 2h of context before
                # the edge for grouping only; models whose caption
                # is before the window are not ingested again.
                context_floor = cutoff - timedelta(hours=2)
                async for m in client.iter_messages(
                        ent, min_id=0 if explicit_days or regroup_all or not last else ctx_min):
                    check_stop()
                    if m.date and m.date < context_floor:
                        reached_cutoff=True; break
                    if m.date and m.date < cutoff:
                        reached_cutoff=True
                    msgs.append(m)
                    if len(msgs) >= MAX_MESSAGES_PER_CHANNEL: break
                else:
                    reached_cutoff=True
                stats["messages"] += len(msgs)
                _ginfo = {}
                _prior = get_setting(conn, f"dir_{cid}")
                _grouped = group_messages(list(reversed(msgs)), prior_direction=_prior, info=_ginfo, section=sec, channel_name=name)
                if _ginfo.get("gap_direction") and _ginfo.get("gap_n", 0) >= 15:
                    set_setting(conn, f"dir_{cid}", _ginfo["gap_direction"])  # learned habit of this channel
                # Excluded models are kept: ingest stores them ignored
                # with a visible reason instead of deleting silently.
                models = [m for m in _grouped
                          if m["text"]
                          and (m.get("caption_date") is None or m["caption_date"] >= cutoff)]
                # Fast path: cover thumbs download together (4 models at
                # a time) from messages already in hand. ONE cover per
                # model: if the first album photo has no tiny sample or
                # fails, the next album photo's tiny sample is tried —
                # never a larger size, never every album photo.
                msg_by_id = {m.id: m for m in msgs}
                want = {}
                for model in models:
                    if model.get("burn_alert") or burn_group_reason(model["text"],model["photo_count"],sec,name):
                        continue  # alert only: no thumb/photo download at all
                    if exclusion_reason(model["text"],folder,sec,name,model["photo_count"],channel_id=cid):
                        continue  # excluded: stored with reason, no thumb download
                    have = conn.execute("SELECT thumb FROM items WHERE channel_id=? AND msg_id=?",
                                        (cid, model["msg_id"])).fetchone()
                    # A valid file is not enough: it must be a photo of
                    # THIS model. A cover stolen from the next model by
                    # the old grouping (z1348/s2243) is re-downloaded.
                    if have and have[0] and _valid_thumb(have[0], allow_shrink=True) \
                            and _thumb_msg_id(have[0]) in model.get("photo_msg_ids", []):
                        continue
                    cand_ids = []
                    for pmid in [model.get("thumb_msg_id")] + list(model.get("photo_msg_ids", [])):
                        if pmid in msg_by_id and pmid not in cand_ids: cand_ids.append(pmid)
                    if cand_ids: want[model["msg_id"]] = [msg_by_id[i] for i in cand_ids]
                thumb_map = {}
                if want:
                    sem = asyncio.Semaphore(4)
                    async def _one(model_id, cand_msgs):
                        async with sem:
                            thumb_map[model_id] = await _download_cover(client, cand_msgs, cid, thumbs)
                    tasks=[asyncio.ensure_future(_one(k, v)) for k, v in want.items()]
                    try:
                        while not all(t.done() for t in tasks):
                            check_stop()
                            await asyncio.wait(tasks, timeout=0.25)
                    except BaseException:
                        for t in tasks: t.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                        raise
                for _path,_pmid in thumb_map.values():
                    if _path:
                        stats["thumb_count"] += 1
                        try: stats["thumb_bytes"] += Path(_path).stat().st_size
                        except Exception: pass
                attempted_ids = set(want)
                for _mi, model in enumerate(models):
                    check_stop()
                    if _mi and _mi % 25 == 0:
                        prog(phase="بيسحب القنوات", done=idx, total=total_ch, current=name)
                    thumb, thumb_pmid = thumb_map.get(model["msg_id"], (None, None))
                    folder_for_cat = "احذية" if sec.startswith("shoes") else folder
                    is_new = ingest(conn, cid, model["msg_id"], model["text"], folder_for_cat, model["photo_count"], model["grouped_id"], thumb, model["date"].isoformat() if model.get("date") else None, sec,
                                    grouping_warning=model.get("grouping_warning"),photo_reasons=model.get("photo_reasons"),duplicate_of=model.get("duplicate_of"),channel_name=name)
                    if is_new and not model.get("burn_alert"): stats["new"] += 1
                    item = conn.execute("SELECT id,status FROM items WHERE channel_id=? AND msg_id=?", (cid, model["msg_id"])).fetchone()
                    if item and (model.get("burn_alert") or item[1]=="alert"):
                        continue  # alert row only: no photo rows, no downloads
                    if item:
                        if model["msg_id"] in attempted_ids:
                            attempted_item_ids.add(item[0])
                            now_iso = datetime.now(timezone.utc).isoformat()
                            if thumb:
                                conn.execute("UPDATE items SET thumb_attempts=0,thumb_tried_at=? WHERE id=?", (now_iso, item[0]))
                            else:
                                conn.execute("UPDATE items SET thumb=NULL,thumb_attempts=COALESCE(thumb_attempts,0)+1,thumb_tried_at=? WHERE id=?", (now_iso, item[0]))
                        pmids = list(model.get("photo_msg_ids", []))
                        if pmids:
                            conn.execute("DELETE FROM photos WHERE item_id=? AND msg_id NOT IN (%s)"
                                         % ",".join("?" * len(pmids)), (item[0], *pmids))
                        else:
                            conn.execute("DELETE FROM photos WHERE item_id=?", (item[0],))
                        if not thumb:
                            cur = conn.execute("SELECT thumb FROM items WHERE id=?",
                                               (item[0],)).fetchone()
                            if cur and cur[0] and _thumb_msg_id(cur[0]) not in pmids:
                                conn.execute("UPDATE items SET thumb=NULL,photo_hash=NULL WHERE id=?",
                                             (item[0],))
                        if sec == "shoes_discounts":
                            for pmid in pmids[:MAX_DISCOUNT_THUMBS]:
                                if pmid in msg_by_id and not _valid_thumb(thumbs / f"{cid}_{pmid}.jpg", allow_shrink=True):
                                    await _download_thumb(client, msg_by_id[pmid], thumbs / f"{cid}_{pmid}.jpg")
                        for pmid in pmids:
                            tpath = thumb if pmid == thumb_pmid else None
                            if tpath is None and _valid_thumb(thumbs / f"{cid}_{pmid}.jpg", allow_shrink=True):
                                tpath = str(thumbs / f"{cid}_{pmid}.jpg")
                            ph = dhash_image(tpath) if tpath else None
                            conn.execute("INSERT INTO photos(item_id,msg_id,thumb,photo_hash) VALUES(?,?,?,?) ON CONFLICT(item_id,msg_id) DO UPDATE SET thumb=COALESCE(excluded.thumb,photos.thumb),photo_hash=COALESCE(excluded.photo_hash,photos.photo_hash)", (item[0], pmid, tpath, ph))
                        if thumb:
                            conn.execute("UPDATE items SET photo_hash=? WHERE id=?", (dhash_image(thumb), item[0]))
                        conn.commit()
                truncated=len(msgs)>=MAX_MESSAGES_PER_CHANNEL and not reached_cutoff
                if truncated:
                    stats["truncated"].append({"id":cid,"name":name,"messages":len(msgs)})
                    record_channel_failure(conn,cid,name,f"وصل حد {MAX_MESSAGES_PER_CHANNEL} رسالة قبل نهاية الفترة — تحديث جزئي ظاهر والقديم محفوظ")
                if msgs and not truncated:
                    conn.execute("UPDATE channels SET last_msg_id=max(last_msg_id,?) WHERE id=?", (max(m.id for m in msgs), cid))
                if reached_cutoff and len(msgs)<MAX_MESSAGES_PER_CHANNEL:
                    conn.execute("UPDATE channels SET backfill_done=1 WHERE id=?", (cid,))
                conn.commit()
                if not truncated:
                    set_setting(conn, f"refreshed_{cid}", now_dt.isoformat())
                    record_channel_success(conn,cid,name,len(msgs))
                stats["channels"] += 1
            except SyncCancelled:
                raise
            except Exception as e:
                _wait=getattr(e,"seconds",None)
                _err=f"{type(e).__name__}"+(f" — انتظر {_wait} ثانية" if _wait else "")
                stats["failed"].append({"id": cid, "error": _err})
                try: record_channel_failure(conn,cid,names.get(cid) or jard.get(cid) or str(cid),_err)
                except Exception:pass
            prog(phase="بيسحب القنوات", done=idx + 1, total=total_ch, current="")
        check_stop()
        # Global missing-thumb repair: every channel in the window,
        # every sync — never manual per-channel picture updates.
        stats.update(await _repair_missing_thumbs(
            client, conn, entities, thumbs, now_dt-timedelta(days=retention_days(conn)), explicit_days,
            attempted_item_ids, check_stop,
            prog=lambda phase="", current="": prog(phase=phase, done=total_ch,
                                                   total=total_ch, current=current)))
        check_stop()
        prog(phase="بينزل صور المختار", done=total_ch, total=total_ch)
        await process_jobs(client, conn, db_path, kinds=("download_thumbs", "download_full"))
        if not channel_ids:
            protected={int(x["id"]) for x in stats["failed"]+stats["truncated"]}
            if explicit_days:
                # Explicit all-channel update is the only route that may
                # change retention/cleanup window.
                set_setting(conn, "retention_days", days)
            stats["cleaned"] = cleanup(conn, retention_days(conn), protected_channel_ids=protected)
        try: stats["full_cleaned"] = cleanup_full(conn)
        except Exception: pass
        if regroup_all and not channel_ids and not stats["failed"]:
            set_setting(conn, "grouping_v2", "1")
        if stats["failed"] or stats["truncated"]:
            set_setting(conn, "last_partial_sync", datetime.now(timezone.utc).isoformat())
            prog(phase="خلص جزئيًا — في قنوات فشلت والقديم محفوظ", done=total_ch, total=total_ch,
                 status="done", error=f"فشلت {len(stats['failed'])+len(stats['truncated'])} قناة")
        else:
            set_setting(conn, "last_sync", datetime.now(timezone.utc).isoformat())
            prog(phase="خلص", done=total_ch, total=total_ch, status="done")
            try: backup_database(db_path)
            except Exception: pass
        return stats
    except SyncDeferred:
        stats["deferred"]=True
        prog(phase="اتأجل قبل دايجست Muse — اللي وصل اتحفظ وهيكمل بعدها", status="stopped")
        return stats
    except SyncCancelled:
        # Keep whatever fully arrived; do not stamp last_sync/retention
        # or run cleanup for a partial update.
        stats["stopped"]=True
        prog(phase="اتوقف", status="stopped")
        return stats
    except Exception as e:
        prog(phase="فشل", status="failed", error=type(e).__name__)
        raise
    finally:
        clear_sync_cancel(db_path)
        try: await client.disconnect()
        except Exception: pass
        conn.close(); lock_f.close()

def _latin_label(text):
    """Pillow cannot shape Arabic: keep digits/Latin/separators only for the text written on the photo."""
    from app.core import norm
    return re.sub(r"\s+", " ", re.sub(r"[^0-9A-Za-z\-:/ ,.*xX]", " ", norm(text or ""))).strip()

def _media_scan(paths):
    """Make copied photos appear in the phone gallery at once (needs the termux-api package)."""
    try:
        import subprocess
        subprocess.run(["termux-media-scan", *map(str, paths)], capture_output=True, timeout=30)
    except Exception:
        pass

def _chosen_msg_ids(pk):
    ids = set()
    try: ids |= {int(x) for x in json.loads(pk["chosen_photos"] or "[]")}
    except Exception: pass
    if pk["chosen_photo_msg_id"]: ids.add(int(pk["chosen_photo_msg_id"]))
    return ids

NET_KINDS = ("ai_upload", "upload_approved")   # need internet only, never the Telegram session

async def process_jobs(client, conn, db_path=DB_PATH, kinds=None):
    """Queued work for picked models:
    download_thumbs - small review thumbnails for every photo of website picks (no originals yet)
    download_full - originals after approval (exact approved photos) or discount chosen photos
    ai_upload     - AI prep for MANUAL review only (process_picks never uploads)
    upload_approved - upload only models the user approved (صح) in review"""
    for _round in range(10):  # download_full then ai_upload queued behind it
     ensure_reliability_schema(conn)
     rows = due_jobs(conn, kinds=kinds, limit=20)
     if not rows: break
     progressed = False
     for job in rows:
         if sync_cancel_requested(db_path): raise SyncCancelled()
         payload = {}
         evidence = ""
         try:
             payload = json.loads(job["payload"] or "{}")
             if job["kind"] == "ai_upload":
                 _mine = {int(x) for x in (payload.get("item_ids") or [])}
                 _waiting = False
                 for _dj in conn.execute(
                         "SELECT payload FROM jobs WHERE kind IN ('download_thumbs','download_full') "
                         "AND status IN ('pending','failed')"):
                     try: _theirs = {int(x) for x in (json.loads(_dj[0] or "{}").get("item_ids") or [])}
                     except Exception: _theirs = set()
                     if not _mine or not _theirs or (_mine & _theirs):
                         _waiting = True; break
                 if _waiting:
                     continue  # wait for this model's thumbnails/originals
             if job["kind"] in ("download_full", "download_thumbs") and client is None:
                 continue  # stays queued until a Telegram run
             if not claim_job(conn, job["id"]):
                 continue
             if job["kind"] == "download_thumbs":
                 item_ids = payload.get("item_ids", [])
                 if not item_ids: raise RuntimeError("مهمة مصغرات بلا موديلات")
                 got = 0; wanted_total = 0
                 thumbs_dir = Path(db_path).parent / "thumbs"; thumbs_dir.mkdir(parents=True, exist_ok=True)
                 for item_id in item_ids:
                     if sync_cancel_requested(db_path): raise SyncCancelled()
                     r = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
                     if not r: raise RuntimeError(f"الموديل {item_id} مش موجود")
                     ent = await client.get_entity(r["channel_id"])
                     photo_rows = list(conn.execute(
                         "SELECT * FROM photos WHERE item_id=? ORDER BY msg_id", (item_id,)))
                     if not photo_rows:
                         raise RuntimeError(f"الموديل {item_id} بلا صور مسجلة")
                     wanted_total += len(photo_rows)
                     for ph in photo_rows:
                         dest = thumbs_dir / f"{r['channel_id']}_{ph['msg_id']}.jpg"
                         path = ph["thumb"] if ph["thumb"] and _valid_thumb(ph["thumb"], allow_shrink=True) else None
                         if not path:
                             msg = await client.get_messages(ent, ids=ph["msg_id"])
                             path = await _download_thumb(client, msg, dest)
                         if path:
                             conn.execute("UPDATE photos SET thumb=? WHERE item_id=? AND msg_id=?",
                                          (path, item_id, ph["msg_id"]))
                             got += 1
                     first = conn.execute(
                         "SELECT thumb FROM photos WHERE item_id=? AND thumb IS NOT NULL ORDER BY msg_id LIMIT 1",
                         (item_id,)).fetchone()
                     if first:
                         conn.execute("UPDATE items SET thumb=? WHERE id=?", (first[0], item_id))
                     conn.commit()
                 if got < wanted_total:
                     raise RuntimeError(f"مصغرات ناقصة: نزل {got} من {wanted_total} — هيتعاد")
                 evidence = f"downloaded_thumbs={got}"
             elif job["kind"] == "download_full":
                 item_ids = payload.get("item_ids", [])
                 if not item_ids: raise RuntimeError("مهمة تنزيل بلا موديلات")
                 downloaded = 0
                 for item_id in item_ids:
                     if sync_cancel_requested(db_path): raise SyncCancelled()
                     r = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
                     if not r: raise RuntimeError(f"الموديل {item_id} مش موجود")
                     ent = await client.get_entity(r["channel_id"])
                     dest_dir = Path(db_path).parent / "full" / str(item_id); dest_dir.mkdir(parents=True, exist_ok=True)
                     photo_rows = list(conn.execute("SELECT * FROM photos WHERE item_id=? ORDER BY msg_id", (item_id,)))
                     if not photo_rows:
                         raise RuntimeError(f"الموديل {item_id} بلا صور مسجلة — التنزيل لم يتم")
                     pk = conn.execute("SELECT * FROM picks WHERE item_id=? AND target='facebook'", (item_id,)).fetchone()
                     chosen = _chosen_msg_ids(pk) if pk else set()
                     exact = {int(x) for x in (payload.get("photo_msg_ids") or [])}
                     if exact:
                         by_id = {ph["msg_id"]: ph for ph in photo_rows}
                         wanted = [by_id[int(m)] for m in payload["photo_msg_ids"] if int(m) in by_id]
                         if len(wanted) != len(exact):
                             raise RuntimeError("صورة معتمدة مش موجودة في بيانات الموديل — الرفع واقف")
                     else:
                         wanted = [ph for ph in photo_rows if not (chosen and ph["msg_id"] not in chosen)]
                     sem = asyncio.Semaphore(4)
                     async def _grab(ph):
                         dest = dest_dir / f"{ph['msg_id']}.jpg"
                         if is_original_photo(dest, ph["thumb"]): return
                         # Missing/corrupt/200px leftover: fetch again. No thumb= argument means
                         # Telethon downloads the largest/original channel photo.
                         dest.unlink(missing_ok=True)
                         async with sem:
                             msg = await client.get_messages(ent, ids=ph["msg_id"])
                             await client.download_media(msg, file=str(dest))
                     if sync_cancel_requested(db_path): raise SyncCancelled()
                     await asyncio.gather(*[_grab(ph) for ph in wanted])  # 4 photos at a time (was one by one)
                     for ph in wanted:
                         dest = dest_dir / f"{ph['msg_id']}.jpg"
                         if is_original_photo(dest, ph["thumb"]):
                             conn.execute("UPDATE photos SET full_path=? WHERE item_id=? AND msg_id=?", (str(dest), item_id, ph["msg_id"]))
                         else:
                             dest.unlink(missing_ok=True)
                             conn.execute("UPDATE photos SET full_path=NULL WHERE item_id=? AND msg_id=?", (item_id, ph["msg_id"]))
                     conn.commit()
                     downloaded += sum(1 for ph in wanted if is_original_photo(dest_dir / f"{ph['msg_id']}.jpg", ph["thumb"]))
                     if wanted and downloaded < len(wanted):
                         raise RuntimeError(f"صور أصلية ناقصة: نزل {downloaded} من {len(wanted)} — الرفع واقف ومش هيستبدل صورة بصورة")
                     # discount picks: copy to gallery, label size+final price if asked
                     if pk:
                         import shutil
                         gallery = Path.home() / "storage" / "dcim" / "Shoozy"
                         if not gallery.parent.exists(): gallery = Path(db_path).parent / "gallery"
                         gallery.mkdir(parents=True, exist_ok=True); copied = []
                         for ph in conn.execute("SELECT * FROM photos WHERE item_id=? ORDER BY msg_id", (item_id,)):
                             if chosen and ph["msg_id"] not in chosen: continue
                             src = ph["full_path"] or ph["thumb"]
                             if not src or not Path(src).exists(): continue
                             dest = gallery / f"discount-{item_id}-{ph['msg_id']}.jpg"; shutil.copyfile(src, dest)
                             if pk["label"]:
                                 label_discount_photo(dest, dest, _latin_label(pk["sizes_text"]), int(pk["website_price"]))
                             copied.append(dest)
                         if copied: _media_scan(copied)
                 evidence = f"downloaded_originals={downloaded}"
                 if payload.get("then_upload"):
                     from app.reliability import queue_job as _qj
                     _qj(conn, "upload_approved", {})
             elif job["kind"] == "upload_approved":
                 from app.ai_upload import upload_approved
                 def _run_up():
                     c2 = db(db_path)
                     try: return upload_approved(c2, db_path)
                     finally: c2.close()
                 _res = await asyncio.to_thread(_run_up)
                 evidence = json.dumps({k: len(v) for k, v in (_res or {}).items()}, ensure_ascii=False)
             elif job["kind"] == "ai_upload":
                 # Was queued by the UI but never executed anywhere: the automatic upload never ran.
                 from app.ai_upload import process_picks
                 ids = payload.get("item_ids")
                 _re = ids if payload.get("reanalyze") else None
                 def _run(ids=ids, _re=_re):
                     c2 = db(db_path)
                     try: return process_picks(c2, db_path, item_ids=ids,
                                               reanalyze_ids=_re)
                     finally: c2.close()
                 _res = await asyncio.to_thread(_run)
                 evidence = json.dumps({k: len(v) for k, v in (_res or {}).items()}, ensure_ascii=False)
             else:
                 raise RuntimeError(f"نوع مهمة غير معروف: {job['kind']}")
             if not complete_job(conn, job["id"], evidence or "completed"):
                 raise RuntimeError("إنجاز بلا دليل")
             progressed = True
         except SyncCancelled:
             conn.rollback()
             try: fail_job(conn, job["id"], "اتوقف بطلب المستخدم", retryable=True)
             except Exception: pass
             raise
         except Exception as e:
             msg = f"{type(e).__name__}: {e}"[:300]
             fail_job(conn, job["id"], msg, retryable=True)
             progressed = True
         conn.commit()
     if not progressed: break  # only jobs that need a connection we do not have

if __name__ == "__main__":
    _ids = None; _days = None
    if "--days" in sys.argv:
        _days = int(sys.argv[sys.argv.index("--days") + 1])
    if "--channels" in sys.argv:
        _ids = [int(x) for x in sys.argv[sys.argv.index("--channels") + 1].split(",") if x.strip().lstrip("-").isdigit()]
    print(json.dumps(asyncio.run(sync_once(days=_days, channel_ids=_ids, jobs_only="--jobs-only" in sys.argv)), ensure_ascii=False))
