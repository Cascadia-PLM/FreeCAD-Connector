"""Loopback JSON-RPC transport for the Cascadia CAD Bridge - pure stdlib, no FreeCAD, no Qt.

The wire contract (protocol 1), all of which is unit-tested under plain Python:

    POST /rpc      Authorization: Bearer <token>
    {"id": <any JSON>, "method": "<name>", "params": {...}, "timeoutMs": <n>}
 -> {"id": <echo>, "ok": true, "result": {...}}
  | {"id": <echo>, "ok": false, "error": {"code": "<code>", "message": "<text>"}}

A well-formed, authorised request is always answered with HTTP 200 and one of
those two envelopes (error codes: ``unknown_method``, ``invalid_params``,
``not_found``, ``not_saved``, ``failed``, ``busy``, ``timeout``). ``params``
may be left out; ``timeoutMs`` (optional, 1 s .. 10 min, two minutes by
default) is how long the call may wait for FreeCAD's GUI thread and run on it.
The two ways of running out of that time are kept apart, because they leave
the caller in different places: ``busy`` means FreeCAD never got to the call -
it was cancelled, nothing changed, and its error carries ``waitingOn`` when the
reason is known - while ``timeout`` means the call started and is still
running, so what it has done by now is unknown. Everything else is refused in
the same error shape, without an id, checked in this order:

    403 forbidden           an Origin header, or a Host that is not 127.0.0.1:<port> / localhost:<port>
    401 unauthorized        no token, or the wrong one
    404 unknown_endpoint    any path but /rpc
    405 method_not_allowed  any verb but POST
    400 invalid_request     no usable Content-Length (a chunked body has none)
    413 payload_too_large   a body over 1 MiB
    400 invalid_request     a body that is not a JSON object naming a "method"

Security model: the socket is bound to 127.0.0.1 and every request must carry
the per-launch token from the discovery file, which only this user can read.
A browser page can reach loopback but can never read that file; requests with
an ``Origin`` header or a foreign ``Host`` (DNS rebinding) are refused before
the token is even looked at, and no CORS header is ever sent.

Threading: HTTP runs on daemon threads and FreeCAD is main-thread only, so a
handler never runs a method itself. It hands the call to a ``Dispatcher`` and
blocks for the outcome. ``QueueDispatcher`` is the real one (``pump.GuiPump``
drains it from a QTimer on the GUI thread); ``InlineDispatcher`` serves tests.
"""
from __future__ import annotations

import datetime
import hmac
import json
import os
import queue
import secrets
import socket
import socketserver
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence, Tuple

from ..plm.logger import Logger

PROTOCOL_VERSION = 1
HOST = "127.0.0.1"
PORT_RANGE = range(27930, 27946)  # 27930..27945: the first free one is taken
DISCOVERY_FILE_NAME = "connector.json"

MAX_BODY_BYTES = 1024 * 1024
DEFAULT_TIMEOUT_S = 120.0
MIN_TIMEOUT_MS = 1000
MAX_TIMEOUT_MS = 600000

# How much of a refused request's body is read off before answering (see _Handler._reject).
_MAX_DISCARD_BYTES = 8 * MAX_BODY_BYTES
# Outcomes that are ordinary control flow for the bridge - not worth a warning in the log.
_ROUTINE_CODES = ("not_found", "not_saved")

Method = Callable[[Dict[str, Any]], Any]


class RpcError(Exception):
    """A failure the caller is told about: ``{"ok": false, "error": {code, message}}`` on HTTP 200.

    Codes: ``unknown_method``, ``invalid_params``, ``not_found`` (no open document matches),
    ``not_saved`` (the document has no file on disk), ``failed`` (FreeCAD refused or raised).
    ``busy`` and ``timeout`` are the dispatcher's (``DispatchBusy``, ``DispatchTimeout``).
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class DispatchBusy(Exception):
    """The dispatching thread never got to the call within its deadline (RPC code ``busy``): it was
    cancelled and will not run. ``waiting_on`` is what kept that thread away, when it is known."""

    def __init__(self, message: str, waiting_on: Optional[str] = None) -> None:
        super().__init__(message)
        self.waiting_on = waiting_on


class DispatchTimeout(Exception):
    """The call started and did not finish within its deadline (RPC code ``timeout``): it is still
    running, and whatever it does to a document it does after its caller was told."""


# ----------------------------------------------------------------------
# Dispatchers: where a method body actually runs
# ----------------------------------------------------------------------

class Dispatcher(Protocol):
    """Runs ``fn`` where FreeCAD may be touched and returns - or raises - its outcome."""

    def call(self, fn: Callable[[], Any], timeout_s: float) -> Any: ...


class InlineDispatcher:
    """Runs each call on the calling thread: for tests, where there is no GUI thread to hand over to."""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def call(self, fn: Callable[[], Any], timeout_s: float) -> Any:
        with self._lock:  # one call at a time, as on the GUI thread
            return fn()


_PENDING, _RUNNING, _DONE, _CANCELLED = range(4)


class _Call:
    """One queued call: pending -> running -> done, or pending -> cancelled. The lock makes
    "its caller gave up" and "the draining thread started it" mutually exclusive."""

    def __init__(self, fn: Callable[[], Any]) -> None:
        self.fn = fn
        self.state = _PENDING
        self.lock = threading.Lock()
        self.finished = threading.Event()
        self.result: Any = None
        self.error: Optional[BaseException] = None


class QueueDispatcher:
    """Hands calls from the HTTP threads to whichever thread calls ``drain()``.

    ``call()`` blocks its (HTTP) thread until ``drain()`` - the GUI thread, in FreeCAD - has run the
    call or the deadline passes. A call still waiting at its deadline is cancelled and later skipped:
    its caller was told ``busy``, so it must never run late and change a document behind the
    bridge's back. One that had started by then cannot be stopped; its caller is told ``timeout``.
    """

    def __init__(self) -> None:
        self._queue: "queue.Queue[_Call]" = queue.Queue()
        self._draining = False
        self._closed = False
        # Why drain() is not being called right now (the pump sets it) - only used to explain a timeout.
        self.waiting_on: Optional[str] = None

    def call(self, fn: Callable[[], Any], timeout_s: float) -> Any:
        if self._closed:
            raise RpcError("failed", "The connector is shutting down.")
        call = _Call(fn)
        self._queue.put(call)
        if self._closed:  # close() ran between the check and the put: nobody is left to drain this one
            self.close()
        if not call.finished.wait(timeout_s):
            with call.lock:
                if call.state == _PENDING:
                    call.state = _CANCELLED
                    waiting_on = self.waiting_on
                    why = f" ({waiting_on})" if waiting_on else ""
                    raise DispatchBusy(f"FreeCAD did not get to the call within {timeout_s:g} s{why}; "
                                       "it was cancelled and will not run.", waiting_on)
                if call.state == _RUNNING:
                    raise DispatchTimeout(f"The call did not finish within {timeout_s:g} s and is still "
                                          "running in FreeCAD.")
                # else: it finished between the wait and the lock - deliver it
        if call.error is not None:
            raise call.error
        return call.result

    def idle(self) -> bool:
        """Nothing is waiting to be run."""
        return self._queue.empty()

    def drain(self, budget_s: float = 0.1) -> None:
        """Run queued calls on the calling thread, for about ``budget_s`` at most per visit.

        Not re-entrant on purpose: FreeCAD spins the event loop inside long operations (its progress
        bar) and inside modal prompts, so a pump tick can arrive while a call is still running. That
        tick returns at once - calls never nest.
        """
        if self._draining:
            return
        self._draining = True
        try:
            give_way_at = time.monotonic() + budget_s
            while True:
                try:
                    call = self._queue.get_nowait()
                except queue.Empty:
                    return
                with call.lock:
                    if call.state != _PENDING:  # its caller timed out while it waited: skip, never run late
                        continue
                    call.state = _RUNNING
                try:
                    call.result = call.fn()
                except BaseException as ex:  # noqa: BLE001 - everything is delivered to the HTTP thread
                    call.error = ex
                with call.lock:
                    call.state = _DONE
                call.finished.set()
                if time.monotonic() >= give_way_at:
                    return  # let the UI breathe; the next visit carries on
        finally:
            self._draining = False

    def close(self) -> None:
        """Fail whatever is still queued (FreeCAD is quitting) instead of letting the callers time out."""
        self._closed = True
        while True:
            try:
                call = self._queue.get_nowait()
            except queue.Empty:
                return
            with call.lock:
                if call.state != _PENDING:
                    continue
                call.state = _CANCELLED
                call.error = RpcError("failed", "The connector is shutting down.")
            call.finished.set()


# ----------------------------------------------------------------------
# Discovery file: how the bridge finds the port and the token
# ----------------------------------------------------------------------

def utc_now_iso() -> str:
    """ISO-8601 UTC with milliseconds and a ``Z`` - the shape JavaScript's ``toISOString()`` produces."""
    now = datetime.datetime.now(datetime.timezone.utc)
    return now.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def discovery_payload(port: int, token: str, version: str, freecad_version: str) -> Dict[str, Any]:
    return {"protocol": PROTOCOL_VERSION, "port": port, "token": token, "pid": os.getpid(),
            "version": version, "freecadVersion": freecad_version, "startedAt": utc_now_iso()}


def write_discovery_file(path: str, payload: Mapping[str, Any]) -> None:
    """Publish ``payload`` at ``path``. Atomic (temp file + ``os.replace``) so the bridge never reads
    half a file, and 0600 where the OS has modes: the token in it is the whole authentication."""
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        try:
            os.chmod(tmp, 0o600)  # the mode above is ignored when a stale temp file already existed
        except OSError:
            pass
        _replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _replace(tmp: str, path: str) -> None:
    """``os.replace`` with a few retries: on Windows a reader or a virus scanner holding the old file
    open for a moment makes the replace fail with PermissionError."""
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.05)


def read_discovery_file(path: str) -> Optional[Dict[str, Any]]:
    """What is published at ``path``, or None when there is no readable discovery file there."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            current = json.load(f)
    except (OSError, ValueError):
        return None
    return current if isinstance(current, dict) else None


def remove_discovery_file(path: str, pid: int) -> bool:
    """Remove the file only while it still advertises ``pid``: a second FreeCAD started later has
    replaced it with its own, and that one must stay discoverable. True when it was removed."""
    current = read_discovery_file(path)
    if current is None or current.get("pid") != pid:
        return False
    try:
        os.remove(path)
    except OSError:
        return False
    return True


def port_answers(port: Any, timeout_s: float = 0.2) -> bool:
    """Whether anything is listening on the loopback ``port``."""
    if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
        return False
    try:
        with socket.create_connection((HOST, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def reclaim_discovery_file(path: str, payload: Mapping[str, Any],
                           answers: Callable[[Any], bool] = port_answers) -> bool:
    """Publish ``payload`` again when nobody reachable is published at ``path``.

    The FreeCAD started last owns the discovery file, and takes it away when it exits - or leaves
    it behind, pointing at nothing, when it crashes. Either way an older FreeCAD that is still
    running has become unreachable, although its connector never stopped. Each running connector
    calls this now and then; it is what makes the survivor findable again. True when it published.
    """
    current = read_discovery_file(path)
    if current is not None:
        if current.get("pid") == payload.get("pid"):
            return False  # still ours
        if answers(current.get("port")):
            return False  # another FreeCAD's, and it is there
    write_discovery_file(path, payload)
    return True


# ----------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------

def _encode(envelope: Mapping[str, Any]) -> bytes:
    # ASCII-only JSON is valid UTF-8 whatever FreeCAD puts in a name, and NaN is refused: not JSON.
    return json.dumps(envelope, allow_nan=False).encode("utf-8")


def _failure(code: str, message: str, **extra: Any) -> Dict[str, Any]:
    """The error envelope. ``extra`` adds fields beside code and message; a None one is left out."""
    error = {"code": code, "message": message}
    error.update({key: value for key, value in extra.items() if value is not None})
    return {"ok": False, "error": error}


def _no_constants(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def _parse_request(body: bytes) -> Optional[Dict[str, Any]]:
    """The request envelope, or None when the body is not a JSON object naming a method."""
    try:
        request = json.loads(body.decode("utf-8-sig"), parse_constant=_no_constants)
    except (ValueError, RecursionError):  # bad UTF-8, bad JSON, NaN / Infinity, absurd nesting
        return None
    if not isinstance(request, dict) or not isinstance(request.get("method"), str) or not request["method"]:
        return None
    return request


def _content_length(headers: Any) -> int:
    """Declared body size; 0 when absent, -1 when the header is not a non-negative integer."""
    raw = headers.get("Content-Length")
    if raw is None:
        return 0
    try:
        return max(int(raw), -1)
    except ValueError:
        return -1


def _deadline_s(timeout_ms: Any) -> float:
    """The call's deadline: the request's ``timeoutMs`` clamped to 1 s .. 10 min, else two minutes."""
    if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, (int, float)):
        return DEFAULT_TIMEOUT_S
    return min(max(timeout_ms, MIN_TIMEOUT_MS), MAX_TIMEOUT_MS) / 1000.0


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "CascadiaFreeCADConnector"
    # Socket reads and writes only. Waiting for the GUI thread is bounded by the call's own deadline.
    timeout = 30

    def __getattr__(self, name: str) -> Any:
        # The base class looks up do_<VERB>. Every verb goes through the same checks, so that a
        # non-POST is the contract's 405 rather than the base class's HTML 501.
        if name.startswith("do_"):
            return self._handle
        raise AttributeError(name)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the base class's signature
        pass  # the default writes to stderr; what matters goes to the plugin's log instead

    def send_error(self, code: int, message: Optional[str] = None, explain: Optional[str] = None) -> None:
        # The base class's own refusals (unparsable request line, oversized headers): same JSON shape.
        self._send(code, _encode(_failure("invalid_request", message or "Malformed HTTP request.")))

    def _handle(self) -> None:
        connector: "ConnectorServer" = self.server.connector  # type: ignore[attr-defined]
        length = _content_length(self.headers)
        self._unread = max(length, 0)
        # Never a browser, whatever it sends: a page announces its Origin on any request that can
        # carry a body or a custom header, and a DNS-rebinding page reaches us under its own Host.
        if self.headers.get("Origin") is not None or not self._host_is_ours():
            return self._reject(403, "forbidden", "This endpoint only serves the local Cascadia CAD Bridge.")
        if not self._token_matches(connector.token):
            return self._reject(401, "unauthorized", "Missing or wrong bearer token.",
                                [("WWW-Authenticate", "Bearer")])
        if self.path != "/rpc":
            return self._reject(404, "unknown_endpoint", "The only endpoint is POST /rpc.")
        if self.command != "POST":
            return self._reject(405, "method_not_allowed", "Use POST /rpc.", [("Allow", "POST")])
        if length < 0 or self.headers.get("Transfer-Encoding") is not None:
            return self._reject(400, "invalid_request", "Send the JSON body with a Content-Length.")
        if length > MAX_BODY_BYTES:
            return self._reject(413, "payload_too_large", f"The request body is limited to {MAX_BODY_BYTES} bytes.")
        body = self.rfile.read(length)
        self._unread = 0
        request = _parse_request(body)
        if request is None:
            return self._reject(400, "invalid_request", 'The body must be a JSON object with a "method" string.')
        self._send(200, connector.handle(request))

    def _host_is_ours(self) -> bool:
        hosts = self.headers.get_all("Host") or []
        port = self.server.server_address[1]
        return len(hosts) == 1 and hosts[0].strip().lower() in (f"{HOST}:{port}", f"localhost:{port}")

    def _token_matches(self, token: str) -> bool:
        scheme, _, supplied = (self.headers.get("Authorization") or "").partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(supplied.strip().encode("utf-8"),
                                                                  token.encode("utf-8"))

    def _reject(self, status: int, code: str, message: str, headers: Sequence[Tuple[str, str]] = ()) -> None:
        """Refuse at the HTTP level. The unread body is read off first (up to a bound): closing a
        socket that still holds unread data resets the connection, and the client would see that
        reset instead of this answer."""
        remaining = min(self._unread, _MAX_DISCARD_BYTES)
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                break
            remaining -= len(chunk)
        if status in (401, 403):
            logger = self.server.connector.logger  # type: ignore[attr-defined]
            logger.warning(f"Connector: refused a request from {self.client_address[0]} ({status} {code})")
        self._send(status, _encode(_failure(code, message)), headers)

    def _send(self, status: int, body: bytes, headers: Sequence[Tuple[str, str]] = ()) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")  # one request per connection: nothing lingers or desyncs
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)


class _LoopbackServer(ThreadingHTTPServer):
    daemon_threads = True
    # Windows lets a second socket bind a "reusable" port that is already being listened on, so two
    # FreeCADs would share 27930 and steal each other's requests - tokens included. Bind it
    # exclusively there; elsewhere SO_REUSEADDR only means "skip the TIME_WAIT wait" and stays on.
    allow_reuse_address = os.name != "nt"

    def __init__(self, address: Tuple[str, int], connector: "ConnectorServer") -> None:
        self.connector = connector
        super().__init__(address, _Handler)

    def server_bind(self) -> None:
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        # Not HTTPServer.server_bind: its getfqdn() is a reverse DNS lookup that can stall startup.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request: Any, client_address: Any) -> None:
        ex = sys.exc_info()[1]
        if isinstance(ex, OSError):  # the client hung up mid-request or mid-answer
            return
        self.connector.logger.error("Connector: request handler failed", ex)


def _bind_first_free(ports: Iterable[int], connector: "ConnectorServer") -> _LoopbackServer:
    tried: List[int] = []
    for port in ports:
        try:
            return _LoopbackServer((HOST, port), connector)
        except OSError:
            tried.append(port)
    raise OSError(f"no free loopback port among {tried}")


class ConnectorServer:
    """The listener, its per-launch token and its method table."""

    def __init__(self, methods: Mapping[str, Method], dispatcher: Dispatcher, logger: Logger) -> None:
        self.methods = methods
        self.dispatcher = dispatcher
        self.logger = logger
        self.token = secrets.token_hex(32)  # 64 lowercase hex characters, new on every launch
        self._httpd: Optional[_LoopbackServer] = None

    @property
    def port(self) -> Optional[int]:
        return self._httpd.server_address[1] if self._httpd is not None else None

    def start(self, ports: Iterable[int] = PORT_RANGE) -> int:
        """Listen on the first free port of ``ports`` (127.0.0.1 only). Raises OSError when none is free."""
        if self._httpd is None:
            self._httpd = _bind_first_free(ports, self)
            threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.1},
                             name="CascadiaConnector", daemon=True).start()
        return self._httpd.server_address[1]

    def stop(self) -> None:
        httpd, self._httpd = self._httpd, None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()

    def handle(self, request: Dict[str, Any]) -> bytes:
        """Run one well-formed request. Whatever happens, the answer is an envelope (HTTP 200)."""
        request_id, name = request.get("id"), request["method"]
        started = time.monotonic()
        extra: Dict[str, Any] = {}
        try:
            method = self.methods.get(name)
            if method is None:
                raise RpcError("unknown_method", f"Unknown method '{name}'.")
            params = request.get("params")
            if params is None:
                params = {}
            if not isinstance(params, dict):
                raise RpcError("invalid_params", "'params' must be an object.")
            result = self.dispatcher.call(lambda: method(params), _deadline_s(request.get("timeoutMs")))
            body = _encode({"id": request_id, "ok": True, "result": result})
            self.logger.debug(f"Connector: {name} ok ({(time.monotonic() - started) * 1000:.0f} ms)")
            return body
        except RpcError as ex:
            code, message = ex.code, ex.message
            log = self.logger.debug if code in _ROUTINE_CODES else self.logger.warning
            log(f"Connector: {name} -> {code}: {message}")
        except DispatchBusy as ex:
            code, message, extra = "busy", str(ex), {"waitingOn": ex.waiting_on}
            # Routine while a dialog is open: the bridge asks every few seconds how FreeCAD is.
            self.logger.debug(f"Connector: {name} -> busy: {message}")
        except DispatchTimeout as ex:
            code, message = "timeout", str(ex)
            self.logger.warning(f"Connector: {name} -> timeout: {message}")
        except BaseException as ex:  # noqa: BLE001 - whatever FreeCAD raised, the caller gets an answer
            code, message = "failed", f"{type(ex).__name__}: {ex}"
            self.logger.error(f"Connector: {name} raised", ex)
        return _encode({"id": request_id, **_failure(code, message, **extra)})
