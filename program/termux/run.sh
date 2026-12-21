#!/data/data/com.termux/files/usr/bin/bash
cd "$(dirname "$0")/.." || exit 1
mkdir -p data
while true; do
  if [ -f data/run.log ] && [ "$(wc -c < data/run.log)" -gt 1000000 ]; then
    tail -n 500 data/run.log > data/run.log.tmp && mv data/run.log.tmp data/run.log
  fi
  python3 -m app.scheduler; code=$?
  [ "$code" = 99 ] && { echo "already running"; exit 99; }
  sleep 30
done
