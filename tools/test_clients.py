"""The connection to the servers: identity, redirects, complete answers
(R4, R7, R+1)."""

from __future__ import annotations

import logging
import os
import subprocess
import time

from testkit import (NODE, PVE, FakeServer, certificate, check, folder, pve_answers, refused,
                     settings_file)

from rackdash import fanctl, transport
from rackdash.access import AccessFile, path_for
from rackdash.collector import Collector
from rackdash.proxmox import Proxmox, ProxmoxError

logging.disable(logging.CRITICAL)

SECRET = "demo-pve-secret"


def _client(url, **options):
    return Proxmox(url, "demo@pve!screen", SECRET, timeout=options.pop("timeout", 2.0), **options)


def test_redirects():
    print("connection: redirects are refused (R4)")
    with FakeServer(pve_answers()) as pve, FakeServer({"/x": {"data": []}}) as other:
        for status in (301, 302, 303, 307, 308):
            def redirect(handler, status=status):
                handler.send_response(status)
                handler.send_header("Location", other.url + "/x")
                handler.send_header("Content-Length", "0")
                handler.end_headers()
            pve.modes["*"] = redirect
            refused(f"{status} from Proxmox", ProxmoxError, lambda: _client(pve.url).nodes(),
                    "another address")
            client = fanctl.Fanctl(pve.url, "demo-fan-key", 2.0)
            refused(f"{status} from the fan program", fanctl.FanctlError, client.state, "another address")
            refused(f"{status} to a change", fanctl.FanctlError, lambda: client.manual(1, 50, seconds=60),
                    "another address")
        check("the other address was never contacted", other.requests, [])


def test_certificate():
    print("connection: the certificate is checked before the key is sent (R+1)")
    with folder() as tmp:
        right, wrong = certificate(tmp, "right"), certificate(tmp, "wrong")
        with FakeServer(pve_answers(), tls=right) as pve, FakeServer(pve_answers(), tls=wrong) as fake:
            pin = transport.read_fingerprint(pve.url)
            check("reading the fingerprint sends no request", pve.requests, [])
            shown = subprocess.run(["openssl", "x509", "-noout", "-fingerprint", "-sha256", "-in",
                                    right[0]], capture_output=True, text=True).stdout
            check("it is the one other tools show", transport.show_fingerprint(pin) in shown)
            check("and can be typed in that form",
                  transport.clean_fingerprint(transport.show_fingerprint(pin)), pin)
            check("the right server is accepted", _client(pve.url, fingerprint=pin).nodes()[0]["node"],
                  "pve")
            exc = refused("another certificate is refused", ProxmoxError,
                          lambda: _client(fake.url, fingerprint=pin).nodes(), "different certificate")
            check("the message says what to do", "rackdash pin --renew" in str(exc))
            refused("without a stored fingerprint nothing is sent", ProxmoxError,
                    lambda: _client(fake.url).nodes(), "not been confirmed")
            refused("public authorities, when chosen, do not accept it either", ProxmoxError,
                    lambda: _client(fake.url, verify_tls=True).nodes(), "trusted")
            check("the key never reached the other server", fake.requests, [])

            # Every connection is checked, not only the first.
            client = _client(pve.url, fingerprint=pin)
            client.nodes()
            client.host = fake.url
            refused("checked again on the next connection", ProxmoxError, client.nodes)
            check("still nothing sent", fake.requests, [])

            path = settings_file(tmp, pve=pve.url)
            access = AccessFile(path_for(path))
            c = Collector(path)
            c.sources["node"].poll()
            check("the screen says what is missing",
                  "sudo rackdash pin --renew" in c.snapshot()["proxmox"]["error"])
            access.set_fingerprint(pve.url, pin)
            c.sources["node"].poll()
            check("a stored fingerprint counts without a restart", c.snapshot()["proxmox"]["ok"])
            access.set_fingerprint(fake.url, pin)
            check("it belongs to one address", access.fingerprint(pve.url), "")
            check("only the owner can read the file", oct(os.stat(access.path).st_mode & 0o777), "0o600")


def test_plain_connection():
    print("connection: the key is not sent unencrypted")
    refused("http to another machine", ProxmoxError, lambda: _client("http://192.0.2.10:8006").nodes(),
            "https://")
    refused("a password in the address", ProxmoxError,
            lambda: _client("https://a:b@192.0.2.10:8006").nodes(), "user name")
    refused("no address", ProxmoxError, lambda: _client("https://[broken").nodes(), "address")


def test_incomplete_answers():
    print("connection: incomplete answers (R7)")
    with FakeServer(pve_answers()) as pve:
        client = _client(pve.url)
        pve.modes["*"] = "cut"
        refused("shorter than announced", ProxmoxError, client.nodes, "cut off")

        def chunked(handler):
            handler.send_response(200)
            handler.send_header("Transfer-Encoding", "chunked")
            handler.end_headers()
            handler.wfile.write(b"10\r\n{\"data\"")
        pve.modes["*"] = chunked
        refused("cut off in a block", ProxmoxError, client.nodes, "cut off")

        def unannounced(handler):
            handler.send_response(200)
            handler.end_headers()
            handler.wfile.write(b'{"data": [1, 2')
        pve.modes["*"] = unannounced
        refused("cut off without an announced length", ProxmoxError, client.nodes, "not valid JSON")
        pve.modes["*"] = lambda handler: None
        refused("no answer at all", ProxmoxError, client.nodes)
        pve.modes["*"] = "drip"
        started = time.monotonic()
        refused("one byte at a time", ProxmoxError, _client(pve.url, timeout=0.5).nodes, "1 s")
        check("ends after the deadline", time.monotonic() - started < 3)
        pve.modes.clear()
        pve.answers[PVE + "/nodes"] = {"other": 1}
        refused("the wrong content", ProxmoxError, client.nodes, "unexpected")
        pve.answers[NODE + "/status"] = {"data": []}
        refused("the wrong kind", ProxmoxError, lambda: client.node_status("pve"), "unexpected")
        refused("an unknown path", ProxmoxError, lambda: client.node_status("../../access/users?x="))
        check("a node name stays one part of the path",
              pve.requests[-1][1], "/api2/json/nodes/..%2F..%2Faccess%2Fusers%3Fx%3D/status")


def test_environment_is_ignored():
    print("connection: no detour through a proxy")
    with FakeServer(pve_answers()) as pve, FakeServer() as proxy:
        os.environ["http_proxy"] = os.environ["HTTP_PROXY"] = proxy.url
        try:
            check("answered directly", _client(pve.url).nodes()[0]["node"], "pve")
        finally:
            os.environ.pop("http_proxy", None)
            os.environ.pop("HTTP_PROXY", None)
        check("the proxy saw nothing", proxy.requests, [])


def test_fan_key_is_encrypted():
    print("fans: the key travels encrypted only (13A)")
    with folder() as tmp:
        with FakeServer({"/api/fan/1/override": {"ok": True}, "/api/state": {}},
                        tls=certificate(tmp, "fan")) as safe, FakeServer() as plain:
            pin = transport.read_fingerprint(safe.url)
            stored = {"pin": pin}
            plain.answers = {"/api/state": {"api": 2, "auth": {"secure_port": safe.port}},
                             "/api/fan/1/override": {"ok": True}, "/api/fan/1": {"ok": True}}
            local, transport.is_loopback_host = transport.is_loopback_host, lambda _host: False
            try:
                client = fanctl.Fanctl(plain.url, "demo-fan-key", pin=lambda: stored["pin"])
                refused("before the first answer nothing is sent", fanctl.FanctlError,
                        lambda: client.manual(1, 50, seconds=60), "encrypted address")
                client.state()
                check("ready", client.obstacle(), None)
                client.manual(1, 50, seconds=60)
                check("the key went to the encrypted address only",
                      (safe.saw("demo-fan-key"), plain.saw("demo-fan-key")), (True, False))
                stored["pin"] = ""
                check("without a confirmed certificate the page says what to do",
                      "pin --fan --renew" in (client.obstacle() or ""))
                safe.requests.clear()
                stored["pin"] = "ab" * 32
                refused("another certificate", fanctl.FanctlError, lambda: client.manual(1, 50, seconds=60))
                check("did not get the key", safe.saw("demo-fan-key"), False)
                plain.answers["/api/state"] = {"version": "1.7.1"}
                client.state()
                refused("an answer like that of version 1 does not get the key out",
                        fanctl.FanctlError, lambda: client.resume_curve(1), "encrypted address")
                stored["pin"] = ""
                client.resume_curve(1)
                check("a real version 1 works as before", plain.saw("demo-fan-key"))
            finally:
                transport.is_loopback_host = local
            client = fanctl.Fanctl(safe.url, "", pin=lambda: pin)
            check("an encrypted address in the settings: also for reading", client.state(), {})


def test_missing_sensors():
    print("fans: which sensor no longer answers (version 2 of the fan program)")
    lost = [{"id": "disk:any", "label": "Hottest drive", "since": 1.0, "last": 44.0},
            {"id": "probe:2"}, {"label": 5}, None, "probe:1"]
    check("named by label, else by id", fanctl._missing_names(lost), ["Hottest drive", "probe:2", "probe:1"])
    check("nothing usable is no fault", [fanctl._missing_names(x) for x in (None, {}, "x")], [[], [], []])
