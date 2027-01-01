"""The connector's transport against the real HTTP server (no FreeCAD, no Qt): the request
envelope, the token / Origin / Host checks, error mapping, the GUI-thread hand-off and its
deadline, the discovery file and port selection."""
from __future__ import annotations

import json
import os
import re
import socket
import stat
import threading
import time
import urllib.error
import urllib.request

import pytest

from cascadia_plm.connector import autostart
from cascadia_plm.connector.server import (DEFAULT_TIMEOUT_S, MAX_BODY_BYTES, PORT_RANGE, ConnectorServer,
                                           DispatchBusy, DispatchTimeout, InlineDispatcher, QueueDispatcher,
                                           RpcError, _deadline_s, discovery_payload, port_answers,
                                           reclaim_discovery_file, remove_discovery_file, write_discovery_file)

# No proxy, whatever the machine is configured with: these requests must reach loopback directly.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_raw(port, *, method="POST", path="/rpc", token=None, body=None, headers=None):
    """One exchange -> (status, response headers, response bytes)."""
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body, method=method)
    if token is not None:
        request.add_header("Authorization", f"Bearer {token}")
    for name, value in (headers or {}).items():
        request.add_header(name, value)
    try:
        with _OPENER.open(request, timeout=30) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.headers, error.read()


def http(port, **kwargs):
    """One exchange -> (status, response headers, parsed JSON body or None)."""
    status, headers, raw = http_raw(port, **kwargs)
    return status, headers, (json.loads(raw) if raw else None)


def raw_exchange(port, request_bytes):
    """Bytes straight onto the socket, for requests no HTTP client would send -> the answer's bytes."""
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.sendall(request_bytes)
        sock.shutdown(socket.SHUT_WR)
        answer = b""
        while chunk := sock.recv(65536):
            answer += chunk
    return answer


def rpc(server, method, params=None, request_id=1, **top_level):
    """A well-formed, authorised call -> (status, body)."""
    envelope = {"id": request_id, "method": method, **top_level}
    if params is not None:
        envelope["params"] = params
    status, _, body = http(server.port, token=server.token, body=json.dumps(envelope).encode("utf-8"))
    return status, body


@pytest.fixture
def calls():
    return []


@pytest.fixture
def server(logger, calls):
    def echo(params):
        calls.append(params)
        return {"echo": params}

    def refuse(params):
        raise RpcError("not_saved", "Save the document first.")

    def boom(params):
        raise RuntimeError("kaboom")

    def unserialisable(params):
        return {"when": object()}

    srv = ConnectorServer({"test.echo": echo, "test.refuse": refuse, "test.boom": boom,
                           "test.unserialisable": unserialisable}, InlineDispatcher(), logger)
    srv.start([0])
    yield srv
    srv.stop()


# ----------------------------------------------------------------------
# Envelope
# ----------------------------------------------------------------------

def test_happy_path_echoes_the_id_and_wraps_the_result(server, calls):
    status, body = rpc(server, "test.echo", {"path": "C:\\parts\\Ünïcode ✓ 日本.FCStd"}, request_id=7)
    assert status == 200
    assert body == {"id": 7, "ok": True, "result": {"echo": {"path": "C:\\parts\\Ünïcode ✓ 日本.FCStd"}}}
    assert calls == [{"path": "C:\\parts\\Ünïcode ✓ 日本.FCStd"}]


@pytest.mark.parametrize("request_id", ["abc-1", 0, 12.5, None, True, ["a", 1], {"nested": {"k": None}}])
def test_any_json_id_is_echoed(server, request_id):
    status, body = rpc(server, "test.echo", request_id=request_id)
    assert status == 200 and body["ok"] is True and body["id"] == request_id
    assert type(body["id"]) is type(request_id)


def test_missing_id_echoes_null_and_missing_or_null_params_mean_empty(server, calls):
    for envelope in ({"method": "test.echo"}, {"method": "test.echo", "params": None}):
        status, _, body = http(server.port, token=server.token, body=json.dumps(envelope).encode())
        assert status == 200 and body == {"id": None, "ok": True, "result": {"echo": {}}}
    assert calls == [{}, {}]


def test_responses_are_json_utf8_with_a_length_and_never_cors(server):
    exchanges = [
        http_raw(server.port, token=server.token, body='{"id": "é", "method": "test.echo"}'.encode("utf-8")),
        http_raw(server.port, body=b"{}"),  # 401
        http_raw(server.port, token=server.token, method="OPTIONS",  # a browser's preflight: 403
                 headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST",
                          "Access-Control-Request-Headers": "authorization"}),
    ]
    assert [status for status, _, _ in exchanges] == [200, 401, 403]
    for _, headers, raw in exchanges:
        assert headers["Content-Type"] == "application/json; charset=utf-8"
        assert int(headers["Content-Length"]) == len(raw) > 0
        assert isinstance(json.loads(raw.decode("utf-8")), dict)
        assert not [name for name in headers.keys() if name.lower().startswith("access-control-")]
    assert json.loads(exchanges[0][2].decode("utf-8"))["id"] == "é"


# ----------------------------------------------------------------------
# Who may call
# ----------------------------------------------------------------------

def test_missing_token_is_401(server, calls):
    status, headers, body = http(server.port, body=b'{"id": 1, "method": "test.echo"}')
    assert status == 401
    assert body == {"ok": False, "error": {"code": "unauthorized", "message": body["error"]["message"]}}
    assert headers["WWW-Authenticate"] == "Bearer"
    assert calls == []


@pytest.mark.parametrize("header", ["Bearer " + "0" * 64, "Bearer", "Bearer ", "Basic dXNlcjpwYXNz", "0" * 64,
                                    "Bearer wrong-tökén"])
def test_wrong_token_is_401(server, calls, header):
    status, _, body = http(server.port, body=b'{"id": 1, "method": "test.echo"}',
                           headers={"Authorization": header.encode("utf-8").decode("latin-1")})
    assert status == 401 and body["ok"] is False and body["error"]["code"] == "unauthorized"
    assert calls == []


def test_the_token_only_counts_as_a_bearer_credential(server, calls):
    body = b'{"id": 1, "method": "test.echo"}'
    for header in (f"Basic {server.token}", f"Token {server.token}", server.token, f"Bearer{server.token}"):
        assert http(server.port, body=body, headers={"Authorization": header})[0] == 401, header
    assert calls == []
    # The scheme's own name is case-insensitive (RFC 7235).
    assert http(server.port, body=body, headers={"Authorization": f"bearer {server.token}"})[0] == 200


def test_token_is_64_lowercase_hex_and_new_per_server(server, logger):
    other = ConnectorServer({}, InlineDispatcher(), logger)
    assert re.fullmatch(r"[0-9a-f]{64}", server.token) and re.fullmatch(r"[0-9a-f]{64}", other.token)
    assert server.token != other.token
    # A prefix of the right token, or the right token of another launch, is still wrong.
    for token in (server.token[:-1], server.token + "0", other.token):
        assert http(server.port, token=token, body=b'{"method": "test.echo"}')[0] == 401


@pytest.mark.parametrize("origin", ["https://evil.example", "http://localhost:3000", "http://127.0.0.1", "null", ""])
def test_origin_header_is_403_even_with_the_right_token(server, calls, origin):
    status, _, body = http(server.port, token=server.token, body=b'{"id": 1, "method": "test.echo"}',
                           headers={"Origin": origin})
    assert status == 403
    assert body == {"ok": False, "error": {"code": "forbidden", "message": body["error"]["message"]}}
    assert calls == []


def test_wrong_host_is_403_even_with_the_right_token(server, calls):
    body = b'{"id": 1, "method": "test.echo"}'
    for host in ("evil.example", f"evil.example:{server.port}", "127.0.0.1", f"127.0.0.1:{server.port + 1}",
                 f"localhost.evil.example:{server.port}", f"[::1]:{server.port}"):
        status, _, answer = http(server.port, token=server.token, body=body, headers={"Host": host})
        assert status == 403 and answer["error"]["code"] == "forbidden", host
    assert calls == []
    for host in (f"127.0.0.1:{server.port}", f"localhost:{server.port}", f"LOCALHOST:{server.port}"):
        assert http(server.port, token=server.token, body=body, headers={"Host": host})[0] == 200, host
    assert len(calls) == 3


def test_a_browser_is_refused_before_the_token_is_looked_at(server):
    """Origin / Host are checked first: a page learns nothing about tokens, paths or verbs."""
    for kwargs in ({"body": b"{}"}, {"path": "/other", "body": b"{}"}, {"method": "GET"}):
        assert http(server.port, headers={"Origin": "https://evil.example"}, **kwargs)[0] == 403
        assert http(server.port, headers={"Host": "evil.example"}, **kwargs)[0] == 403


# ----------------------------------------------------------------------
# Malformed requests
# ----------------------------------------------------------------------

@pytest.mark.parametrize("path", ["/", "/rpc/", "/rpc?x=1", "/RPC", "/api/v1/rpc", "/rpcx"])
def test_any_other_path_is_404(server, calls, path):
    status, _, body = http(server.port, token=server.token, path=path, body=b'{"id": 1, "method": "test.echo"}')
    assert status == 404 and body["ok"] is False and body["error"]["code"] == "unknown_endpoint"
    assert calls == []


@pytest.mark.parametrize("verb", ["GET", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD", "BREW"])
def test_non_post_is_405(server, calls, verb):
    status, headers, body = http(server.port, token=server.token, method=verb,
                                 body=None if verb in ("GET", "HEAD") else b'{"id": 1, "method": "test.echo"}')
    assert status == 405 and headers["Allow"] == "POST"
    if verb != "HEAD":
        assert body["ok"] is False and body["error"]["code"] == "method_not_allowed"
    assert calls == []


_MALFORMED = {
    "empty": b"",
    "not json": b"{not json",
    "not utf-8": b"\xff\xfe\x00",
    "an array": b"[1, 2]",
    "a string": b'"test.echo"',
    "null": b"null",
    "no method": b'{"id": 1}',
    "empty object": b"{}",
    "method is a number": b'{"id": 1, "method": 5}',
    "method is empty": b'{"id": 1, "method": ""}',
    "NaN is not JSON": b'{"id": NaN, "method": "test.echo"}',
    "absurd nesting": b"[" * 100000,
}


@pytest.mark.parametrize("raw", list(_MALFORMED.values()), ids=list(_MALFORMED))
def test_malformed_body_is_400_invalid_request(server, calls, raw):
    status, _, body = http(server.port, token=server.token, body=raw)
    assert status == 400 and body["ok"] is False and body["error"]["code"] == "invalid_request"
    assert calls == []


def _echo_body_of_size(size):
    skeleton = json.dumps({"id": 1, "method": "test.echo", "params": {"pad": ""}}).encode()
    return json.dumps({"id": 1, "method": "test.echo", "params": {"pad": "x" * (size - len(skeleton))}}).encode()


def test_body_over_one_mebibyte_is_413_and_exactly_one_is_fine(server, calls):
    at_limit = _echo_body_of_size(MAX_BODY_BYTES)
    assert len(at_limit) == MAX_BODY_BYTES == 1024 * 1024
    assert http(server.port, token=server.token, body=at_limit)[0] == 200
    assert len(calls) == 1

    status, _, body = http(server.port, token=server.token, body=_echo_body_of_size(MAX_BODY_BYTES + 1))
    assert status == 413 and body["ok"] is False and body["error"]["code"] == "payload_too_large"
    assert len(calls) == 1


def test_a_declared_but_oversized_body_is_refused_unread(server):
    """The size check works on the declared length: nothing is buffered first."""
    answer = raw_exchange(server.port, (f"POST /rpc HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\n"
                                        f"Authorization: Bearer {server.token}\r\n"
                                        "Content-Length: 999999999999\r\n\r\n").encode())
    assert answer.startswith(b"HTTP/1.1 413 ") and b'"payload_too_large"' in answer


@pytest.mark.parametrize("length", ["abc", "-1", "1e3"])
def test_garbled_content_length_and_chunked_bodies_are_400(server, calls, length):
    head = f"POST /rpc HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\nAuthorization: Bearer {server.token}\r\n"
    answer = raw_exchange(server.port, (head + f"Content-Length: {length}\r\n\r\n").encode())
    assert answer.startswith(b"HTTP/1.1 400 ") and b'"invalid_request"' in answer
    chunked = b"Transfer-Encoding: chunked\r\n\r\n1e\r\n" + b'{"id":1,"method":"test.echo"} ' + b"\r\n0\r\n\r\n"
    answer = raw_exchange(server.port, head.encode() + chunked)
    assert answer.startswith(b"HTTP/1.1 400 ") and b'"invalid_request"' in answer
    assert calls == []


def test_unparsable_http_still_gets_the_json_error_shape(server):
    too_many_headers = b"POST /rpc HTTP/1.1\r\n" + b"X: y\r\n" * 200 + b"\r\n"
    head, _, body = raw_exchange(server.port, too_many_headers).partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 431 ") and json.loads(body)["error"]["code"] == "invalid_request"
    # A request line this broken is answered the HTTP/0.9 way - a bare body - but still in JSON.
    for garbage in (b"NOT-HTTP\r\n\r\n", b"POST /rpc HTTP/9.9\r\n\r\n"):
        answer = raw_exchange(server.port, garbage)
        assert json.loads(answer.rpartition(b"\r\n\r\n")[2])["error"]["code"] == "invalid_request"


# ----------------------------------------------------------------------
# RPC errors (always HTTP 200)
# ----------------------------------------------------------------------

def test_unknown_method(server):
    status, body = rpc(server, "document.fly", request_id="q1")
    assert status == 200
    assert body == {"id": "q1", "ok": False, "error": {"code": "unknown_method", "message": body["error"]["message"]}}
    assert "document.fly" in body["error"]["message"]


@pytest.mark.parametrize("params", [[1, 2], "path", 5, True])
def test_params_must_be_an_object(server, calls, params):
    status, body = rpc(server, "test.echo", params)
    assert status == 200 and body["ok"] is False and body["error"]["code"] == "invalid_params"
    assert calls == []


def test_rpc_error_from_a_method_keeps_its_code_and_message(server):
    status, body = rpc(server, "test.refuse", request_id=3)
    assert status == 200
    assert body == {"id": 3, "ok": False, "error": {"code": "not_saved", "message": "Save the document first."}}


def test_unexpected_exception_is_failed(server):
    status, body = rpc(server, "test.boom", request_id=4)
    assert status == 200 and body["id"] == 4 and body["ok"] is False
    assert body["error"]["code"] == "failed" and "kaboom" in body["error"]["message"]
    # ...and so is a result that cannot be put on the wire; the server keeps answering afterwards.
    status, body = rpc(server, "test.unserialisable")
    assert status == 200 and body["error"]["code"] == "failed"
    assert rpc(server, "test.echo")[1]["ok"] is True


# ----------------------------------------------------------------------
# The hand-off to the GUI thread
# ----------------------------------------------------------------------

def _serve_on_this_thread(dispatcher, until, limit_s=20):
    """Play FreeCAD's GUI thread: drain the queue until ``until()``."""
    give_up = time.monotonic() + limit_s
    while not until():
        assert time.monotonic() < give_up, "the calling thread never finished"
        dispatcher.drain()
        time.sleep(0.002)


def test_methods_run_on_the_draining_thread_not_the_http_thread(logger):
    dispatcher = QueueDispatcher()
    server = ConnectorServer({"test.thread": lambda params: {"thread": threading.get_ident()}}, dispatcher, logger)
    server.start([0])
    try:
        answers = []
        client = threading.Thread(target=lambda: answers.append(rpc(server, "test.thread")))
        client.start()
        _serve_on_this_thread(dispatcher, lambda: not client.is_alive())
        assert answers == [(200, {"id": 1, "ok": True, "result": {"thread": threading.get_ident()}})]
    finally:
        server.stop()


def test_busy_when_the_gui_thread_never_runs_the_call_and_it_is_not_run_late(logger):
    ran = []
    dispatcher = QueueDispatcher()  # nobody drains it: FreeCAD's GUI thread is busy
    dispatcher.waiting_on = "a modal dialog is open in FreeCAD"
    server = ConnectorServer({"test.write": lambda params: ran.append(params) or {}}, dispatcher, logger)
    server.start([0])
    try:
        started = time.monotonic()
        status, body = rpc(server, "test.write", {"n": 1}, request_id=9, timeoutMs=1)  # clamped up to 1000 ms
        elapsed = time.monotonic() - started
        # "busy", not "timeout": nothing ran, so the bridge may simply ask again.
        assert status == 200 and body["id"] == 9 and body["ok"] is False and body["error"]["code"] == "busy"
        assert body["error"]["waitingOn"] == "a modal dialog is open in FreeCAD"
        assert "modal dialog" in body["error"]["message"]
        assert 0.9 <= elapsed < 10

        dispatcher.drain()  # the GUI thread comes back...
        assert ran == []  # ...and must not run a call whose caller was already told it would not

        # With no reason known, the field is left out rather than sent as null.
        dispatcher.waiting_on = None
        _, body = rpc(server, "test.write", {"n": 1}, timeoutMs=1)
        assert body["error"]["code"] == "busy" and "waitingOn" not in body["error"]
        dispatcher.drain()
        assert ran == []

        # A fresh call is served normally afterwards.
        answers = []
        client = threading.Thread(target=lambda: answers.append(rpc(server, "test.write", {"n": 2})))
        client.start()
        _serve_on_this_thread(dispatcher, lambda: not client.is_alive())
        assert answers[0][1]["ok"] is True and ran == [{"n": 2}]
    finally:
        server.stop()


def test_a_call_still_running_at_its_deadline_is_reported_as_timeout():
    dispatcher = QueueDispatcher()
    release = threading.Event()
    outcome = []

    def caller():
        try:
            outcome.append(dispatcher.call(lambda: release.wait(10) and "finished", 0.5))
        except DispatchTimeout as ex:
            outcome.append(ex)

    client = threading.Thread(target=caller)
    client.start()
    gui = threading.Thread(target=lambda: _serve_on_this_thread(dispatcher, lambda: not client.is_alive()))
    gui.start()
    client.join(10)
    release.set()
    gui.join(10)
    assert len(outcome) == 1 and isinstance(outcome[0], DispatchTimeout) and "still running" in str(outcome[0])
    assert not isinstance(outcome[0], DispatchBusy)  # it did start: the caller cannot assume nothing changed


def test_drain_does_not_nest_calls():
    """FreeCAD spins the event loop inside long operations: a pump tick during a call must not start the next."""
    dispatcher = QueueDispatcher()
    order = []

    def first():
        order.append("first starts")
        dispatcher.drain()  # the nested tick
        order.append("first ends")

    clients = []
    for fn in (first, lambda: order.append("second")):
        clients.append(threading.Thread(target=dispatcher.call, args=(fn, 10)))
        clients[-1].start()
        while dispatcher._queue.qsize() < len(clients):
            time.sleep(0.002)
    _serve_on_this_thread(dispatcher, lambda: not any(c.is_alive() for c in clients))
    assert order == ["first starts", "first ends", "second"]


def test_close_fails_queued_calls_instead_of_leaving_them_to_time_out():
    dispatcher = QueueDispatcher()
    outcome = []

    def caller():
        try:
            dispatcher.call(lambda: outcome.append("ran"), 30)
        except RpcError as ex:
            outcome.append(ex.code)

    assert dispatcher.idle()
    client = threading.Thread(target=caller)
    client.start()
    while dispatcher.idle():
        time.sleep(0.002)
    dispatcher.close()
    client.join(10)
    assert outcome == ["failed"]
    with pytest.raises(RpcError):
        dispatcher.call(lambda: None, 1)


def test_exceptions_cross_the_hand_off_unchanged():
    dispatcher = QueueDispatcher()
    outcome = []

    def method():
        raise RpcError("not_found", "No such document.")

    def caller():
        try:
            dispatcher.call(method, 10)
        except RpcError as ex:
            outcome.append((ex.code, ex.message))

    client = threading.Thread(target=caller)
    client.start()
    _serve_on_this_thread(dispatcher, lambda: not client.is_alive())
    assert outcome == [("not_found", "No such document.")]


def test_timeout_ms_is_clamped_and_optional():
    assert _deadline_s(None) == DEFAULT_TIMEOUT_S == 120.0
    assert _deadline_s("5000") == DEFAULT_TIMEOUT_S and _deadline_s(True) == DEFAULT_TIMEOUT_S
    assert _deadline_s(1) == 1.0 and _deadline_s(-5) == 1.0 and _deadline_s(999.9) == 1.0
    assert _deadline_s(2500) == 2.5 and _deadline_s(600000) == 600.0
    assert _deadline_s(600001) == 600.0 and _deadline_s(10 ** 12) == 600.0


# ----------------------------------------------------------------------
# Discovery file
# ----------------------------------------------------------------------

def test_discovery_file_content(tmp_path):
    path = tmp_path / "connector.json"
    write_discovery_file(str(path), discovery_payload(27930, "ab" * 32, "0.1.0", "1.1.3"))
    data = json.loads(path.read_text(encoding="utf-8"))
    assert list(data) == ["protocol", "port", "token", "pid", "version", "freecadVersion", "startedAt"]
    assert data["protocol"] == 1 and data["port"] == 27930 and data["token"] == "ab" * 32
    assert data["pid"] == os.getpid() and data["version"] == "0.1.0" and data["freecadVersion"] == "1.1.3"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", data["startedAt"])
    assert [p.name for p in tmp_path.iterdir()] == ["connector.json"]  # the temp file is gone
    if os.name != "nt":
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600

    # Re-publishing replaces it whole.
    write_discovery_file(str(path), discovery_payload(27931, "cd" * 32, "0.1.0", "1.1.3"))
    assert json.loads(path.read_text(encoding="utf-8"))["port"] == 27931


def test_discovery_file_is_only_removed_while_it_holds_our_pid(tmp_path):
    path = tmp_path / "connector.json"
    ours = discovery_payload(27930, "ab" * 32, "0.1.0", "1.1.3")

    # A second FreeCAD started later and published its own: ours must leave it alone.
    write_discovery_file(str(path), {**ours, "pid": os.getpid() + 1, "port": 27931})
    assert remove_discovery_file(str(path), os.getpid()) is False
    assert json.loads(path.read_text(encoding="utf-8"))["port"] == 27931

    write_discovery_file(str(path), ours)
    assert remove_discovery_file(str(path), os.getpid()) is True and not path.exists()
    assert remove_discovery_file(str(path), os.getpid()) is False  # already gone: not an error

    path.write_text("{half a file", encoding="utf-8")  # not ours to judge
    assert remove_discovery_file(str(path), os.getpid()) is False and path.exists()


def test_a_surviving_freecad_publishes_itself_again_once_the_owner_is_gone(tmp_path):
    path = tmp_path / "connector.json"
    ours = discovery_payload(27930, "ab" * 32, "0.1.0", "1.1.3")
    theirs = {**ours, "pid": os.getpid() + 1, "port": 27931, "token": "cd" * 32}
    published = lambda: json.loads(path.read_text(encoding="utf-8"))  # noqa: E731
    asked = []

    def answering(port):
        asked.append(port)
        return True

    # A FreeCAD started later owns the file and is there: it stays the one that is found.
    write_discovery_file(str(path), theirs)
    assert reclaim_discovery_file(str(path), ours, answers=answering) is False
    assert published() == theirs and asked == [27931]

    # It crashed: the file is still there, and nothing answers where it points.
    assert reclaim_discovery_file(str(path), ours, answers=lambda port: False) is True
    assert published() == ours

    # Ours already: nothing to do, and nobody's port is knocked on.
    asked.clear()
    assert reclaim_discovery_file(str(path), ours, answers=answering) is False and asked == []

    # It exited and took the file with it.
    path.unlink()
    assert reclaim_discovery_file(str(path), ours, answers=answering) is True
    assert published() == ours and asked == []

    # A file that cannot be read leads nowhere either.
    path.write_text("{half a file", encoding="utf-8")
    assert reclaim_discovery_file(str(path), ours, answers=answering) is True and published() == ours


def test_port_answers_only_for_a_listening_loopback_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        assert port_answers(listener.getsockname()[1]) is True
        closed = listener.getsockname()[1]
    assert port_answers(closed) is False
    for not_a_port in (None, "27930", True, 0, 65536, 27930.0):
        assert port_answers(not_a_port) is False


# ----------------------------------------------------------------------
# Listening
# ----------------------------------------------------------------------

def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_first_free_port_is_used_and_a_forced_busy_port_fails(logger):
    first, second = ConnectorServer({}, InlineDispatcher(), logger), ConnectorServer({}, InlineDispatcher(), logger)
    busy = first.start([0])
    try:
        with pytest.raises(OSError):
            second.start([busy])  # one forced port, already listening: stay off
        assert second.port is None

        free = _free_port()
        assert second.start([busy, free]) == free == second.port
        assert second.start([busy]) == free  # already listening: idempotent
        # Each instance answers for itself, with its own token.
        assert http(first.port, token=first.token, body=b'{"method": "x"}')[2]["error"]["code"] == "unknown_method"
        assert http(second.port, token=first.token, body=b'{"method": "x"}')[0] == 401
    finally:
        first.stop()
        second.stop()
    assert first.port is None
    first.stop()  # idempotent


def test_only_loopback_is_bound(server):
    assert server._httpd.server_address[0] == "127.0.0.1"
    assert list(PORT_RANGE) == list(range(27930, 27946))


def test_environment_switches(monkeypatch):
    monkeypatch.delenv(autostart.ENV_SWITCH, raising=False)
    monkeypatch.delenv(autostart.ENV_PORT, raising=False)
    assert autostart.enabled() and autostart._configured_ports() == list(range(27930, 27946))
    for off in ("0", "off", "false", "OFF", " False "):
        monkeypatch.setenv(autostart.ENV_SWITCH, off)
        assert not autostart.enabled(), off
    for on in ("1", "on", "true", ""):
        monkeypatch.setenv(autostart.ENV_SWITCH, on)
        assert autostart.enabled(), on

    monkeypatch.setenv(autostart.ENV_PORT, "28001")
    assert autostart._configured_ports() == [28001]  # one forced port: no falling back to the range
    for bad in ("abc", "0", "70000", "-1", "27930-27945"):
        monkeypatch.setenv(autostart.ENV_PORT, bad)
        with pytest.raises(ValueError):
            autostart._configured_ports()
