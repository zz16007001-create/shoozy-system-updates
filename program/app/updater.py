"""In-program updater.

Update source: a public GitHub repository containing program code only.
The manifest lists every code file with its size and SHA-256. Nothing is
replaced until every file has downloaded and verified. User data, secrets,
the Telegram session and thumbnails live under data/ and are never touched.
"""
import hashlib, json, os, py_compile, re, shutil, urllib.parse, urllib.request
from pathlib import Path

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


def validate_manifest(manifest, current=None):
    if not isinstance(manifest, dict):
        raise ValueError("ملف وصف التحديث غير صالح")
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
        size = int(f.get("size") or 0)
        sha = str(f.get("sha256") or "")
        if size < 0 or not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise ValueError(f"بصمة أو حجم غير صالح لملف التحديث: {path}")
        total += size
    if ("VERSION" not in seen or not any(p.startswith("app/") for p in seen)
            or not any(p.startswith("termux/") for p in seen)):
        raise ValueError("حزمة التحديث ناقصة ملفات أساسية")
    if int(manifest.get("total_size") or total) != total:
        raise ValueError("حجم التحديث المعلن لا يطابق ملفاته")
    cur = current or current_version()
    return {
        "version": version,
        "current_version": cur,
        "available": _version_tuple(version) > _version_tuple(cur),
        "changes": [str(x) for x in (manifest.get("changes") or [])][:20],
        "total_size": total,
        "files": files,
    }


def check_update(fetch=None, current=None):
    fetch = fetch or _fetch
    try:
        raw = fetch(UPDATE_MANIFEST_URL)
        manifest = json.loads(raw.decode("utf-8"))
    except Exception as e:
        raise RuntimeError(
            "تعذر فحص التحديثات — اتأكد من النت وحاول تاني") from e
    return validate_manifest(manifest, current=current)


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


def apply_update(manifest, root=None, fetch=None):
    """Download, verify, back up, replace code only. Roll back on failure."""
    root = Path(root or program_root()).resolve()
    info = validate_manifest(manifest, current=current_version(root))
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
        # Replace whole code directories; data/ and assets/ are untouched.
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
        if p != final_backup and p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
    return {"version": info["version"], "backup": str(final_backup),
            "total_size": info["total_size"]}
