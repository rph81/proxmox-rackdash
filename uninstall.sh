#!/usr/bin/env bash
#
# Remove rackdash. The settings are kept unless --purge is given.
#
#   sudo ./uninstall.sh            remove the services and program files
#   sudo ./uninstall.sh --purge    also delete the settings, keys and the user
#   sudo ./uninstall.sh --trial    remove only a trial (with its settings)
#
set -euo pipefail

DESTDIR="${DESTDIR:-}"                   # for the tests
PYTHON=/usr/bin/python3
[[ -z "$DESTDIR" ]] || PYTHON="${RACKDASH_PYTHON:-$PYTHON}"
RUN_USER=rackdash
SERVICES="rackdash-kiosk rackdash"
NAME=rackdash
PURGE=0

info() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --purge) PURGE=1 ;;
    # The settings of a trial are only a copy.
    --trial) NAME=rackdash-trial SERVICES=rackdash-trial PURGE=1 ;;
    -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 1 ;;
  esac
  shift
done
[[ $EUID -eq 0 || -n "$DESTDIR" ]] || { echo "run as root" >&2; exit 1; }

for service in $SERVICES; do
  unit=$DESTDIR/etc/systemd/system/$service.service
  [[ -f "$unit" ]] || continue
  info "stopping $service"
  # The screen's own key. Its folder is a browser profile, which stays. It lies
  # in a home folder, so it is removed as that user, not as root.
  key="" user=""
  if [[ "$service" == rackdash-kiosk ]]; then
    key="$(sed -n 's/^ *--key \([^ ]*\).*/\1/p' "$unit")"
    user="$(sed -n 's/^User=//p' "$unit")"
  fi
  systemctl disable --now "$service" >/dev/null 2>&1 || true
  if [[ -n "$key" && -n "$user" ]]; then
    if [[ -z "$DESTDIR" ]]; then
      runuser -u "$user" -- rm -f "${key:?}" || true
    else
      rm -f "${DESTDIR:?}/${key:?}"
    fi
  fi
  rm -f "$DESTDIR/etc/systemd/system/${service:?}.service"
done
systemctl daemon-reload

# A start by the desktop loses the launcher, which is removed with the program.
if [[ "$NAME" == rackdash ]]; then
  for who in pi "${SUDO_USER:-}" 1000; do
    [[ -n "$who" && "$who" != root ]] || continue
    entry="$(getent passwd "$who" | cut -d: -f1,6)" || continue
    "$PYTHON" -I "$(dirname "${BASH_SOURCE[0]}")/bin/rackdash" desktop --remove \
      --root "$DESTDIR" "$entry" || true
  done
fi

info "removing /opt/$NAME"
rm -rf "$DESTDIR/opt/${NAME:?}" "$DESTDIR/usr/local/bin/${NAME:?}"

if [[ $PURGE -eq 1 ]]; then
  info "removing /etc/$NAME and its keys"
  rm -rf "$DESTDIR/etc/${NAME:?}" "$DESTDIR/var/lib/${NAME:?}"
  if [[ "$NAME" == rackdash && -z "$DESTDIR" && ! -d /opt/rackdash-trial ]] \
       && id -u "$RUN_USER" >/dev/null 2>&1; then
    info "removing the $RUN_USER user"
    userdel "$RUN_USER" 2>/dev/null || true
  fi
else
  info "keeping the settings in /etc/$NAME (--purge deletes them)"
fi

echo
echo "Done. Nothing else on this device was changed."
