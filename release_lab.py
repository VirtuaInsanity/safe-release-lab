"""Local blue/green release demonstration; no dependencies beyond Python."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import sys
from threading import Lock, Thread
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, build_opener


MODES = ("healthy", "unhealthy", "bad-smoke", "bad-after-promote")
VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}")
DEMO_INPUT = "/quote?items=3"
DEMO_TOTAL = 21


def request(port, path, payload=None, timeout=2):
    """Always go straight to loopback; never inherit the shell's proxy config."""
    url = f"http://127.0.0.1:{port}{path}"
    body = None if payload is None else json.dumps(payload).encode()
    try:
        with build_opener(ProxyHandler({})).open(url, body, timeout=timeout) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        with error:
            return error.code, json.load(error)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def reply(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Slot:
    """An independently listening backend, reachable only on loopback."""

    def __init__(self, version, mode):
        self.version = version
        self.mode = mode
        self.promoted = False
        slot = self

        class Backend(Handler):
            def do_GET(self):
                version = slot.version
                if self.path == "/health":
                    ready = slot.mode != "unhealthy"
                    self.reply(200 if ready else 503, {"ready": ready, "version": version})
                elif self.path == DEMO_INPUT:
                    bad = slot.mode == "bad-smoke" or (
                        slot.mode == "bad-after-promote" and slot.promoted
                    )
                    self.reply(200, {"total": 20 if bad else DEMO_TOTAL, "version": version})
                else:
                    self.reply(404, {"error": "not found"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Backend)
        self.port = self.server.server_port
        self.thread = Thread(target=self.server.serve_forever, args=(0.05,))
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


def checked(port, path, expected):
    try:
        status, data = request(port, path)
    except (URLError, OSError, ValueError) as error:
        return False, type(error).__name__
    if status != 200:
        return False, f"HTTP {status}"
    if data != expected:
        return False, f"unexpected response: {data}"
    return True, "ok"


class Lab:
    def __init__(self, port):
        self.route_lock = Lock()
        self.release_lock = Lock()
        self.journal_lock = Lock()
        self.history = []
        self.attempts = 0
        self.active = None
        lab = self

        class Gateway(Handler):
            def do_GET(self):
                if self.path == "/status":
                    self.reply(200, lab.status())
                elif self.path in ("/health", DEMO_INPUT):
                    # Leases the current slot until the upstream response arrives.
                    # A switch cannot close a slot while this request is using it.
                    with lab.route_lock:
                        try:
                            result = request(lab.active.port, self.path)
                        except (URLError, OSError, ValueError):
                            result = (502, {"error": "upstream unavailable"})
                    self.reply(*result)
                else:
                    self.reply(404, {"error": "not found"})

            def do_POST(self):
                if self.path != "/release":
                    self.reply(404, {"error": "not found"})
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 1024:
                        raise ValueError
                    data = json.loads(self.rfile.read(length))
                    version, mode = data["version"], data["mode"]
                    if not isinstance(version, str) or not VERSION.fullmatch(version):
                        raise ValueError
                    if mode not in MODES:
                        raise ValueError
                except (ValueError, KeyError, TypeError):
                    self.reply(400, {"error": "invalid release request"})
                    return
                self.reply(200, lab.deploy(version, mode))

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Gateway)
        try:
            self.active = Slot("v1", "healthy")
        except Exception:
            self.server.server_close()
            raise

    def status(self):
        with self.route_lock, self.journal_lock:
            return {"active": self.active.version, "history": list(self.history)}

    def record(self, attempt, stage, ok, detail):
        with self.journal_lock:
            self.history.append(
                {"attempt": attempt, "stage": stage, "ok": ok, "detail": detail}
            )

    def switch(self, slot):
        with self.route_lock:
            slot.promoted = True
            self.active = slot

    def deploy(self, version, mode):
        # Exactly one release transaction at a time; traffic continues at the gateway.
        with self.release_lock:
            self.attempts += 1
            attempt = self.attempts
            previous = self.active
            candidate = None
            success = False

            def result(outcome):
                return {"attempt": attempt, "outcome": outcome, "active": self.active.version}

            def gate(stage, port, path, expected):
                ok, detail = checked(port, path, expected)
                self.record(attempt, stage, ok, detail)
                return ok

            self.record(attempt, "start", True, f"{previous.version} -> {version}")
            if previous.version == version:
                self.record(attempt, "reject", False, "version already active")
                return result("rejected")
            try:
                try:
                    candidate = Slot(version, mode)
                except OSError as error:
                    self.record(attempt, "reject", False, f"candidate start failed: {error}")
                    return result("rejected")
                expected = {"version": version, "total": DEMO_TOTAL}
                if not gate("candidate-health", candidate.port, "/health",
                            {"ready": True, "version": version}):
                    self.record(attempt, "reject", False, "health gate blocked promotion")
                    return result("rejected")
                if not gate("candidate-smoke", candidate.port, DEMO_INPUT, expected):
                    self.record(attempt, "reject", False, "smoke gate blocked promotion")
                    return result("rejected")
                self.switch(candidate)
                self.record(attempt, "promote", True, version)
                if gate("gateway-smoke", self.server.server_port, DEMO_INPUT, expected):
                    success = True
                    self.record(attempt, "commit", True, version)
                    return result("released")
                self.switch(previous)
                self.record(attempt, "rollback", True, previous.version)
                restored = gate(
                    "rollback-smoke", self.server.server_port, DEMO_INPUT,
                    {"version": previous.version, "total": DEMO_TOTAL},
                )
                return result("rolled_back" if restored else "rollback_unverified")
            finally:
                if success:
                    previous.close()
                elif candidate is not None:
                    # Restore the old slot even if an unexpected exception followed the switch.
                    if self.active is candidate:
                        self.switch(previous)
                        self.record(attempt, "rollback", True, "unexpected error")
                    candidate.close()

    def serve(self):
        try:
            print(json.dumps({"port": self.server.server_port, "active": self.active.version}),
                  flush=True)
            self.server.serve_forever(poll_interval=0.05)
        finally:
            self.server.server_close()
            with self.release_lock:
                self.active.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("serve", "release", "status", "quote"):
        sub = commands.add_parser(name)
        sub.add_argument("--port", default=8080, type=int)
        if name == "release":
            sub.add_argument("version")
            sub.add_argument("--mode", choices=MODES, default="healthy")
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535 or (args.port == 0 and args.command != "serve"):
        parser.error("port must be 1–65535, or 0 for serve")
    if args.command == "serve":
        try:
            Lab(args.port).serve()
        except KeyboardInterrupt:
            pass
        except OSError as error:
            print(f"could not start lab: {error}", file=sys.stderr)
            return 1
        return 0

    paths = {"release": "/release", "status": "/status", "quote": DEMO_INPUT}
    payload = {"version": args.version, "mode": args.mode} if args.command == "release" else None
    try:
        code, data = request(args.port, paths[args.command], payload, timeout=10)
    except (URLError, OSError, ValueError) as error:
        print(f"lab request failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps(data, ensure_ascii=False, indent=2))
    if code != 200:
        return 1
    if args.command == "release" and data["outcome"] != "released":
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
