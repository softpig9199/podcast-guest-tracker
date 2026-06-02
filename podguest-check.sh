#!/bin/bash
# Wrapper for podcast guest check cron job
export HOME="${HOME:-/opt/data/home}"
export VAULT_PATH="${VAULT_PATH:-/home/hermes/vaults/Mnemosyne}"

# 1. Check for new guest appearances
python3 /opt/data/scripts/podguest.py check --format cron

# 2. Dump data to Obsidian vault for external querying
python3 /opt/data/scripts/podguest-dump.py
