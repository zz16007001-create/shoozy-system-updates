#!/data/data/com.termux/files/usr/bin/bash
# Install/update Shoozy Termux. Existing data/secrets/session are preserved.
# Safety order: (1) recover a half-finished previous install/update,
# (2) verify the source package is COMPLETE before touching anything,
# (3) stage the new code beside the old, (4) swap with a rollback copy.
set -e
SRC="$(cd "$(dirname "$0")/.." && pwd)"; DEST="$HOME/shoozy-system"

# (1) Recovery: a kill mid-swap may have left app/ or termux/ missing with
# the old tree in .update-old or a backup-before-* copy. Restore it first.
recover_dir() {
  [ -d "$DEST/$1" ] && return 0
  if [ -d "$DEST/.update-old/$1" ]; then cp -r "$DEST/.update-old/$1" "$DEST/$1"; return 0; fi
  for b in $(ls -dt "$DEST"/backup-before-* 2>/dev/null); do
    if [ -d "$b/$1" ]; then cp -r "$b/$1" "$DEST/$1"; return 0; fi
  done
}
if [ -d "$DEST" ]; then recover_dir app; recover_dir termux; fi

# (2) Preflight BEFORE any deletion: every core file must be in the source.
missing=""
for f in VERSION app/__init__.py app/core.py app/ui.py app/updater.py \
         app/sync.py app/ai_upload.py app/reliability.py app/scheduler.py \
         app/telegram_reader.py app/tg_client.py app/caption_rules.py \
         app/caption_profiles/channels.json \
         app/caption_profiles/families.json \
         app/caption_profiles/general_rules.json \
         termux/run.sh termux/install.sh termux/boot.sh termux/job.sh \
         termux/open.sh; do
  [ -f "$SRC/$f" ] || missing="$missing $f"
done
if [ -n "$missing" ]; then
  echo "حزمة ناقصة، ناقصها:$missing — ما اتلمسش البرنامج الحالي ولا بياناته"
  exit 1
fi
VER="$(tr -d ' \t\r\n' < "$SRC/VERSION")"
case "$VER" in
  *[!0-9.]*|""|.*|*.) echo "رقم إصدار الحزمة غير صالح: $VER — ما اتلمسش حاجة"; exit 1 ;;
esac

pkg update -y && pkg install -y python termux-api python-pillow
pip install "telethon<2" tzdata
mkdir -p ~/.termux/boot "$DEST/data" "$DEST/data/backups"
if [ "$SRC" != "$DEST" ]; then
  # (3) Stage beside the destination and verify the staged copy too.
  STAGE="$DEST/.install-stage-$$"
  rm -rf "$STAGE"; mkdir -p "$STAGE"
  cp -r "$SRC/app" "$SRC/termux" "$STAGE/"
  cp "$SRC"/*.md "$STAGE/" 2>/dev/null || true
  cp "$SRC/VERSION" "$STAGE/VERSION"
  for f in app/core.py app/ui.py termux/run.sh VERSION; do
    [ -f "$STAGE/$f" ] || { echo "نسخ الحزمة ما كملش ($f) — ما اتلمسش البرنامج الحالي"; rm -rf "$STAGE"; exit 1; }
  done
  # (4) Rollback copy of the old code, then swap. Never touch $DEST/data.
  if [ -d "$DEST/app" ]; then
    STAMP="$(date +%Y%m%d-%H%M%S)-$$"; BACK="$DEST/backup-before-$VER-$STAMP"; mkdir -p "$BACK"
    for d in app termux; do [ -d "$DEST/$d" ] && cp -r "$DEST/$d" "$BACK/"; done
    cp "$DEST"/*.md "$BACK/" 2>/dev/null || true
    cp "$DEST/VERSION" "$BACK/" 2>/dev/null || true
    echo "نسخة رجوع من الكود القديم: $BACK"
  fi
  rm -rf "$DEST/app" "$DEST/termux"
  mv "$STAGE/app" "$DEST/app"; mv "$STAGE/termux" "$DEST/termux"
  cp "$STAGE"/*.md "$DEST/" 2>/dev/null || true
  rm -rf "$STAGE"
  # Keep only the newest 3 manual rollback copies (timestamped names).
  ls -dt "$DEST"/backup-before-*-20* 2>/dev/null | tail -n +4 | while read -r old; do rm -rf "$old"; done
fi
printf '%s\n' "$VER" > "$DEST/VERSION"
cp "$DEST/termux/boot.sh" ~/.termux/boot/shoozy.sh && chmod +x ~/.termux/boot/shoozy.sh "$DEST/termux/"*.sh
termux-setup-storage || true
if command -v termux-job-scheduler >/dev/null 2>&1; then
  termux-job-scheduler --script "$DEST/termux/job.sh" --period-ms 1800000 --persisted true >/dev/null 2>&1 || true
fi
echo "تم تثبيت الإصدار $VER في $DEST — البيانات والإعدادات والمفاتيح والجلسة القديمة لم تُمسح"
echo "لو دي أول مرة فقط: cd ~/shoozy-system && python -m app.telegram_reader login"
echo "بعدها: bash termux/run.sh — ابدأ بدفعة صغيرة مراقبة، ولا رفع حقيقي إلا بموديل واحد وبموافقتك"
echo "فتح البرنامج: bash termux/open.sh بيفتح رابط دخول مرة واحدة في المتصفح، وبعدها اختصار الشاشة الرئيسية العادي يشتغل على طول من غير أي خطوة. حط اختصار ترمكس على الشاشة الرئيسية يشاور على termux/open.sh عشان الفتح يفضل ضغطة واحدة دايمًا."
