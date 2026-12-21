#!/data/data/com.termux/files/usr/bin/bash
# Periodic JobScheduler wake-up: start watchdog if Android killed it.
mkdir -p ~/shoozy-system/data
cd ~/shoozy-system && exec bash termux/run.sh >> data/run.log 2>&1
