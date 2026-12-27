"""One careful HTTP request, shared by the Proxmox and the fan control client.

The standard `urllib` opener is convenient but does three things a program
that carries access keys must not do: it follows redirects and sends the key
along, it obeys proxy variables from the environment, and it offers no moment
between "the connection is encrypted" and "the key has been sent" in which the
identity of the server could be checked.  This module does one request over one
new connection, in this order:

1. connect, with a deadline for the whole exchange;
2. encrypt, and compare the certificate with the stored fingerprint;
3. only then send the request, which may carry a key;
4. read the complete answer, and refuse it when it is shorter than announced.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import ipaddress
import json
import re
import socket
import ssl
import threading
from urllib.parse import urlsplit

MAX_ANSWER = 16 * 1024 * 1024


class TransportError(RuntimeError):
    """The request failed. `kind` says how, for callers that react to it."""

    def __init__(self, kind: str, message: str, status: int | None = None):
        super().__init__(message)
        self.kind = kind
        self.status = status


def is_loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def split_base(url: str) -> tuple:
    """(scheme, host, port, path) of a base address, or `TransportError`."""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError as exc:
        raise TransportError("address", f"{url} is not a valid address") from exc
    if parts.scheme not in ("http", "https") or not host:
        raise TransportError("address", f"{url} is not a valid address")
    if parts.username is not None or parts.password is not None:
        raise TransportError("address", "the address must not contain a user name or password")
    return parts.scheme, host, port or (443 if parts.scheme == "https" else 80), \
        parts.path.rstrip("/")


# --------------------------------------------------------------------------
# certificate fingerprints
# --------------------------------------------------------------------------

def clean_fingerprint(text) -> str:
    """64 lower-case hex digits, or "" when `text` is not a SHA-256 fingerprint."""
    if not isinstance(text, str):
        return ""
    digits = re.sub(r"[:\s]", "", text).lower()
    return digits if re.fullmatch(r"[0-9a-f]{64}", digits) else ""


def show_fingerprint(digits: str) -> str:
    """The notation Proxmox uses, so the two can be compared by eye."""
    upper = digits.upper()
    return ":".join(upper[i:i + 2] for i in range(0, len(upper), 2))


def _context(verify: bool) -> ssl.SSLContext:
    context = ssl.create_default_context()
    if not verify:
        # Proxmox signs its own certificate, so no authority can vouch for it.
        # The stored fingerprint, compared below, takes that place.
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def _connect(host: str, port: int, timeout: float) -> socket.socket:
    try:
        return socket.create_connection((host, port), timeout=timeout)
    except TimeoutError as exc:
        raise TransportError("timeout", f"no answer within {timeout:g} s") from exc
    except (OSError, UnicodeError) as exc:
        reason = getattr(exc, "strerror", None) or str(exc)
        raise TransportError("unreachable", f"no connection ({reason})") from exc


def _encrypt(raw: socket.socket, host: str, verify: bool, watch=None) -> ssl.SSLSocket:
    try:
        encrypted = _context(verify).wrap_socket(raw, server_hostname=host,
                                                 do_handshake_on_connect=False)
        if watch is not None:
            watch(encrypted)
        encrypted.do_handshake()
        return encrypted
    except ssl.SSLCertVerificationError as exc:
        raise TransportError("identity", "the certificate was not issued by a trusted "
                                         f"authority ({exc.verify_message})") from exc
    except TimeoutError as exc:
        raise TransportError("timeout", "no answer while setting up encryption") from exc
    except (ssl.SSLError, OSError) as exc:
        raise TransportError("unreachable", f"no encrypted connection ({exc})") from exc


def _fingerprint(encrypted: ssl.SSLSocket) -> str:
    return hashlib.sha256(encrypted.getpeercert(binary_form=True) or b"").hexdigest()


def read_fingerprint(url: str, timeout: float = 8.0) -> str:
    """The fingerprint the server shows now. No key and no request is sent."""
    scheme, host, port, _path = split_base(url)
    if scheme != "https":
        raise TransportError("address", f"{url} is not encrypted, so it has no certificate")
    raw = _connect(host, port, timeout)
    try:
        encrypted = _encrypt(raw, host, verify=False)
        try:
            return _fingerprint(encrypted)
        finally:
            encrypted.close()
    finally:
        raw.close()


# --------------------------------------------------------------------------
# the request
# --------------------------------------------------------------------------

class _Deadline:
    """Ends an exchange that takes too long as a whole.

    A socket timeout starts again with every byte, so a server that sends one
    byte every few seconds could occupy a reader for ever.
    """

    def __init__(self, seconds: float):
        self.expired = False
        self._socket: socket.socket | None = None
        self._timer = threading.Timer(seconds, self._expire)
        self._timer.daemon = True

    def _expire(self) -> None:
        self.expired = True
        try:
            socket.socket.shutdown(self._socket, socket.SHUT_RDWR)
        except (OSError, TypeError):
            pass

    def watch(self, connection: socket.socket) -> None:
        self._socket = connection

    def start(self, connection: socket.socket) -> None:
        self._socket = connection
        self._timer.start()

    def cancel(self) -> None:
        self._timer.cancel()


def request_json(base: str, path: str, *, method: str = "GET", headers: dict | None = None,
                 body: dict | None = None, timeout: float = 8.0, verify: bool = True,
                 fingerprint: str = ""):
    """Send one request to `base` + `path` and return the parsed JSON answer.

    `fingerprint` is the only certificate that is accepted, when it is given.
    A redirect is an error: the key belongs to this server and to no other.
    """
    scheme, host, port, prefix = split_base(base)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    send = {"Accept": "application/json", "Connection": "close", **(headers or {})}
    if data is not None:
        send["Content-Type"] = "application/json"

    deadline = _Deadline(timeout * 2)
    connection = _connect(host, port, timeout)
    deadline.start(connection)
    try:
        if scheme == "https":
            connection = _encrypt(connection, host, verify, deadline.watch)
            if fingerprint and not hmac.compare_digest(_fingerprint(connection), fingerprint):
                raise TransportError(
                    "identity", "the server shows a different certificate than the stored one")
        return _exchange(connection, host, port, method, prefix + path, data, send)
    except TransportError as exc:
        if deadline.expired:
            raise TransportError("timeout", f"no complete answer within {timeout * 2:g} s") \
                from exc
        raise
    finally:
        deadline.cancel()
        connection.close()


def _exchange(connection, host, port, method, path, data, headers):
    client = http.client.HTTPConnection(host, port)
    client.sock = connection
    client.auto_open = 0          # never open a second, unchecked connection
    try:
        client.request(method, path, body=data, headers=headers)
        response = client.getresponse()
        if 300 <= response.status < 400:
            raise TransportError("redirect", "the server pointed to another address; "
                                             "this is refused", response.status)
        raw = _read_all(response)
    except TimeoutError as exc:
        raise TransportError("timeout", "the answer did not arrive in time") from exc
    except http.client.InvalidURL as exc:
        raise TransportError("address", "the address contains invalid characters") from exc
    except ValueError as exc:
        raise TransportError("address", "the key contains characters that cannot be sent") \
            from exc
    except http.client.HTTPException as exc:
        raise TransportError("short", "the answer was cut off or malformed") from exc
    except OSError as exc:
        raise TransportError("unreachable", f"the connection ended early ({exc})") from exc
    if response.status >= 400:
        raise TransportError("status", _reason(raw) or f"error {response.status}",
                             response.status)
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise TransportError("format", "the answer is not valid JSON") from exc


def _read_all(response) -> bytes:
    """The whole body. `read(n)` reports a missing rest only for chunked
    answers, so the announced length is compared here."""
    announced = response.length
    parts, size = [], 0
    while True:
        part = response.read(65536)
        if not part:
            break
        size += len(part)
        if size > MAX_ANSWER:
            raise TransportError("format", "the answer is too large")
        parts.append(part)
    if announced is not None and size != announced:
        raise TransportError("short", f"the answer was cut off after {size} of {announced} bytes")
    return b"".join(parts)


def _reason(raw: bytes) -> str:
    """The explanation in a JSON error answer, shortened to one line."""
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return ""
    text = payload.get("error") or payload.get("message") if isinstance(payload, dict) else None
    return " ".join(text.split())[:200] if isinstance(text, str) else ""
