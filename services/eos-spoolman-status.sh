#!/bin/sh
# Read-only service diagnostics; no printer motion or Spoolman requests.
set -u
unit=eos-spoolman.service
printf '\n=== SERVICE ===\n'
systemctl --user status "$unit" --no-pager -l || true
printf '\n=== EXECUTABLE ===\n'
systemctl --user show "$unit" --property=ExecStart --property=MainPID --no-pager
printf '\n=== CONFIG HELPER VERSION ===\n'
python3 "$HOME/printer_data/config/services/eos_spoolman.py" --version
printf '\n=== RECENT LOGS (system journal; sudo may be required) ===\n'
journalctl _SYSTEMD_USER_UNIT="$unit" _UID="$(id -u)" -n 15 --no-pager || true
printf '\nIf logs are unavailable, run: sudo journalctl _SYSTEMD_USER_UNIT=%s _UID=%s -n 30 --no-pager\n' "$unit" "$(id -u)"
