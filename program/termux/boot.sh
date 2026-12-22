#!/data/data/com.termux/files/usr/bin/bash
# Termux:Boot: start watchdog after unlock. No permanent wake-lock;
# scheduler takes wake-lock only while a sync is actually running.
# Boot recovery: a kill mid-update/install may have left app/ or termux/
# missing with the old tree in .update-old or a backup-before-* copy.
# This script lives outside the program tree (~/.termux/boot), so it can
# repair even a missing termux/ before handing over to run.sh.
DEST="$HOME/shoozy-system"
for d in app termux; do
  if [ ! -d "$DEST/$d" ]; then
    if [ -d "$DEST/.update-old/$d" ]; then cp -r "$DEST/.update-old/$d" "$DEST/$d"
    else
      for b in $(ls -dt "$DEST"/backup-before-* 2>/dev/null); do
        if [ -d "$b/$d" ]; then cp -r "$b/$d" "$DEST/$d"; break; fi
      done
    fi
  fi
done
mkdir -p ~/shoozy-system/data
cd ~/shoozy-system && exec bash termux/run.sh >> data/run.log 2>&1
