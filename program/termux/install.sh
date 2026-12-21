#!/data/data/com.termux/files/usr/bin/bash
# Install/update Shoozy Termux 6.3.1. Existing data/secrets/session are preserved.
set -e
SRC="$(cd "$(dirname "$0")/.." && pwd)"; DEST="$HOME/shoozy-system"
pkg update -y && pkg install -y python termux-api python-pillow
pip install "telethon<2" tzdata
mkdir -p ~/.termux/boot "$DEST/data" "$DEST/data/backups"
if [ "$SRC" != "$DEST" ]; then
  if [ -d "$DEST/app" ]; then
    STAMP="$(date +%Y%m%d-%H%M%S)"; BACK="$DEST/backup-before-6.3.1-$STAMP"; mkdir -p "$BACK"
    for d in app termux assets; do [ -d "$DEST/$d" ] && cp -r "$DEST/$d" "$BACK/"; done
    cp "$DEST"/*.md "$BACK/" 2>/dev/null || true
    cp "$DEST/VERSION" "$BACK/" 2>/dev/null || true
    echo "نسخة رجوع من الكود القديم: $BACK"
  fi
  # Replace code/docs only. Never touch $DEST/data: database, settings,
  # secrets, Telegram session, thumbnails and backups stay as they are.
  rm -rf "$DEST/app" "$DEST/termux" "$DEST/assets"
  cp -r "$SRC/app" "$SRC/termux" "$SRC/assets" "$DEST/"
  cp "$SRC"/*.md "$DEST/" 2>/dev/null || true
fi
printf '6.3.1\n' > "$DEST/VERSION"
cp "$DEST/termux/boot.sh" ~/.termux/boot/shoozy.sh && chmod +x ~/.termux/boot/shoozy.sh "$DEST/termux/"*.sh
termux-setup-storage || true
if command -v termux-job-scheduler >/dev/null 2>&1; then
  termux-job-scheduler --script "$DEST/termux/job.sh" --period-ms 1800000 --persisted true >/dev/null 2>&1 || true
fi
echo "تم تثبيت الإصدار 6.3.1 في $DEST — البيانات والإعدادات والمفاتيح والجلسة القديمة لم تُمسح"
echo "لو دي أول مرة فقط: cd ~/shoozy-system && python -m app.telegram_reader login"
echo "بعدها: bash termux/run.sh — ابدأ بدفعة صغيرة مراقبة، ولا رفع حقيقي إلا بموديل واحد وبموافقتك"
