#!/usr/bin/env bash
#
# Install or update rackdash on a Raspberry Pi (or any Debian/Ubuntu host).
#
#   sudo ./install.sh --pve https://192.0.2.10:8006 \
#                     --token-id 'rackdash@pve!dash' \
#                     --fanctl http://192.0.2.10:8899 --kiosk
#
# The Proxmox key is asked for, or read from --token-file. An update needs no
# options at all: everything already set is kept, also the port.
#
#   --pve URL               address of the Proxmox server
#   --node NAME             node to show (default: the first one)
#   --token-id ID           name of the Proxmox key, like rackdash@pve!dash
#   --token-file FILE       file with the Proxmox key (or - for the input)
#   --fingerprint SHA256    accept only this certificate of the Proxmox server
#   --fanctl URL            address of corsair-fanctl
#   --fan-key-file FILE     file with the key of corsair-fanctl
#   --homeassistant URL     add a page with this Home Assistant dashboard
#   --port N                port of the dashboard, for viewing (default: 8080)
#   --tls-port N            encrypted port, for changes (default: 8443)
#   --kiosk                 also start a full-screen browser on this device
#   --kiosk-user NAME       the user that browser runs as
#
#   --trial                 install next to the present version, on port 8081,
#                           with a copy of its settings and without the screen
#   --rollback              return to the version that was installed before
#   --version-1             return to version 1, also after several updates
#
set -euo pipefail
umask 022

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_USER=rackdash

# For the tests: install below another folder, with another Python.
DESTDIR="${DESTDIR:-}"
PYTHON=/usr/bin/python3
[[ -z "$DESTDIR" ]] || PYTHON="${RACKDASH_PYTHON:-$PYTHON}"

info() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m warn\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31merror\033[0m %s\n' "$*" >&2; exit 1; }

# --------------------------------------------------------------------- options

PORT="" TLS_PORT="" PVE_HOST="" PVE_NODE="" TOKEN_ID="" TOKEN_FILE="" FINGERPRINT=""
FANCTL_URL="" FAN_KEY_FILE="" HA_URL="" KIOSK_USER=""
WITH_KIOSK=0 TRIAL=0 ROLLBACK=0 TO=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --pve|--pve-host)  PVE_HOST="${2:?--pve needs a URL}"; shift 2 ;;
    --node)            PVE_NODE="${2:?--node needs a name}"; shift 2 ;;
    --token-id)        TOKEN_ID="${2:?--token-id needs a value}"; shift 2 ;;
    --token-file)      TOKEN_FILE="${2:?--token-file needs a file}"; shift 2 ;;
    --fingerprint)     FINGERPRINT="${2:?--fingerprint needs a value}"; shift 2 ;;
    --fanctl)          FANCTL_URL="${2:?--fanctl needs a URL}"; shift 2 ;;
    --fan-key-file)    FAN_KEY_FILE="${2:?--fan-key-file needs a file}"; shift 2 ;;
    --homeassistant)   HA_URL="${2:?--homeassistant needs a URL}"; shift 2 ;;
    --port)            PORT="${2:?--port needs a value}"; shift 2 ;;
    --tls-port)        TLS_PORT="${2:?--tls-port needs a value}"; shift 2 ;;
    --kiosk)           WITH_KIOSK=1; shift ;;
    --kiosk-user)      KIOSK_USER="${2:?--kiosk-user needs a name}"; WITH_KIOSK=1; shift 2 ;;
    --trial)           TRIAL=1; shift ;;
    --rollback)        ROLLBACK=1; shift ;;
    --version-1)       ROLLBACK=1 TO=v1; shift ;;
    --token-secret*)
      die "a key on the command line can be seen by every user of this device.
      Leave --token-secret out: the installer asks for the key, or reads it
      from --token-file. A key that was used this way should be replaced." ;;
    -h|--help)         sed -n '2,31p' "$0"; exit 0 ;;
    *) die "unknown option: $1" ;;
  esac
done

[[ $EUID -eq 0 || -n "$DESTDIR" ]] || die "run as root (sudo ./install.sh ...)"
[[ -z "$PORT" || "$PORT" =~ ^[0-9]{1,5}$ ]] || die "--port needs a number"
[[ -z "$TLS_PORT" || "$TLS_PORT" =~ ^[0-9]{1,5}$ ]] || die "--tls-port needs a number"
[[ $TRIAL -eq 0 || $WITH_KIOSK -eq 0 ]] || die "a trial does not touch the screen; leave --kiosk out"

SERVICE=rackdash
[[ $TRIAL -eq 0 ]] || SERVICE=rackdash-trial
PREFIX=/opt/$SERVICE
CONFIG_DIR=/etc/$SERVICE
CONFIG=$CONFIG_DIR/config.json
COMMAND=$DESTDIR/usr/local/bin/$SERVICE
UNITS=$DESTDIR/etc/systemd/system
KIOSK=rackdash-kiosk
HOME_DIR=$DESTDIR$PREFIX                 # program files
CURRENT=$HOME_DIR/current                # -> releases/<version> or v1
PREVIOUS=$HOME_DIR/previous              # -> what --rollback returns to

# --------------------------------------------------------------------- helpers

# The settings folder belongs to the service. Root therefore never reads,
# copies or changes anything in it by name, but acts as that user.
as_service() {
  if [[ -z "$DESTDIR" ]]; then runuser -u "$RUN_USER" -- "$@"; else "$@"; fi
}
as_kiosk_user() {
  if [[ -z "$DESTDIR" ]]; then runuser -u "$KIOSK_USER" -- "$@"; else "$@"; fi
}

# The new program, started from its own folder with a given settings file.
program() { "$PYTHON" -I "$RELEASE/bin/rackdash" --config "$DESTDIR$CONFIG" "$@"; }
program_as_service() {
  as_service "$PYTHON" -I "$RELEASE/bin/rackdash" --config "$DESTDIR$CONFIG" "$@"
}

# Copy the settings out of, and back into, the folder of the service.
save_config() {                          # save_config <file of root>
  as_service test -f "$DESTDIR$CONFIG" || return 0
  (umask 077; as_service cat "$DESTDIR$CONFIG" > "$1")
}
restore_config() {                       # restore_config <file of root>
  [[ -f "$1" ]] || return 0
  # shellcheck disable=SC2016 # expanded by the inner shell
  as_service sh -c 'umask 077; cat > "$1.restored" && mv -f "$1.restored" "$1"' \
    sh "$DESTDIR$CONFIG" < "$1"
}

name_of() { if [[ -L "$1" ]]; then basename "$(readlink "$1")"; fi; }
path_of() {                              # the folder of an installed version
  if [[ "$1" == v1 ]]; then echo "$HOME_DIR/v1"; else echo "$HOME_DIR/releases/$1"; fi
}
link_to() {                              # link_to <link> <version>
  if [[ "$2" == v1 ]]; then ln -sfn v1 "$1"; else ln -sfn "releases/$2" "$1"; fi
}

works() {                                # works <version>: does it run properly?
  if [[ "$1" == v1 ]]; then              # version 1 cannot be asked
    sleep "${RACKDASH_V1_WAIT:-4}"; systemctl is-active --quiet "$SERVICE"; return
  fi
  local expected
  expected="$("$PYTHON" -I "$(path_of "$1")/bin/rackdash" --version)" || return 1
  as_service "$PYTHON" -I "$(path_of "$1")/bin/rackdash" --config "$DESTDIR$CONFIG" \
    health --wait "${RACKDASH_HEALTH_WAIT:-45}" --expect "${expected##* }"
}

start_version() {                        # start_version <version>
  link_to "$CURRENT" "$1"
  install -m 0644 "$(path_of "$1")/units/$SERVICE.service" "$UNITS/$SERVICE.service"
  if [[ "$1" == v1 ]]; then
    rm -f "${COMMAND:?}"
  else
    install -d -m 0755 "$(dirname "$COMMAND")"
    printf '#!/bin/sh\nexec %s/current/bin/rackdash --config %s "$@"\n' "$PREFIX" "$CONFIG" \
      > "$COMMAND"
    chmod 0755 "$COMMAND"
  fi
  systemctl daemon-reload
  systemctl enable "$SERVICE" >/dev/null 2>&1 || true
  systemctl restart "$SERVICE" || true   # `works` decides whether it did
}

start_kiosk() {                          # start_kiosk <version>
  local unit
  unit="$(path_of "$1")/units/$KIOSK.service"
  if [[ -f "$unit" ]]; then
    install -m 0644 "$unit" "$UNITS/$KIOSK.service"
    systemctl daemon-reload
    systemctl enable "$KIOSK" >/dev/null 2>&1 || true
    systemctl restart "$KIOSK" || warn "the screen did not start; see: journalctl -u $KIOSK"
  elif [[ -f "$UNITS/$KIOSK.service" ]]; then
    systemctl disable --now "$KIOSK" >/dev/null 2>&1 || true
    rm -f "${UNITS:?}/${KIOSK:?}.service"
    systemctl daemon-reload
  fi
}

# Without the screen service the desktop may start the browser. It then needs the
# launcher in front, and version 1, which has none, needs it taken out again.
start_desktop() {                        # start_desktop <version>
  local who entry people=() action=() found
  for who in "$KIOSK_USER" pi "${SUDO_USER:-}" 1000; do
    [[ -n "$who" && "$who" != root ]] || continue
    entry="$(getent passwd "$who" | cut -d: -f1,6)" || continue
    [[ -z "$entry" ]] || people+=("$entry")
  done
  [[ ${#people[@]} -gt 0 ]] || return 0
  if [[ "$1" == v1 ]]; then
    action=(--remove)
  else
    action=(--screen-port "$(as_service "$PYTHON" -I "$(path_of "$1")/bin/rackdash" \
      --config "$DESTDIR$CONFIG" ask port)")
  fi
  found="$("$PYTHON" -I "$SOURCE_DIR/bin/rackdash" --config "$DESTDIR$CONFIG" desktop \
    "${action[@]}" --root "$DESTDIR" "${people[@]}")" \
    || { warn "the start of the touchscreen was not changed"; return 0; }
  if [[ "$found" == *"changed "* ]]; then
    info "the desktop starts the touchscreen; its start was adapted:"
    printf '%s\n' "$found" | sed 's/^[a-z]* /  /'
    info "restart this device once, so that the touchscreen uses it: sudo reboot"
  elif [[ "$found" == *"ready "* ]]; then
    info "the desktop starts the touchscreen, with its own key"
  elif [[ "$1" != v1 && -z "$DESTDIR" ]] && pgrep -f 'http://(127\.0\.0\.1|localhost):[0-9]+/\?kiosk=1' >/dev/null; then
    warn "a browser shows the dashboard, but the file that starts it was not found."
    warn "It has no key and cannot change anything. See 'Keep the desktop' in the README."
  fi
}

show_log() { journalctl -u "$SERVICE" -n 25 --no-pager >&2 || true; }

# -------------------------------------------------------------------- rollback

if [[ $ROLLBACK -eq 1 ]]; then
  FROM="$(name_of "$CURRENT")"
  [[ "$TO" != v1 || "$FROM" != v1 ]] || die "version 1 is already in use"
  [[ -n "$TO" ]] || TO="$(name_of "$PREVIOUS")"
  [[ -n "$FROM" && -n "$TO" && -d "$(path_of "$TO")" ]] \
    || die "there is no earlier version to return to"
  info "returning from version ${FROM#v} to version ${TO#v}"
  # The two generations have different settings files; each keeps its own.
  if [[ "$FROM" == v1 || "$TO" == v1 ]]; then
    save_config "$(path_of "$FROM")/config.json"
    restore_config "$(path_of "$TO")/config.json"
  fi
  start_version "$TO"
  link_to "$PREVIOUS" "$FROM"
  if ! works "$TO"; then
    show_log
    die "version ${TO#v} does not run properly. Run --rollback again to return to version ${FROM#v}."
  fi
  if [[ $TRIAL -eq 0 ]]; then
    start_kiosk "$TO"
    [[ -f "$UNITS/$KIOSK.service" && "$TO" != v1 ]] || start_desktop "$TO"
  fi
  info "version ${TO#v} is running. --rollback again returns to version ${FROM#v}."
  exit 0
fi

# --------------------------------------------------------------- prerequisites

command -v "$PYTHON" >/dev/null || die "python3 is required (apt install python3)"
"$PYTHON" -I -c 'import sys; sys.exit(sys.version_info < (3, 11))' \
  || die "python 3.11 or newer is required"
command -v systemctl >/dev/null || die "systemd is required"
command -v openssl >/dev/null || die "openssl is required (apt install openssl)"

VERSION="$("$PYTHON" -I "$SOURCE_DIR/bin/rackdash" --version)" || die "the program does not start"
VERSION="${VERSION##* }"
info "rackdash $VERSION, $("$PYTHON" --version)"

if [[ -z "$DESTDIR" ]] && ! id -u "$RUN_USER" >/dev/null 2>&1; then
  info "creating the $RUN_USER system user"
  useradd --system --no-create-home --shell /usr/sbin/nologin "$RUN_USER"
fi
# vcgencmd is how the GPU figure is read on a Pi, and it needs the video group.
# Harmless everywhere else; the reader just reports no GPU source.
if [[ -z "$DESTDIR" ]] && getent group video >/dev/null 2>&1; then
  usermod -aG video "$RUN_USER" 2>/dev/null || warn "could not add $RUN_USER to the video group"
fi

# --------------------------------------------------------------------- program

# Every version has its own folder, so the running one stays complete until the
# new one has proved that it works.
install -d -m 0755 "$HOME_DIR" "$HOME_DIR/releases" "$UNITS"
NAME=$VERSION
for ((n = 2; ; n++)); do                 # the same version again, for example a fix
  [[ -e "$HOME_DIR/releases/$NAME" ]] || break
  NAME=$VERSION-$n
done
RELEASE=$HOME_DIR/releases/$NAME
KEPT="$(mktemp -d)"                      # of root: the settings before the update
DONE=0
# shellcheck disable=SC2317,SC2329 # called by the trap
clean_up() {
  rm -rf "${KEPT:?}"
  [[ $DONE -eq 1 ]] || rm -rf "${RELEASE:?}"
}
trap clean_up EXIT

info "installing to $PREFIX/releases/$NAME"
install -d -m 0755 "$RELEASE" "$RELEASE/units"
cp -R "$SOURCE_DIR/bin" "$SOURCE_DIR/rackdash" "$SOURCE_DIR/web" "$RELEASE/"
cp "$SOURCE_DIR/README.md" "$SOURCE_DIR/LICENSE" "$RELEASE/"
find "$RELEASE" -name '*.pyc' -type f -delete
find "$RELEASE" -name __pycache__ -type d -empty -delete
chmod -R u=rwX,go=rX "$RELEASE"

# -------------------------------------------------------------------- settings

if [[ ! -d "$DESTDIR$CONFIG_DIR" ]]; then
  if [[ -z "$DESTDIR" ]]; then
    install -d -m 0750 -o "$RUN_USER" -g "$RUN_USER" "$CONFIG_DIR"
  else
    install -d -m 0750 "$DESTDIR$CONFIG_DIR"
  fi
fi

if [[ $TRIAL -eq 1 ]] && ! as_service test -e "$DESTDIR$CONFIG"; then
  as_service test -f "$DESTDIR/etc/rackdash/config.json" \
    || die "nothing is installed yet that could be tried next to; install without --trial"
  info "copying the present settings for the trial"
  for file in config.json access.json; do
    if as_service test -f "$DESTDIR/etc/rackdash/$file"; then
      # shellcheck disable=SC2016 # expanded by the inner shell
      as_service sh -c 'umask 077; cat "$1" > "$2"' \
        sh "$DESTDIR/etc/rackdash/$file" "$DESTDIR$CONFIG_DIR/$file"
    fi
  done
  # The key of the screen opens the installed version only.
  program_as_service key --revoke-kiosk >/dev/null
  PORT=${PORT:-8081} TLS_PORT=${TLS_PORT:-8444}
fi

# What was running until now.
OLD="$(name_of "$CURRENT")"
if [[ ( -z "$OLD" || "$OLD" == v1 ) && $TRIAL -eq 0 && -f "$UNITS/$SERVICE.service" ]]; then
  OLD=v1
  info "keeping version 1 for --rollback"
  install -d -m 0755 "$HOME_DIR/v1" "$HOME_DIR/v1/units"
  for unit in "$SERVICE" "$KIOSK"; do
    [[ ! -f "$UNITS/$unit.service" ]] \
      || install -m 0644 "$UNITS/$unit.service" "$HOME_DIR/v1/units/$unit.service"
  done
  save_config "$HOME_DIR/v1/config.json"
fi
save_config "$KEPT/before.json"

ask_for_key() {                          # ask_for_key <question>; the answer is in KEY
  KEY=""
  [[ -t 0 ]] || return 1
  read -rs -p "$1: " KEY; echo
  [[ -n "$KEY" ]]
}

ARGS=() TOKEN="" FAN_KEY="" KEY=""
[[ -z "$PVE_HOST" ]]   || ARGS+=(--pve "$PVE_HOST")
[[ -z "$PVE_NODE" ]]   || ARGS+=(--node "$PVE_NODE")
[[ -z "$TOKEN_ID" ]]   || ARGS+=(--token-id "$TOKEN_ID")
[[ -z "$FANCTL_URL" ]] || ARGS+=(--fanctl "$FANCTL_URL")
[[ -z "$HA_URL" ]]     || ARGS+=(--homeassistant "$HA_URL")
[[ -z "$PORT" ]]       || ARGS+=(--http-port "$PORT")
[[ -z "$TLS_PORT" ]]   || ARGS+=(--tls-port "$TLS_PORT")

if [[ -n "$TOKEN_FILE" ]]; then
  if [[ "$TOKEN_FILE" == - ]]; then IFS= read -r TOKEN || true; else TOKEN="$(cat "$TOKEN_FILE")"; fi
  [[ -n "$TOKEN" ]] || die "$TOKEN_FILE holds no key"
elif [[ -n "$TOKEN_ID" ]]; then
  ask_for_key "Key of $TOKEN_ID (not shown)" \
    || die "the Proxmox key is missing: run this in a terminal or use --token-file"
  TOKEN=$KEY
fi
[[ -z "$FAN_KEY_FILE" ]] || FAN_KEY="$(cat "$FAN_KEY_FILE")"
[[ -z "$TOKEN" ]]   || ARGS+=(--token-file -)
[[ -z "$FAN_KEY" ]] || ARGS+=(--fan-key-file -)

info "settings in $CONFIG"
# printf is part of the shell, so the keys are never in the list of processes.
printf '%s\n' ${TOKEN:+"$TOKEN"} ${FAN_KEY:+"$FAN_KEY"} \
  | program_as_service configure ${ARGS[@]+"${ARGS[@]}"} || die "the settings were not accepted"
unset TOKEN FAN_KEY KEY
PORT="$(program_as_service ask port)"

# The certificate of the Proxmox server. From now on the key is sent only to a
# server that shows this one.
STATUS=0
if [[ -n "$FINGERPRINT" ]]; then
  program_as_service pin --renew --fingerprint "$FINGERPRINT" || STATUS=2
elif [[ "$(program_as_service ask needs-pin)" == 1 ]]; then
  info "the certificate of the Proxmox server"
  if [[ -t 0 ]]; then
    program_as_service pin --renew || STATUS=$?
  else
    program_as_service pin --renew --yes || STATUS=$?
  fi
fi
if [[ $STATUS -eq 2 ]]; then
  restore_config "$KEPT/before.json"
  die "the certificate was not confirmed; the installed version was not changed"
elif [[ $STATUS -ne 0 ]]; then
  warn "the server does not answer now. Later, run: sudo $SERVICE pin --renew"
fi

# The same for the fan program, before its key is used for the first time.
STATUS=0
if [[ "$(program_as_service ask needs-fan-pin)" == 1 ]]; then
  info "the certificate of the fan program"
  if [[ -t 0 ]]; then
    program_as_service pin --fan --renew || STATUS=$?
  else
    program_as_service pin --fan --renew --yes || STATUS=$?
  fi
  [[ $STATUS -eq 0 ]] || warn "not stored, so no fan can be set from here. Later, run: sudo $SERVICE pin --fan --renew"
fi

# ----------------------------------------------------------------------- units

fill_in() {                              # fill_in <template> <unit>
  sed -e "s|__PREFIX__|$PREFIX|g" -e "s|__CONFIG__|$CONFIG|g" \
      -e "s|__CONFIG_DIR__|$CONFIG_DIR|g" -e "s|__SERVICE__|$SERVICE|g" \
      -e "s|__KIOSK_USER__|$KIOSK_USER|g" -e "s|__KIOSK_UID__|${KIOSK_UID:-}|g" \
      -e "s|__KIOSK_HOME__|${KIOSK_HOME:-}|g" -e "s|__BROWSER__|${BROWSER:-}|g" \
      -e "s|__PORT__|$PORT|g" "$SOURCE_DIR/systemd/$1" > "$RELEASE/units/$2"
  chmod 0644 "$RELEASE/units/$2"
}
fill_in rackdash.service "$SERVICE.service"

# An installed screen is updated without being asked for.
if [[ $TRIAL -eq 0 && -f "$UNITS/$KIOSK.service" ]]; then
  WITH_KIOSK=1
  [[ -n "$KIOSK_USER" ]] || KIOSK_USER="$(sed -n 's/^User=//p' "$UNITS/$KIOSK.service")"
fi
if [[ $WITH_KIOSK -eq 1 ]]; then
  if [[ -z "$KIOSK_USER" ]]; then
    # The console user owns the screen; prefer the classic Pi account, else the
    # first ordinary login account on the device.
    for candidate in pi "${SUDO_USER:-}" "$(getent passwd 1000 | cut -d: -f1)"; do
      if [[ -n "$candidate" && "$candidate" != root ]] && getent passwd "$candidate" >/dev/null; then
        KIOSK_USER="$candidate"; break
      fi
    done
  fi
  [[ -n "$KIOSK_USER" ]] || die "could not work out the desktop user; pass --kiosk-user"
  KIOSK_UID="$(getent passwd "$KIOSK_USER" | cut -d: -f3)" || die "there is no user $KIOSK_USER"
  KIOSK_HOME="$(getent passwd "$KIOSK_USER" | cut -d: -f6)"
  BROWSER="$(command -v chromium-browser || command -v chromium || true)"
  if ! command -v cage >/dev/null || [[ -z "$BROWSER" ]]; then
    warn "the screen needs 'cage' and 'chromium'. Install them and run this again:"
    warn "  sudo apt install -y cage chromium-browser"
    WITH_KIOSK=0
  else
    fill_in rackdash-kiosk.service "$KIOSK.service"
  fi
fi

# ---------------------------------------------------------------------- switch

STATUS=0
program_as_service --check || STATUS=$?
if [[ $STATUS -ge 2 ]]; then
  restore_config "$KEPT/before.json"
  die "the new version cannot use the settings; the installed version was not changed"
elif [[ $STATUS -ne 0 ]]; then
  warn "not every source answered. The installation goes on; the screen shows which."
fi

info "starting version $NAME"
start_version "$NAME"
if ! works "$NAME"; then
  show_log
  warn "version $NAME does not run properly"
  if [[ -n "$OLD" ]]; then
    restore_config "$KEPT/before.json"
    start_version "$OLD"
    works "$OLD" || die "and version $OLD does not start again either; see: journalctl -u $SERVICE"
    die "version $OLD is running again"
  fi
  systemctl disable --now "$SERVICE" >/dev/null 2>&1 || true
  rm -f "${UNITS:?}/${SERVICE:?}.service" "${COMMAND:?}" "${CURRENT:?}"
  systemctl daemon-reload
  die "the installation was undone; the settings were kept in $CONFIG"
fi
DONE=1
[[ -z "$OLD" ]] || link_to "$PREVIOUS" "$OLD"

# Keep this version and the one before. Version 1 is outside and always stays.
for folder in "$HOME_DIR"/releases/*/; do
  folder="$(basename "$folder")"
  [[ "$folder" == "$NAME" || "$folder" == "$(name_of "$PREVIOUS")" ]] \
    || rm -rf "${HOME_DIR:?}/releases/${folder:?}"
done

# ---------------------------------------------------------------------- screen

if [[ $WITH_KIOSK -eq 1 ]]; then
  info "the screen of user $KIOSK_USER gets its own key"
  # In a home folder everything is done as its user, never as root.
  as_kiosk_user mkdir -p "$DESTDIR$KIOSK_HOME/.config/rackdash-kiosk"
  program key --kiosk "$DESTDIR$KIOSK_HOME/.config/rackdash-kiosk/screen.key" \
    --user "$KIOSK_USER" >/dev/null || die "the key of the screen could not be made"
  start_kiosk "$NAME"
elif [[ $TRIAL -eq 0 ]]; then
  start_desktop "$NAME"
fi

# ------------------------------------------------------------------------ done

echo
echo "  Page:      http://127.0.0.1:${PORT}/   (on this device)"
[[ "$(program_as_service ask bind)" =~ ^(127\.|localhost$|::1$) ]] \
  || echo "  Changes:   https://THIS-DEVICE:$(program_as_service ask tls-port)/   (encrypted; the browser warns once)"
echo "  Settings:  $CONFIG"
echo "  Log:       journalctl -u $SERVICE -f"
echo "  Check:     sudo $SERVICE --check"
[[ -z "$OLD" ]] || echo "  Go back:   sudo ./install.sh $([[ $TRIAL -eq 0 ]] || echo '--trial ')--rollback"
if [[ $TRIAL -eq 0 && "$OLD" != v1 && -d "$HOME_DIR/v1" ]]; then
  echo "  Version 1: sudo ./install.sh --version-1"
fi
echo
if [[ "$(program_as_service ask has-token)" != 1 ]]; then
  warn "No Proxmox key is set yet. The README shows how to make a read-only one;"
  warn "then run this again with --pve and --token-id."
fi
if [[ "$(program_as_service ask has-key)" != 1 ]]; then
  echo "  To change something from another device, make a key for it:"
  echo "    sudo $SERVICE key --new"
  echo
fi
