#!/data/data/com.termux/files/usr/bin/bash
cd "$(dirname "$0")/.." || exit 1
mkdir -p data
# Same boot recovery for app/ (termux/ itself exists: this script is in it).
if [ ! -d app ]; then
  if [ -d .update-old/app ]; then cp -r .update-old/app app
  else
    for b in $(ls -dt backup-before-* 2>/dev/null); do
      if [ -d "$b/app" ]; then cp -r "$b/app" app; break; fi
    done
  fi
fi
while true; do
  if [ -f data/run.log ] && [ "$(wc -c < data/run.log)" -gt 1000000 ]; then
    tail -n 500 data/run.log > data/run.log.tmp && mv data/run.log.tmp data/run.log
  fi
  python3 -m app.scheduler; code=$?
  [ "$code" = 99 ] && { echo "already running"; exit 99; }
  sleep 30
done
