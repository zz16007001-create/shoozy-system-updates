#!/data/data/com.termux/files/usr/bin/bash
# Termux:Boot: start watchdog after unlock. No permanent wake-lock;
# scheduler takes wake-lock only while a sync is actually running.
mkdir -p ~/shoozy-system/data
cd ~/shoozy-system && exec bash termux/run.sh >> data/run.log 2>&1
