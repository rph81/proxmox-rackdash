"""The service and its command line.

    rackdash                     run the service
    rackdash --check             ask every source once and print the answers
    rackdash key --new           make the key for changes
    rackdash key --kiosk FILE    make the key of the built-in touchscreen
    rackdash pin --show          the stored and the present Proxmox certificate
    rackdash pin --renew         store the present one after confirmation
    rackdash pin --fan --renew   the same for the fan program
    rackdash certificate         the certificate of this dashboard
    rackdash configure ...       write settings (used by the installer)
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import signal
import sys
import threading
import time

from . import (__version__, certificate, config as config_module, desktop, fanctl, files, guard,
               transport, watchdog)
from .access import AccessFile, path_for
from .collector import Collector
from .httpd import make_server, serve_forever
from .settings import Settings, SettingsError

DEFAULT_CONFIG_PATH = "/etc/rackdash/config.json"
BIND_RETRY_SECONDS = 5.0
LOG = logging.getLogger("rackdash")

# What `--check` and the installer tell apart.
OK, NO_ANSWER, BROKEN = 0, 1, 2


class _JournalFormatter(logging.Formatter):
    """The journal adds the time itself and reads the severity from `<n>`."""

    LEVELS = {"DEBUG": 7, "INFO": 6, "WARNING": 4, "ERROR": 3, "CRITICAL": 2}

    def format(self, record):
        prefix = f"<{self.LEVELS.get(record.levelname, 6)}>"
        return "\n".join(prefix + line for line in super().format(record).splitlines())


def _setup_logging(level: str) -> None:
    handler = logging.StreamHandler()
    if os.environ.get("JOURNAL_STREAM"):
        handler.setFormatter(_JournalFormatter("%(name)s: %(message)s"))
    else:
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    logging.basicConfig(level=getattr(logging, level.upper()), handlers=[handler])


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------

def _check(config_path: str) -> int:
    """Ask every source once. Nothing is written."""
    collector = Collector(config_path, read_only=True)
    cfg = collector.config
    print(f"settings: {config_path}")
    if collector.settings.warning:
        print(f"  ERROR  {collector.settings.warning}")
        return BROKEN
    print(f"Proxmox:  {cfg['proxmox']['host'] or '(not set)'} "
          f"as {cfg['proxmox']['token_id'] or '(no key name)'}")
    print(f"fans:     {cfg['fanctl']['url'] or '(not set)'}")
    for source in collector.sources.values():
        if source.enabled:
            source.poll()
    snapshot = collector.snapshot()
    for name, report in snapshot["sources"].items():
        if report["enabled"]:
            print(f"  {'ok   ' if report['ok'] else 'ERROR'}  {report['label']:<18}"
                  f"{report['error'] or _summary(name, snapshot)}")
    for sensor in snapshot["temps"]["sensors"]:
        value = sensor["value"]
        reading = f"{value:.1f} °C" if isinstance(value, (int, float)) else "no value"
        print(f"         {reading:>9}  {sensor['label']}  [{', '.join(sensor['fans']) or '-'}]")
    return OK if snapshot["status"]["level"] == "ok" else NO_ANSWER


def _summary(name: str, snapshot: dict) -> str:
    system, temps = snapshot["system"], snapshot["temps"]
    return {
        "node": lambda: f"{system['node']}, {system['cpus']} threads, CPU {system['cpu']:.0f} %, "
                        f"memory {system['memory']['percent']:.0f} %",
        "guests": lambda: str(len(snapshot["guests"])),
        "storage": lambda: f"{len(snapshot['storage'])} pools",
        "disks": lambda: str(len(snapshot["disks"])),
        "version": lambda: snapshot["proxmox"]["version"],
        "fan": lambda: f"version {temps['version'] or '?'}, exchange format {temps['api']}",
    }.get(name, lambda: "")()


def _key(args) -> int:
    access = AccessFile(path_for(args.config))
    if args.revoke_kiosk:
        access.set_kiosk_hash(None)
        print("The key of the touchscreen no longer works.")
        return OK
    key = guard.new_key()
    if args.kiosk:
        if os.geteuid() == 0 and not args.user:
            print("Say whose touchscreen it is: --user NAME", file=sys.stderr)
            return BROKEN
        # The file first: without it the stored hash would be of no use.
        try:
            with files.acting_as(args.user):
                files.write_private(args.kiosk, key + "\n")
        except (KeyError, OSError) as exc:
            print(f"The key could not be written to {args.kiosk}: {exc}", file=sys.stderr)
            return BROKEN
        access.set_kiosk_hash(guard.hash_key(key))
        print(f"The touchscreen has a new key in {args.kiosk}. "
              "Restart it: sudo systemctl restart rackdash-kiosk")
        return OK
    access.set_key_hash(guard.hash_key(key))
    print("The new RackDash key. It is shown only this once; an earlier key no longer works.\n")
    print(f"    {key}\n")
    print("Enter it on a phone or computer before changing something there.\n"
          "The touchscreen on this device has its own.")
    return OK


def _desktop(args) -> int:
    """For the installer: a browser started by the desktop gets the key, too."""
    for entry in args.people:
        user, _, home = entry.partition(":")
        if not home.startswith("/") or re.search(r"\s", home):
            continue
        try:
            found = desktop.update(home, user, None if args.remove else args.port, args.root)
            if found and not args.remove:
                desktop.ensure_key(AccessFile(path_for(args.config)),
                                   os.path.join(args.root + home, desktop.KEY), user)
        except (KeyError, OSError) as exc:
            print(f"The start of the touchscreen could not be changed: {exc}", file=sys.stderr)
            return BROKEN
        if found:
            for path, changed in found:
                print("changed" if changed else "ready", path)
            return OK
    return OK


COMPARE = """Compare it with the one Proxmox shows: in its web page under the server >
System > Certificates (pveproxy-ssl.pem if there is one, otherwise pve-ssl.pem)."""


COMPARE_FAN = """Compare it with the one that this command shows on the server of the fan
program: sudo corsair-fanctl web"""


def _fan_address(url: str) -> str:
    """The encrypted address of the fan program, "" when it has none."""
    scheme, host, _port, _path = transport.split_base(url)
    if scheme == "https":
        return url
    port = fanctl.secure_port(transport.request_json(url, "/api/state"))
    return fanctl.secure_address(host, port) if port else ""


def _pin(args) -> int:
    server = "fanctl" if args.fan else "proxmox"
    host = Settings(args.config, read_only=True).config[server]["url" if args.fan else "host"]
    access = AccessFile(path_for(args.config))
    if not host:
        print(f"The address of {'the fan program' if args.fan else 'Proxmox'} is not set.",
              file=sys.stderr)
        return BROKEN
    stored = access.fingerprint(host, server)
    try:
        address = _fan_address(host) if args.fan else host
        if not address:
            print("The fan program has no encrypted address: it is version 1, or it cannot "
                  "offer one now.", file=sys.stderr)
            return NO_ANSWER
        present = transport.read_fingerprint(address)
    except transport.TransportError as exc:
        present = ""
        print(f"{host} did not show a certificate: {exc}", file=sys.stderr)

    print(f"Server:   {host}")
    print(f"Stored:   {transport.show_fingerprint(stored) if stored else 'none'}")
    print(f"Present:  {transport.show_fingerprint(present) if present else 'unknown'}")
    if not args.renew:
        return OK if stored and stored == present else NO_ANSWER
    if not present:
        return NO_ANSWER
    if args.fingerprint is not None:
        if transport.clean_fingerprint(args.fingerprint) != present:
            print("This is not the expected certificate. Nothing was stored.", file=sys.stderr)
            return BROKEN
    elif stored == present:
        print("Nothing to do.")
        return OK
    elif not args.yes:
        print("\n" + (COMPARE_FAN if args.fan else COMPARE))
        if not sys.stdin.isatty():
            print("Run this in a terminal to confirm it, or give --fingerprint.", file=sys.stderr)
            return BROKEN
        if input("Is this the certificate of your server? [y/N] ").strip().lower() \
                not in ("y", "yes"):
            print("Nothing was stored.")
            return BROKEN
    access.set_fingerprint(host, present, server)
    print("Stored. The key is sent only to a server with this certificate.")
    return OK


def _certificate(args) -> int:
    # As in the service: /etc/rackdash belongs to /var/lib/rackdash.
    name = os.path.basename(os.path.dirname(os.path.abspath(args.config)))
    digits = certificate.fingerprint(args.state_dir or os.path.join("/var/lib", name))
    port = Settings(args.config, read_only=True).config["http"]["tls_port"]
    print(f"Port of the encrypted address: {port}\nSHA-256: "
          + (certificate.show(digits) if digits else "none yet; the service makes it at its start"))
    return OK if digits else NO_ANSWER


def _read_secret(source: str) -> str:
    """A key from a file, or from the standard input with `-`."""
    if source == "-":
        text = sys.stdin.readline()
    else:
        with open(source, encoding="utf-8") as handle:
            text = handle.read()
    text = text.strip()
    if not text or len(text.split()) != 1:
        raise ValueError("the key must be one line without spaces")
    return text


def _configure(args) -> int:
    try:
        secret = _read_secret(args.token_file) if args.token_file else None
        fan_key = _read_secret(args.fan_key_file) if args.fan_key_file else None
    except (OSError, ValueError) as exc:
        print(f"The key could not be read: {exc}", file=sys.stderr)
        return BROKEN

    def apply(current: dict) -> dict:
        patch: dict = {"proxmox": {}, "fanctl": {}, "http": {}}
        for section, field, value in (
                ("proxmox", "host", args.pve), ("proxmox", "node", args.node),
                ("proxmox", "token_id", args.token_id), ("proxmox", "token_secret", secret),
                ("fanctl", "url", args.fanctl), ("http", "port", args.port),
                ("http", "tls_port", args.tls_port)):
            if value is not None:
                patch[section][field] = value
        if args.homeassistant is not None:
            patch["homeassistant"] = {"url": args.homeassistant}
        changed = config_module.merge(current, patch)
        if fan_key is not None:
            changed["fanctl"]["token"] = fan_key
        elif changed["fanctl"]["url"] != current["fanctl"]["url"]:
            changed["fanctl"]["token"] = ""      # the stored key is for the old address
        return changed

    settings = Settings(args.config)
    if settings.warning:
        print(f"Note: {settings.warning}", file=sys.stderr)
    if not os.path.exists(args.config) or apply(settings.config) != settings.config:
        try:
            settings.change(apply)
        except SettingsError as exc:
            print(exc, file=sys.stderr)
            return BROKEN
    cfg = settings.config
    print(f"  Proxmox:        {cfg['proxmox']['host'] or '(not set)'}")
    print(f"  Fan program:    {cfg['fanctl']['url'] or '(not set)'}")
    print(f"  Home Assistant: {cfg['homeassistant']['url'] or '(not set)'}")
    print(f"  Ports:          {cfg['http']['port']} for viewing, "
          f"{cfg['http']['tls_port']} encrypted")
    return OK


def _ask(args) -> int:
    """Small questions of the installer, answered from the settings."""
    cfg = Settings(args.config, read_only=True).config
    pve, fan = cfg["proxmox"], cfg["fanctl"]
    print({
        "port": cfg["http"]["port"],
        "tls-port": cfg["http"]["tls_port"],
        "needs-fan-pin": int(bool(fan["enabled"] and fan["url"]) and not transport.is_loopback_host(
            transport.split_base(fan["url"])[1])
            and not AccessFile(path_for(args.config)).fingerprint(fan["url"], "fanctl")),
        "bind": cfg["http"]["bind"],
        "has-token": int(bool(pve["host"] and pve["token_id"] and pve["token_secret"])),
        "needs-pin": int(pve["host"].startswith("https://") and not pve["verify_tls"]
                         and not AccessFile(path_for(args.config)).fingerprint(pve["host"])),
        "has-key": int(bool(AccessFile(path_for(args.config)).key_hash())),
    }[args.what])
    return OK


def _health(args) -> int:
    """Wait until the running service reports that it works."""
    http = Settings(args.config, read_only=True).config["http"]
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(http["bind"], http["bind"])
    host = f"[{host}]" if ":" in host else host
    base, deadline = f"http://{host}:{http['port']}", time.monotonic() + args.wait
    reason = "no answer"
    while True:
        try:
            answer = transport.request_json(base, "/healthz", timeout=3.0)
            version = answer.get("version") if isinstance(answer, dict) else None
            if args.expect in (None, version):
                print(f"version {version} works on {base}")
                return OK
            reason = f"version {version} answered instead of {args.expect}"
        except transport.TransportError as exc:
            reason = str(exc)
        if time.monotonic() >= deadline:
            print(f"{base}: {reason}", file=sys.stderr)
            return BROKEN
        time.sleep(0.5)


# --------------------------------------------------------------------------
# the service
# --------------------------------------------------------------------------

def _serve(args) -> int:
    collector = Collector(args.config)
    bind = args.bind or collector.config["http"]["bind"]
    port = args.port or collector.config["http"]["port"]
    done = threading.Event()

    def _handle_signal(signum, _frame):
        LOG.info("received %s, shutting down", signal.Signals(signum).name)
        done.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    collector.start()
    server = web = None

    def problem() -> str | None:
        if web is None or not web.is_alive():
            return "the web server does not run"
        return server.heartbeat.problem() or collector.problem()

    guardian = watchdog.Watchdog(problem)
    try:
        while server is None and not done.is_set():
            try:
                server = make_server(collector, bind, port, health=problem,
                                     state_dir=os.environ.get("STATE_DIRECTORY") or None,
                                     tls_port=args.tls_port)
            except OSError as exc:
                LOG.error("cannot listen on %s:%s: %s; trying again in %g s",
                          bind, port, exc, BIND_RETRY_SECONDS)
                done.wait(BIND_RETRY_SECONDS)
        if server is not None:
            web = serve_forever(server)
            LOG.info("version %s, listening on http://%s:%s/", __version__, bind, port)
            if server.encrypted:
                server.encrypted.start()
            watchdog.notify("READY=1")
            guardian.start()
            done.wait()
    finally:
        watchdog.notify("STOPPING=1")
        guardian.stop()
        if server is not None:
            if server.encrypted:
                server.encrypted.stop()
            server.shutdown()
            server.server_close()
        collector.stop()
    LOG.info("stopped")
    return OK


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rackdash", description="Proxmox dashboard for a rack-mounted touchscreen.")
    parser.add_argument("-c", "--config", default=DEFAULT_CONFIG_PATH,
                        help=f"settings file (default: {DEFAULT_CONFIG_PATH})")
    parser.add_argument("--bind", help="listen on this address instead of the one in the settings")
    parser.add_argument("--port", type=int, help="listen on this port instead")
    parser.add_argument("--tls-port", type=int, help="the same for the encrypted address")
    parser.add_argument("--log-level", default="info",
                        choices=["debug", "info", "warning", "error"])
    parser.add_argument("--check", action="store_true",
                        help="ask every source once, print the answers and exit")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="command")

    key = commands.add_parser("key", help="the key for changes")
    which = key.add_mutually_exclusive_group(required=True)
    which.add_argument("--new", action="store_true", help="make a new key and show it once")
    which.add_argument("--kiosk", metavar="FILE",
                       help="make the key of the built-in touchscreen and write it to this file")
    key.add_argument("--user", help="with --kiosk: the user the touchscreen runs as")
    which.add_argument("--revoke-kiosk", action="store_true",
                       help="the key of the touchscreen stops working")
    key.set_defaults(run=_key)

    own = commands.add_parser("certificate", help="the certificate of this dashboard")
    own.add_argument("--state-dir", help=argparse.SUPPRESS)
    own.set_defaults(run=_certificate)

    pin = commands.add_parser("pin", help="the certificate of Proxmox or of the fan program")
    pin.add_argument("--fan", action="store_true", help="that of the fan program")
    what = pin.add_mutually_exclusive_group(required=True)
    what.add_argument("--show", action="store_true", help="show the stored and the present one")
    what.add_argument("--renew", action="store_true", help="store the present one")
    pin.add_argument("--fingerprint", help="store it only if it is this one (SHA-256)")
    pin.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    pin.set_defaults(run=_pin)

    configure = commands.add_parser("configure", help="write settings (used by the installer)")
    configure.add_argument("--pve", help="address of the Proxmox server")
    configure.add_argument("--node", help="node name")
    configure.add_argument("--token-id", help="name of the Proxmox key")
    configure.add_argument("--token-file", help="file with the Proxmox key, or - for the input")
    configure.add_argument("--fanctl", help="address of the fan program")
    configure.add_argument("--fan-key-file", help="file with the key of the fan program, or -")
    configure.add_argument("--homeassistant", help="address of a Home Assistant dashboard")
    # Its own name: the top-level --port only overrides, this one is stored.
    configure.add_argument("--http-port", dest="port", type=int, help="port of this dashboard")
    configure.add_argument("--tls-port", type=int, help="port of its encrypted address")
    configure.set_defaults(run=_configure)

    ask = commands.add_parser("ask")
    ask.add_argument("what", choices=["port", "tls-port", "bind", "has-token", "needs-pin",
                                     "needs-fan-pin", "has-key"])
    ask.set_defaults(run=_ask)

    screen = commands.add_parser("desktop")
    screen.add_argument("--remove", action="store_true")
    screen.add_argument("--screen-port", dest="port", type=int, default=8080)
    screen.add_argument("--root", default="")
    screen.add_argument("people", nargs="*", metavar="USER:HOME")
    screen.set_defaults(run=_desktop)

    health = commands.add_parser("health")
    health.add_argument("--wait", type=float, default=0.0)
    health.add_argument("--expect")
    health.set_defaults(run=_health)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    _setup_logging("error" if args.check or args.command else args.log_level)
    if args.command:
        try:
            return args.run(args)
        except PermissionError as exc:
            print(f"Not allowed: {exc}. Use sudo.", file=sys.stderr)
            return BROKEN
    return _check(args.config) if args.check else _serve(args)


if __name__ == "__main__":
    sys.exit(main())
