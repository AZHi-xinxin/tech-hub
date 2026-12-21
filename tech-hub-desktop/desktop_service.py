"""One on-demand desktop view for one mutually authenticated TechHub relay."""

import contextlib
import hmac
import http.server
import os
from pathlib import Path
import re
import select
import signal
import socket
import ssl
import struct
import sys
import time

# The systemd unit runs Python in isolated mode.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import view_session as v

clock = time.monotonic
address = ("127.0.0.1", 17443)


def read_exact(stream, n, deadline):
    data = bytearray()
    while len(data) < n:
        remaining = deadline - clock()
        if remaining <= 0 or not select.select([stream], [], [], remaining)[0]:
            raise TimeoutError
        piece = stream.read(n - len(data))
        if not piece:
            raise EOFError
        data.extend(piece)
    return data


def unlocked():
    try:
        return v.unlocked()
    except Exception:
        return False


class View:
    tag = None

    def stop(self):
        if self.tag is not None:
            self.tag = None
            self.stack.close()

    def check(self):
        if self.tag is None:
            return
        if clock() >= min(self.idle, self.until) or self.worker.poll() is not None or not unlocked():
            self.stop()

    def handle(self, tag, start, stop):
        self.check()
        if stop:
            if tag == self.tag:
                self.stop()
            return 204, None
        if not unlocked():
            self.stop()
            return 423, None
        now = clock()
        if start:
            if self.tag:
                return 409, None
            with contextlib.ExitStack() as stack:
                password = stack.enter_context(v.rdplogin())
                self.worker = v.spawn(password)
                stack.callback(v.finish, self.worker)
                self.stack = stack.pop_all()
            self.tag = tag
            self.until = now + 300
            self.idle = now + 12
            self.next = now
            return 202, None
        if tag != self.tag:
            return 410, None
        if now < self.next:
            return 429, None
        self.next = now + 0.4
        self.idle = now + 12
        self.worker.stdin.write(b"F\n")
        deadline = min(self.until, now + 3.5)
        size = struct.unpack("!I", read_exact(self.worker.stdout, 4, deadline))[0]
        if not size:
            return 202, None
        if size > 6 * 1024 * 1024:
            raise ValueError("frame size")
        image = read_exact(self.worker.stdout, size, deadline)
        if not (image.startswith(b"\xff\xd8\xff") and image.endswith(b"\xff\xd9")):
            raise ValueError("invalid frame")
        self.check()
        if self.tag != tag:
            return 410, None
        return 200, image


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        self.close_connection = True
        h = self.headers
        tag = h.get("X-Desktop-View", "")
        start = h.get("X-Desktop-Start")
        stop = self.path == "/stop"
        if (self.path not in ("/frame", "/stop") or "Transfer-Encoding" in h
                or h.get_all("Content-Length") != ["0"] or not re.fullmatch("[0-9a-f]{32}", tag)
                or len(h.get_all("X-Desktop-View")) != 1
                or start is not None and (stop or h.get_all("X-Desktop-Start") != ["1"])):
            self.send_error(400)
            return
        view = self.server.view
        try:
            status, body = view.handle(tag, start, stop)
            self.send_response_only(status)
            self.send_header("Connection", "close")
            self.send_header("Cache-Control", "no-store")
            if body is not None:
                self.send_header("Content-Type", "image/jpeg")
            if status != 204:
                self.send_header("Content-Length", str(len(body) if body else 0))
            self.end_headers()
            if body:
                self.wfile.write(body)
        except Exception:
            if view.tag == tag:
                view.stop()
            self.close_connection = True


class Server(http.server.HTTPServer):
    timeout = 0.35

    def handle_error(self, *args):
        pass

    def finish_request(self, conn, addr):
        conn.settimeout(2.5)
        with self.tls.wrap_socket(conn, server_side=True) as secure:
            if hmac.compare_digest(secure.getpeercert(binary_form=True), self.pin):
                self.last = clock()
                Handler(secure, addr, self)


def serve():
    c = v.CFG
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(c / "server.crt", c / "server.key")
    tls.load_verify_locations(cafile=c / "client.crt")
    tls.verify_mode = ssl.CERT_REQUIRED
    if os.getenv("LISTEN_PID") != str(os.getpid()) or os.getenv("LISTEN_FDS") != "1":
        raise RuntimeError("TechHub user socket required")
    with Server(address, Handler, bind_and_activate=False) as srv:
        srv.socket.close()
        srv.socket = socket.socket(fileno=3)
        srv.socket.set_inheritable(False)
        if srv.socket.getsockname() != address:
            raise RuntimeError("listener mismatch")
        srv.pin = ssl.PEM_cert_to_DER_cert((c / "client.crt").read_text())
        srv.tls = tls
        srv.view = View()
        srv.last = clock()
        srv.running = True

        def shutdown(*args):
            srv.running = False

        signal.signal(signal.SIGTERM, shutdown)
        signal.signal(signal.SIGINT, shutdown)
        try:
            while srv.running and clock() - srv.last < 28:
                srv.handle_request()
                srv.view.check()
        finally:
            srv.view.stop()


if __name__ == "__main__":
    serve()
