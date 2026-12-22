"""In-program updater.

Update source: a public GitHub repository containing program code only.
The manifest lists every code file with its size and SHA-256. Nothing is
replaced until every file has downloaded and verified. User data, secrets,
the Telegram session and thumbnails live under data/ and are never touched.

Every manifest must carry an Ed25519 signature made with a private key
that lives OUTSIDE the update repository (and outside this program).
The matching public key is embedded below; an unsigned or tampered
manifest is rejected before any update file is downloaded, so a
compromised repository account alone cannot push code to the phone.
Ed25519 is implemented here in pure Python (hashlib only) because no
external crypto library is guaranteed on Termux; it is checked against
the RFC 8032 test vector in the tests. Pure Python is not constant
time: acceptable here because signing happens on the owner's computer
with his own key and verification uses only the public key.
"""
import fcntl, hashlib, json, os, py_compile, re, shutil, urllib.parse, urllib.request
from pathlib import Path

# Public half of the update-signing key pair. The private half is never
# in this program or in the update repository; see the owner's separate
# key file. Rotating it requires a manual install of a program carrying
# the new public key (signed updates from the old key stop working).
UPDATE_PUBLIC_KEY_HEX = (
    "91c4ed06305cda922b962519594d08ae3c3b86ab2f2bd6729af99d125543c204")

# --- Ed25519 (RFC 8032), pure Python, extended coordinates (a = -1) ---
_ED_P = 2 ** 255 - 19
_ED_L = 2 ** 252 + 27742317777372353535851937790883648493
_ED_D = (-121665 * pow(121666, _ED_P - 2, _ED_P)) % _ED_P
_ED_I = pow(2, (_ED_P - 1) // 4, _ED_P)
_ED_IDENTITY = (0, 1, 1, 0)


def _ed_xrecover(y):
    xx = (y * y - 1) * pow(_ED_D * y * y + 1, _ED_P - 2, _ED_P) % _ED_P
    x = pow(xx, (_ED_P + 3) // 8, _ED_P)
    if (x * x - xx) % _ED_P:
        x = x * _ED_I % _ED_P
    if (x * x - xx) % _ED_P:
        raise ValueError("نقطة غير صالحة في التوقيع")
    return x


_ED_BY = 4 * pow(5, _ED_P - 2, _ED_P) % _ED_P
_ED_BX = _ed_xrecover(_ED_BY)
if _ED_BX & 1:
    _ED_BX = _ED_P - _ED_BX
_ED_B = (_ED_BX, _ED_BY, 1, _ED_BX * _ED_BY % _ED_P)


def _ed_add(P, Q):
    X1, Y1, Z1, T1 = P; X2, Y2, Z2, T2 = Q
    A = (Y1 - X1) * (Y2 - X2) % _ED_P
    B = (Y1 + X1) * (Y2 + X2) % _ED_P
    C = 2 * _ED_D * T1 * T2 % _ED_P
    D = 2 * Z1 * Z2 % _ED_P
    E, F, G, H = B - A, D - C, D + C, B + A
    return (E * F % _ED_P, G * H % _ED_P, F * G % _ED_P, E * H % _ED_P)


def _ed_double(P):
    X, Y, Z, _T = P
    A = X * X % _ED_P; B = Y * Y % _ED_P; C = 2 * Z * Z % _ED_P
    D = -A % _ED_P
    E = ((X + Y) * (X + Y) - A - B) % _ED_P
    G = (D + B) % _ED_P; F = (G - C) % _ED_P; H = (D - B) % _ED_P
    return (E * F % _ED_P, G * H % _ED_P, F * G % _ED_P, E * H % _ED_P)


def _ed_mul(P, e):
    Q = _ED_IDENTITY
    while e:
        if e & 1:
            Q = _ed_add(Q, P)
        P = _ed_double(P); e >>= 1
    return Q


def _ed_encode(P):
    X, Y, Z, _T = P
    zinv = pow(Z, _ED_P - 2, _ED_P)
    x, y = X * zinv % _ED_P, Y * zinv % _ED_P
    return (y | ((x & 1) << 255)).to_bytes(32, "little")


def _ed_decode(data):
    if len(data) != 32:
        raise ValueError("طول نقطة غير صالح في التوقيع")
    bits = int.from_bytes(data, "little")
    sign, y = bits >> 255, bits & ((1 << 255) - 1)
    if y >= _ED_P:
        raise ValueError("نقطة غير صالحة في التوقيع")
    x = _ed_xrecover(y)
    if x == 0 and sign:
        raise ValueError("نقطة غير صالحة في التوقيع")
    if (x & 1) != sign:
        x = _ED_P - x
    # Reject small-order / off-subgroup points: only prime-order points
    # (and never the identity) may appear as key or signature R.
    P = (x, y, 1, x * y % _ED_P)
    if _ed_encode(P) == _ed_encode(_ED_IDENTITY):
        raise ValueError("نقطة غير صالحة في التوقيع")
    if _ed_encode(_ed_mul(P, _ED_L)) != _ed_encode(_ED_IDENTITY):
        raise ValueError("نقطة غير صالحة في التوقيع")
    return P


def _ed_clamped(seed):
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8; a |= 1 << 254
    return a, h[32:]


def ed25519_public_key(seed):
    """32-byte private seed -> 32-byte public key."""
    if len(seed) != 32:
        raise ValueError("المفتاح الخاص لازم يكون 32 بايت")
    a, _prefix = _ed_clamped(seed)
    return _ed_encode(_ed_mul(_ED_B, a))


def ed25519_sign(seed, message):
    """Deterministic RFC 8032 signature (64 bytes) over message."""
    if len(seed) != 32:
        raise ValueError("المفتاح الخاص لازم يكون 32 بايت")
    a, prefix = _ed_clamped(seed)
    pub = _ed_encode(_ed_mul(_ED_B, a))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(),
                       "little") % _ED_L
    R = _ed_encode(_ed_mul(_ED_B, r))
    k = int.from_bytes(hashlib.sha512(R + pub + message).digest(),
                       "little") % _ED_L
    S = (r + k * a) % _ED_L
    return R + S.to_bytes(32, "little")


def ed25519_verify(public_key, message, signature):
    """True only for a valid signature; never raises on bad input."""
    try:
        if len(public_key) != 32 or len(signature) != 64:
            return False
        R_enc, S = signature[:32], int.from_bytes(signature[32:], "little")
        if S >= _ED_L:
            return False
        A = _ed_decode(public_key); R = _ed_decode(R_enc)
        k = int.from_bytes(
            hashlib.sha512(R_enc + public_key + message).digest(),
            "little") % _ED_L
        return _ed_encode(_ed_mul(_ED_B, S)) == _ed_encode(
            _ed_add(R, _ed_mul(A, k)))
    except Exception:
        return False


# --- manifest signing -------------------------------------------------
def manifest_signing_bytes(manifest):
    """Canonical bytes covered by the signature: the whole manifest
    except the signature field itself, keys sorted, no whitespace."""
    payload = {k: v for k, v in manifest.items() if k != "signature"}
    return json.dumps(payload, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def sign_manifest(manifest, seed):
    """Return a copy of manifest with signature_alg + signature set.
    Used by the owner's local publish tool, never by the phone."""
    signed = dict(manifest)
    signed.pop("signature", None)
    signed["signature_alg"] = "ed25519"
    signed["signature"] = ed25519_sign(
        seed, manifest_signing_bytes(signed)).hex()
    return signed


def verify_manifest_signature(manifest, public_key=None):
    """Raise ValueError unless manifest carries a valid signature from
    the embedded key (or the explicitly passed public key, for tests)."""
    if not isinstance(manifest, dict):
        raise ValueError("ملف وصف التحديث غير صالح")
    sig = manifest.get("signature")
    if manifest.get("signature_alg") != "ed25519" or not isinstance(sig, str) \
            or not re.fullmatch(r"[0-9a-fA-F]{128}", sig):
        raise ValueError(
            "وصف التحديث بلا توقيع صالح — اترفض قبل ما يتنزل أي ملف، "
            "والبرنامج الحالي زي ما هو")
    pub_hex = public_key if public_key is not None else UPDATE_PUBLIC_KEY_HEX
    try:
        pub = bytes.fromhex(pub_hex) if isinstance(pub_hex, str) else bytes(pub_hex)
    except Exception:
        pub = b""
    if not ed25519_verify(pub, manifest_signing_bytes(manifest),
                          bytes.fromhex(sig)):
        raise ValueError(
            "توقيع التحديث غير مطابق — الوصف اتعدل بعد التوقيع أو "
            "التوقيع مش من مفتاح البرنامج، اترفض قبل ما يتنزل أي ملف")

# Dedicated public GitHub repository, program code only. It must be
# created once by the account owner and selected for the Muse GitHub
# app (the integration cannot create repositories: 403 on 21 Dec 2026).
UPDATE_MANIFEST_URL = (
    "https://raw.githubusercontent.com/zz16007001-create/"
    "shoozy-system-updates/main/update.json")
UPDATE_FILES_BASE = (
    "https://raw.githubusercontent.com/zz16007001-create/"
    "shoozy-system-updates/main/program/")
_ALLOWED = re.compile(
    r"^(VERSION|[^/]+\.md|app/[A-Za-z0-9_./-]+\.(py|json)|termux/[A-Za-z0-9_.-]+\.(sh|md))$")
_FORBIDDEN_PARTS = {"data", "__pycache__", ".git"}
# A manifest missing any of these is a truncated publish, however valid its
# hashes are: applying it would replace the whole code tree with a program
# that cannot start. Every module the program imports is required.
_REQUIRED = {"VERSION",
             "app/__init__.py", "app/core.py", "app/ui.py", "app/updater.py",
             "app/sync.py", "app/ai_upload.py", "app/reliability.py",
             "app/scheduler.py", "app/telegram_reader.py", "app/tg_client.py",
             "app/caption_rules.py",
             "app/caption_profiles/channels.json",
             "app/caption_profiles/families.json",
             "app/caption_profiles/general_rules.json",
             "termux/run.sh", "termux/install.sh", "termux/boot.sh",
             "termux/job.sh", "termux/open.sh"}


def program_root():
    return Path(__file__).resolve().parent.parent


def current_version(root=None):
    try:
        return (Path(root or program_root()) / "VERSION").read_text(
            encoding="utf-8").strip()
    except Exception:
        return "0.0.0"


def _version_tuple(v):
    parts = []
    for x in str(v or "").strip().split("."):
        if not x.isdigit():
            raise ValueError("رقم إصدار غير صالح في مصدر التحديث")
        parts.append(int(x))
    return tuple(parts + [0] * (3 - len(parts)))


def _fetch(url, timeout=30):
    req = urllib.request.Request(
        url, headers={"User-Agent": "ShoozyTermux-Updater/1.0",
                      "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def validate_manifest(manifest, current=None, public_key=None):
    # Signature first: an unsigned/tampered description is rejected
    # before its contents are trusted or any file is downloaded.
    verify_manifest_signature(manifest, public_key=public_key)
    version = str(manifest.get("version") or "").strip()
    _version_tuple(version)
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        raise ValueError("ملف وصف التحديث بلا ملفات")
    seen = set(); total = 0
    for f in files:
        path = str((f or {}).get("path") or "")
        if (path in seen or path.startswith("/") or ".." in Path(path).parts
                or _FORBIDDEN_PARTS & set(Path(path).parts)
                or not _ALLOWED.match(path)):
            raise ValueError(f"مسار غير مسموح في التحديث: {path}")
        seen.add(path)
        if not isinstance(f.get("size"), int) or isinstance(f.get("size"), bool):
            raise ValueError(f"حجم غير صالح لملف التحديث: {path}")
        size = f["size"]
        sha = str(f.get("sha256") or "")
        if size < 0 or not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise ValueError(f"بصمة أو حجم غير صالح لملف التحديث: {path}")
        total += size
    if not _REQUIRED.issubset(seen):
        raise ValueError("حزمة التحديث ناقصة ملفات أساسية: "
                         + ", ".join(sorted(_REQUIRED - seen))
                         + " — ما اتطبقش حاجة والبرنامج الحالي زي ما هو")
    if (not isinstance(manifest.get("total_size"), int)
            or isinstance(manifest.get("total_size"), bool)
            or manifest["total_size"] != total):
        raise ValueError("حجم التحديث المعلن لا يطابق ملفاته")
    cur = current or current_version()
    return {
        "version": version,
        "current_version": cur,
        "available": _version_tuple(version) > _version_tuple(cur),
        "changes": [str(x) for x in (manifest.get("changes") or [])][:20],
        "total_size": total,
        "files": files,
        # The exact signed description, so apply_update re-verifies the
        # same bytes that check_update verified (never a rebuilt copy).
        "manifest": manifest,
    }


def check_update(fetch=None, current=None, public_key=None):
    fetch = fetch or _fetch
    try:
        raw = fetch(UPDATE_MANIFEST_URL)
        manifest = json.loads(raw.decode("utf-8"))
    except Exception as e:
        raise RuntimeError(
            "تعذر فحص التحديثات — اتأكد من النت وحاول تاني") from e
    # Raises on unsigned/tampered manifest: nothing is downloaded yet.
    return validate_manifest(manifest, current=current,
                             public_key=public_key)


def _download_verified(manifest, stage, fetch):
    for f in manifest["files"]:
        url = UPDATE_FILES_BASE + urllib.parse.quote(f["path"])
        try:
            data = fetch(url)
        except Exception as e:
            raise RuntimeError(f"فشل تنزيل ملف التحديث {f['path']}") from e
        if len(data) != int(f["size"]):
            raise RuntimeError(f"تنزيل ناقص لملف التحديث {f['path']}")
        if hashlib.sha256(data).hexdigest() != f["sha256"]:
            raise RuntimeError(f"بصمة ملف التحديث {f['path']} غير مطابقة")
        dest = stage / f["path"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
    if (stage / "VERSION").read_text(encoding="utf-8").strip() != manifest["version"]:
        raise RuntimeError("إصدار ملفات التحديث لا يطابق الوصف")
    for py in stage.rglob("*.py"):
        py_compile.compile(str(py), doraise=True)


def _copy_code(src, dst):
    dst.mkdir(parents=True, exist_ok=True)
    for name in ("app", "termux"):
        if (src / name).exists():
            shutil.copytree(src / name, dst / name)
    for p in src.glob("*.md"):
        shutil.copy2(p, dst / p.name)
    if (src / "VERSION").exists():
        shutil.copy2(src / "VERSION", dst / "VERSION")


def _fsync_dir(path):
    try:
        fd = os.open(path, os.O_RDONLY)
        try: os.fsync(fd)
        finally: os.close(fd)
    except Exception:
        pass


def recover_interrupted(root=None):
    """Repair a kill/power loss mid-swap before anything else runs.

    Restores a missing app/ or termux/ from .update-old (the pre-swap
    tree) or a rollback copy, and clears a partial download stage. Called
    at scheduler/UI startup and at the start of apply_update (which used
    to DELETE .update-old first, destroying the recovery material).
    Returns the actions taken; never touches data/."""
    root = Path(root or program_root()).resolve()
    actions = []
    if not root.exists():
        return actions
    old = root / ".update-old"
    backups = (sorted(root.glob(".backup-before-*.tmp"))
               + sorted((p for p in root.glob("backup-before-*") if p.is_dir()),
                        key=lambda p: p.stat().st_mtime, reverse=True))
    for name in ("app", "termux"):
        if (root / name).exists():
            continue
        src = old / name
        if not src.exists():
            for b in backups:
                if (b / name).exists():
                    src = b / name; break
        if src.exists():
            shutil.copytree(src, root / name)
            actions.append(f"restored {name} from {src.parent.name}")
    stage = root / ".update-stage"
    if stage.exists():
        shutil.rmtree(stage, ignore_errors=True)
        actions.append("cleared partial update stage")
    if actions:
        _fsync_dir(root)
    return actions


def apply_update(manifest, root=None, fetch=None, public_key=None):
    """Download, verify, back up, replace code only. Roll back on failure.
    One at a time: a second concurrent tap is refused, not raced."""
    root = Path(root or program_root()).resolve()
    root.mkdir(parents=True, exist_ok=True)
    lock_f = open(root / ".update.lock", "w")
    try:
        fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_f.close()
        raise RuntimeError("في تحديث شغال دلوقتي — استنى يخلص وبعدين حاول تاني")
    try:
        recover_interrupted(root)
        return _apply_update_locked(manifest, root, fetch,
                                    public_key=public_key)
    finally:
        lock_f.close()


def _apply_update_locked(manifest, root, fetch, public_key=None):
    # Accept either the raw signed manifest or check_update's info dict
    # (which carries the exact signed manifest); re-verify either way
    # before downloading a single update file.
    raw = manifest.get("manifest") if isinstance(manifest, dict) \
        and isinstance(manifest.get("manifest"), dict) else manifest
    info = validate_manifest(raw, current=current_version(root),
                             public_key=public_key)
    if not info["available"]:
        raise RuntimeError("لا يوجد إصدار أحدث من الحالي")
    fetch = fetch or _fetch
    stage = root / ".update-stage"
    old = root / ".update-old"
    backup_new = root / f".backup-before-{info['version']}.tmp"
    for p in (stage, old, backup_new):
        if p.exists():
            shutil.rmtree(p)
    stage.mkdir(parents=True)
    replaced = []
    try:
        _download_verified(info, stage, fetch)
        _copy_code(root, backup_new)
        # Replace whole code directories; data/ is untouched.
        old.mkdir()
        for name in ("app", "termux"):
            if (root / name).exists():
                os.replace(root / name, old / name)
            os.replace(stage / name, root / name)
            replaced.append(name)
        new_md = {f["path"] for f in info["files"] if f["path"].endswith(".md")}
        for p in stage.glob("*.md"):
            os.replace(p, root / p.name)
        for p in root.glob("*.md"):
            if p.name not in new_md:
                p.unlink()
        os.replace(stage / "VERSION", root / "VERSION")
        if current_version(root) != info["version"]:
            raise RuntimeError("الإصدار بعد الاستبدال غير مطابق")
        for sh in (root / "termux").glob("*.sh"):
            sh.chmod(0o755)
        boot_src = root / "termux" / "boot.sh"
        boot_dst = Path.home() / ".termux" / "boot" / "shoozy.sh"
        if boot_src.exists() and boot_dst.parent.exists():
            shutil.copy2(boot_src, boot_dst); boot_dst.chmod(0o755)
    except Exception:
        # Roll back any directory already swapped.
        for name in ("app", "termux"):
            if (old / name).exists():
                if (root / name).exists():
                    shutil.rmtree(root / name)
                os.replace(old / name, root / name)
        if backup_new.exists():
            for p in backup_new.glob("*.md"):
                shutil.copy2(p, root / p.name)
            if (backup_new / "VERSION").exists():
                shutil.copy2(backup_new / "VERSION", root / "VERSION")
        raise
    finally:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)
        if old.exists():
            shutil.rmtree(old, ignore_errors=True)
        if backup_new.exists() and current_version(root) != info["version"]:
            shutil.rmtree(backup_new, ignore_errors=True)
    # Keep exactly one rollback copy: the one just made.
    final_backup = root / f"backup-before-{info['version']}"
    if final_backup.exists():
        shutil.rmtree(final_backup)
    os.replace(backup_new, final_backup)
    for p in root.glob("backup-before-*"):
        # Prune only previous BUTTON backups (backup-before-X.Y.Z);
        # timestamped manual backups are the user's rollback copies and
        # must survive a button update.
        if (p != final_backup and p.is_dir()
                and re.fullmatch(r"backup-before-\d+\.\d+\.\d+", p.name)):
            shutil.rmtree(p, ignore_errors=True)
    _fsync_dir(root)
    return {"version": info["version"], "backup": str(final_backup),
            "total_size": info["total_size"]}
