"""Reliability layer: durable jobs, channel health, local backups,
caption evidence, local image fingerprints and public-payload allowlist.
Everything here is local/stdlib (+ Pillow when available)."""
import hashlib, json, math, os, re, sqlite3, urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

VERSION = "6.3.0"
JOB_KINDS = ("download_thumbs", "download_full", "ai_upload", "upload_approved")
TERMINAL_JOB = ("done", "dead")

def now_iso(now=None):
    return (now or datetime.now(timezone.utc)).isoformat()

def _parse_time(v):
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None

def ensure_reliability_schema(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS channel_health(
      channel_id INTEGER PRIMARY KEY,last_success_at TEXT,last_error_at TEXT,
      last_error TEXT,consecutive_failures INTEGER DEFAULT 0,last_top_msg_id INTEGER,
      truncated INTEGER DEFAULT 0,updated_at TEXT);
    CREATE TABLE IF NOT EXISTS export_state(
      item_id INTEGER PRIMARY KEY,product_id TEXT,fingerprint TEXT,exported_at TEXT,
      archive_id TEXT,status TEXT DEFAULT 'exported');
    CREATE TABLE IF NOT EXISTS upload_reservations(
      reservation_key TEXT PRIMARY KEY,item_id INTEGER,product_id TEXT,status TEXT,
      created_at TEXT,updated_at TEXT,evidence TEXT);
    CREATE TABLE IF NOT EXISTS audit_events(
      id INTEGER PRIMARY KEY,kind TEXT,subject TEXT,detail TEXT,created_at TEXT);
    """)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(jobs)")]
    for col, typ in (("dedupe_key","TEXT"),("attempts","INTEGER DEFAULT 0"),
                     ("next_attempt_at","TEXT"),("lease_until","TEXT"),
                     ("evidence","TEXT"),("updated_at","TEXT"),("max_attempts","INTEGER DEFAULT 8")):
        if col not in cols:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {typ}")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_dedupe_active ON jobs(dedupe_key) WHERE dedupe_key IS NOT NULL AND status IN ('pending','running','failed')")
    # A process killed while a job was running must not strand it forever.
    conn.execute("UPDATE jobs SET status='pending',lease_until=NULL,error=COALESCE(error,'')||' [استعيد بعد توقف]' WHERE status='running' AND (lease_until IS NULL OR lease_until<?)", (now_iso(),))
    conn.commit()

def audit(conn, kind, subject, detail=""):
    try:
        conn.execute("INSERT INTO audit_events(kind,subject,detail,created_at) VALUES(?,?,?,?)",
                     (str(kind), str(subject), str(detail)[:500], now_iso()))
    except Exception:
        pass

def job_key(kind, payload):
    payload = payload or {}
    ids = payload.get("item_ids") or ([payload["item_id"]] if payload.get("item_id") else [])
    if ids:
        base = ",".join(str(int(x)) for x in sorted({int(x) for x in ids}))
    else:
        base = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return f"{kind}:{hashlib.sha256(base.encode()).hexdigest()[:24]}"

def queue_job(conn, kind, payload=None, dedupe=True, max_attempts=8):
    ensure_reliability_schema(conn)
    payload = dict(payload or {})
    key = job_key(kind, payload) if dedupe else None
    if key:
        row = conn.execute("SELECT id,status FROM jobs WHERE dedupe_key=? AND status IN ('pending','running','failed') ORDER BY id LIMIT 1", (key,)).fetchone()
        if row:
            # Explicit retry revives a failed/dead-ish job in place; no duplicate.
            if row[1] == "failed":
                conn.execute("UPDATE jobs SET status='pending',next_attempt_at=NULL,lease_until=NULL,updated_at=? WHERE id=?", (now_iso(), row[0]))
                conn.commit()
            return row[0]
    cur = conn.execute(
        "INSERT INTO jobs(kind,payload,status,created_at,dedupe_key,attempts,max_attempts,updated_at) VALUES(?,?,'pending',?,?,0,?,?)",
        (kind, json.dumps(payload, ensure_ascii=False), now_iso(), key, int(max_attempts), now_iso()))
    conn.commit()
    return cur.lastrowid

def claim_job(conn, job_id, lease_seconds=900):
    ensure_reliability_schema(conn)
    cur = conn.execute(
        "UPDATE jobs SET status='running',attempts=COALESCE(attempts,0)+1,lease_until=?,updated_at=? "
        "WHERE id=? AND status='pending' AND (next_attempt_at IS NULL OR next_attempt_at<=?)",
        (now_iso(datetime.now(timezone.utc)+timedelta(seconds=lease_seconds)), now_iso(), job_id, now_iso()))
    conn.commit()
    return cur.rowcount == 1

def complete_job(conn, job_id, evidence):
    """Done only with evidence. Empty evidence is a failure, never done."""
    if evidence in (None, "", {}, []):
        fail_job(conn, job_id, "مهمة بلا دليل إنجاز", retryable=False)
        return False
    conn.execute("UPDATE jobs SET status='done',error='',evidence=?,lease_until=NULL,next_attempt_at=NULL,updated_at=? WHERE id=?",
                 (json.dumps(evidence, ensure_ascii=False, default=str)[:2000], now_iso(), job_id))
    conn.commit(); return True

def fail_job(conn, job_id, error, retryable=True):
    ensure_reliability_schema(conn)
    row = conn.execute("SELECT attempts,max_attempts FROM jobs WHERE id=?", (job_id,)).fetchone()
    attempts = int(row[0] or 0) if row else 1
    maximum = int(row[1] or 8) if row else 8
    if retryable and attempts < maximum:
        delay = min(3600, 30 * (2 ** max(0, attempts - 1)))
        nxt = now_iso(datetime.now(timezone.utc) + timedelta(seconds=delay))
        conn.execute("UPDATE jobs SET status='pending',error=?,next_attempt_at=?,lease_until=NULL,updated_at=? WHERE id=?",
                     (str(error)[:500], nxt, now_iso(), job_id))
        status = "pending"
    else:
        conn.execute("UPDATE jobs SET status='dead',error=?,next_attempt_at=NULL,lease_until=NULL,updated_at=? WHERE id=?",
                     (str(error)[:500], now_iso(), job_id))
        status = "dead"
    conn.commit(); return status

def due_jobs(conn, kinds=None, limit=20, now=None):
    ensure_reliability_schema(conn)
    now = now_iso(now)
    # Recover expired leases first.
    conn.execute("UPDATE jobs SET status='pending',lease_until=NULL WHERE status='running' AND lease_until IS NOT NULL AND lease_until<?", (now,))
    conn.commit()
    if kinds:
        return list(conn.execute(
            "SELECT * FROM jobs WHERE status='pending' AND kind IN (%s) AND (next_attempt_at IS NULL OR next_attempt_at<=?) ORDER BY id LIMIT ?" % ",".join("?"*len(kinds)),
            (*kinds, now, int(limit))))
    return list(conn.execute(
        "SELECT * FROM jobs WHERE status='pending' AND (next_attempt_at IS NULL OR next_attempt_at<=?) ORDER BY id LIMIT ?", (now, int(limit))))

def channel_success(conn, channel_id, top_msg_id=None, truncated=False):
    ensure_reliability_schema(conn)
    conn.execute("""INSERT INTO channel_health(channel_id,last_success_at,last_error,consecutive_failures,last_top_msg_id,truncated,updated_at)
      VALUES(?,?,NULL,0,?,?,?) ON CONFLICT(channel_id) DO UPDATE SET last_success_at=excluded.last_success_at,
      last_error=NULL,consecutive_failures=0,last_top_msg_id=COALESCE(excluded.last_top_msg_id,channel_health.last_top_msg_id),
      truncated=excluded.truncated,updated_at=excluded.updated_at""",
      (int(channel_id), now_iso(), top_msg_id, 1 if truncated else 0, now_iso()))
    conn.commit()

def channel_failure(conn, channel_id, error):
    ensure_reliability_schema(conn)
    conn.execute("""INSERT INTO channel_health(channel_id,last_error_at,last_error,consecutive_failures,updated_at)
      VALUES(?,?,?,1,?) ON CONFLICT(channel_id) DO UPDATE SET last_error_at=excluded.last_error_at,
      last_error=excluded.last_error,consecutive_failures=COALESCE(channel_health.consecutive_failures,0)+1,updated_at=excluded.updated_at""",
      (int(channel_id), now_iso(), str(error)[:300], now_iso()))
    conn.commit()

def record_channel_success(conn, channel_id, name="", messages=0):
    return channel_success(conn, channel_id, top_msg_id=messages)
def record_channel_failure(conn, channel_id, name="", error=""):
    return channel_failure(conn, channel_id, f"{name}: {error}" if name else error)
def failed_channel_ids(conn, since=None):
    ensure_reliability_schema(conn)
    if since:
        return {r[0] for r in conn.execute("SELECT channel_id FROM channel_health WHERE consecutive_failures>0 AND last_error_at>=?", (since,))}
    return {r[0] for r in conn.execute("SELECT channel_id FROM channel_health WHERE consecutive_failures>0")}

def backup_database(db_path, keep=7):
    """Official SQLite online backup + integrity check + rotation."""
    src_path = Path(db_path)
    if str(db_path) == ":memory:" or not src_path.exists():
        return {"ok": False, "error": "لا قاعدة ملف للنسخ"}
    backup_dir = src_path.parent / "backups"; backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    dest = backup_dir / f"fullpull-{stamp}.db"
    src = sqlite3.connect(str(src_path)); dst = sqlite3.connect(str(dest))
    try:
        src.backup(dst)
        result = dst.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        dst.close(); src.close()
    if result != "ok":
        dest.unlink(missing_ok=True)
        return {"ok": False, "error": f"فحص سلامة النسخة فشل: {result}"}
    try: os.chmod(dest, 0o600)
    except Exception: pass
    files = sorted(backup_dir.glob("fullpull-*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in files[max(1, int(keep)):]:
        old.unlink(missing_ok=True)
    return {"ok": True, "path": str(dest), "bytes": dest.stat().st_size, "integrity": result}

def restore_database(backup_path, db_path):
    """Restore into a temp file, verify, then atomically replace. Caller stops workers first."""
    backup_path, db_path = Path(backup_path), Path(db_path)
    tmp = db_path.with_suffix(".restore-tmp")
    src = sqlite3.connect(str(backup_path)); dst = sqlite3.connect(str(tmp))
    try:
        src.backup(dst)
        result = dst.execute("PRAGMA integrity_check").fetchone()[0]
        tables = {r[0] for r in dst.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        dst.close(); src.close()
    if result != "ok" or not {"items", "channels", "jobs"}.issubset(tables):
        tmp.unlink(missing_ok=True)
        return {"ok": False, "error": "النسخة غير سليمة أو ناقصة"}
    if db_path.exists():
        backup_database(db_path, keep=10)
    tmp.replace(db_path)
    return {"ok": True, "path": str(db_path), "integrity": result}

# ---------------------------------------------------------------- caption evidence
def _evidence(text, match, value, kind):
    return {"kind": kind, "value": value, "source": match.group(0),
            "start": match.start(), "end": match.end()}

def caption_evidence(text):
    """Candidates with source spans. Ambiguity is returned, never guessed."""
    from app.core import norm, parse_details, parse_caption_sizes, caption_colors
    t = norm(text or "")
    d = parse_details(t)
    out = {"code": [], "price": [], "price_shop": [], "sizes": [], "colors": [],
           "ambiguities": []}
    if d.get("code"):
        m = re.search(re.escape(str(d["code"])), t, re.I)
        if m: out["code"].append(_evidence(t, m, d["code"], "code"))
    for key in ("price", "price_shop"):
        if d.get(key) is not None:
            pat = re.escape(("%g" % float(d[key])))
            m = re.search(r"(?<!\d)" + pat + r"(?!\d)", t)
            if m: out[key].append(_evidence(t, m, d[key], key))
    for size in parse_caption_sizes(t)["sizes"]:
        m = re.search(r"(?<!\d)" + re.escape(size) + r"(?!\d)", t)
        if m: out["sizes"].append(_evidence(t, m, size, "size"))
    for color in caption_colors(t):
        m = re.search(re.escape(color), t, re.I)
        if m: out["colors"].append(_evidence(t, m, color, "color"))
    # Contradictory plain prices in gold/unstructured posts.
    labelled = [float(x) for x in re.findall(r"(?:السعر|سعر|price)\s*[:=]?\s*(\d[\d,]*(?:\.\d+)?)", t, re.I)]
    labelled = [x for x in labelled if 20 <= x <= 5000]
    if len(set(labelled)) > 1 and not d.get("price_shop"):
        out["ambiguities"].append({"kind": "price", "values": sorted(set(labelled)),
                                    "reason": "أكتر من سعر موسوم بلا تفسير"})
    if re.search(r"سعر\s*موحد|اي\s*قطعة|أي\s*قطعة", t) and len(re.findall(r"\b[A-Za-z]*\d{3,}\b", t)) >= 3:
        out["ambiguities"].append({"kind": "uniform_group", "reason": "مجموعة سعر موحد تحتاج تفكيك صورة صورة"})
    return out

# ---------------------------------------------------------------- image fingerprints
def _rgb_to_lab(r, g, b):
    def pivot(v):
        v /= 255.0
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4
    r, g, b = pivot(r), pivot(g), pivot(b)
    x = (r*0.4124 + g*0.3576 + b*0.1805) / 0.95047
    y = (r*0.2126 + g*0.7152 + b*0.0722) / 1.0
    z = (r*0.0193 + g*0.1192 + b*0.9505) / 1.08883
    def f(v): return v ** (1/3) if v > 0.008856 else 7.787*v + 16/116
    fx, fy, fz = f(x), f(y), f(z)
    return (116*fy-16, 500*(fx-fy), 200*(fy-fz))

def image_fingerprint(path):
    """Shape hash + centre colour in Lab. Separate signals, no auto-delete."""
    try:
        from PIL import Image, ImageOps
        from app.core import dhash_image
        with Image.open(path) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            w, h = im.size
            crop = im.crop((int(w*.25), int(h*.25), int(w*.75), int(h*.75))).resize((32, 32))
            px = list(crop.getdata())
            # Median-ish centre colour resists background/skin outliers.
            med = tuple(sorted(c[i] for c in px)[len(px)//2] for i in range(3))
            return {"shape": dhash_image(path), "rgb": med, "lab": _rgb_to_lab(*med),
                    "size": [w, h]}
    except Exception:
        return None

def fingerprint_distance(a, b):
    if not a or not b or not a.get("shape") or not b.get("shape"):
        return None
    try:
        shape = bin(int(a["shape"], 16) ^ int(b["shape"], 16)).count("1")
        lab = math.sqrt(sum((x-y)**2 for x, y in zip(a["lab"], b["lab"])))
        return {"shape": shape, "shape_bits": shape, "color_lab": round(lab, 2), "lab_delta": round(lab, 2),
                "same_shape": shape <= 18, "same_colour": lab <= 12,
                "near_colour": lab <= 22}
    except Exception:
        return None

def combined_photo_signals(path):
    """Composite combined-photo evidence; warning only, never a verdict alone."""
    try:
        from PIL import Image, ImageOps
        with Image.open(path) as im:
            im = ImageOps.exif_transpose(im).convert("RGB").resize((96, 96))
            px = list(im.getdata())
            buckets = {}
            for r, g, b in px:
                if max(r,g,b)-min(r,g,b) < 18: continue
                key = (r//48, g//48, b//48); buckets[key] = buckets.get(key, 0) + 1
            strong = [k for k, v in buckets.items() if v >= len(px)*0.035]
            # Vertical/horizontal seams: abrupt mean changes.
            def seam(vertical):
                vals=[]
                for i in range(96):
                    line=[im.getpixel((i,y)) if vertical else im.getpixel((x,i)) for y in range(96)] if vertical else [im.getpixel((x,i)) for x in range(96)]
                    vals.append(tuple(sum(c[j] for c in line)/96 for j in range(3)))
                return max(math.sqrt(sum((vals[i][j]-vals[i-1][j])**2 for j in range(3))) for i in range(1,96))
            return {"colour_clusters": len(strong), "vertical_seam": round(seam(True),1),
                    "horizontal_seam": round(seam(False),1),
                    "likely_combined": len(strong) >= 4 and max(seam(True), seam(False)) >= 28}
    except Exception:
        return {"colour_clusters": 0, "likely_combined": False}

# ---------------------------------------------------------------- public payload
PUBLIC_PRODUCT_FIELDS = {"id","name","code","description","price","old_price","visible",
                         "featured","is_permanent","listed_at","created_at","category_id",
                         "category_name","subcategory_id","subcategory_name","colors"}
PUBLIC_COLOR_FIELDS = {"id","name","hex","sort","images","sizes"}
def public_product(product):
    """Allowlist: internal merchant fields cannot enter public payload by construction."""
    out = {k: product.get(k) for k in PUBLIC_PRODUCT_FIELDS if k in product}
    colors = []
    for c in out.get("colors") or []:
        colors.append({k: c.get(k) for k in PUBLIC_COLOR_FIELDS if k in c})
    out["colors"] = colors
    return out
