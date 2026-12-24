"""A single-threaded, event-driven HTTP/1.1 server built directly on sockets and
the OS readiness API (epoll / kqueue via the selectors module)."""
import email.utils
import errno
import gzip
import hashlib
import json
import mimetypes
import os
import re
import selectors
import socket
import sys
import time

from .parser import HTTPError, Request, RequestParser

REASONS = {
    100: "Continue", 200: "OK", 201: "Created", 204: "No Content", 206: "Partial Content",
    301: "Moved Permanently", 304: "Not Modified", 400: "Bad Request", 403: "Forbidden", 404: "Not Found",
    405: "Method Not Allowed", 408: "Request Timeout", 413: "Content Too Large", 416: "Range Not Satisfiable",
    431: "Request Header Fields Too Large", 500: "Internal Server Error", 501: "Not Implemented",
    505: "HTTP Version Not Supported",
}
COMPRESSIBLE = re.compile(r"^(text/|application/(json|javascript|xml)|image/svg)")


class Response:
    def __init__(self, body=b"", status=200, headers=None, content_type=None):
        self.status = status
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        if isinstance(body, str):
            body = body.encode("utf-8")
            content_type = content_type or "text/plain; charset=utf-8"
        self.body = body          # bytes, or an iterator of bytes for streaming
        if content_type:
            self.headers["content-type"] = content_type

    @classmethod
    def json(cls, data, status=200):
        return cls(json.dumps(data, indent=None, separators=(",", ":")).encode(), status, content_type="application/json")

    @classmethod
    def html(cls, text, status=200):
        return cls(text.encode("utf-8"), status, content_type="text/html; charset=utf-8")

    @classmethod
    def error(cls, status, message=None):
        return cls.json({"error": REASONS.get(status, "Error"), "detail": message or REASONS.get(status, "")}, status)


def to_response(value):
    if isinstance(value, Response):
        return value
    if isinstance(value, (dict, list)):
        return Response.json(value)
    if isinstance(value, str):
        return Response.html(value) if value.lstrip().startswith("<") else Response(value)
    if isinstance(value, bytes):
        return Response(value, content_type="application/octet-stream")
    if value is None:
        return Response(b"", 204)
    raise TypeError(f"handler returned {type(value).__name__}")


class App:
    """Routes like /notes/{id} or /files/{path:*}, with optional middleware."""

    def __init__(self):
        self.routes = []
        self.middleware = []

    def route(self, pattern, methods=("GET",)):
        regex = "^"
        for part in re.split(r"(\{[^}]+\})", pattern):
            if part.startswith("{"):
                name, _, kind = part[1:-1].partition(":")
                regex += f"(?P<{name}>.+)" if kind == "*" else f"(?P<{name}>[^/]+)"
            else:
                regex += re.escape(part)
        compiled = re.compile(regex + "$")
        methods = {m.upper() for m in methods}
        if "GET" in methods:
            methods.add("HEAD")

        def deco(fn):
            self.routes.append((compiled, methods, fn))
            return fn
        return deco

    def use(self, mw):
        """mw(request, next_handler) -> response"""
        self.middleware.append(mw)
        return mw

    def dispatch(self, req):
        allowed = set()
        for regex, methods, fn in self.routes:
            m = regex.match(req.path)
            if not m:
                continue
            if req.method not in methods:
                allowed |= methods
                continue
            req.params = m.groupdict()
            return to_response(fn(req))
        if allowed:
            return Response(Response.error(405).body, 405, {"Allow": ", ".join(sorted(allowed))}, "application/json")
        return Response.error(404, f"no route for {req.path}")

    def handle(self, req):
        handler = self.dispatch
        for mw in reversed(self.middleware):
            handler = (lambda m, nxt: (lambda r: to_response(m(r, nxt))))(mw, handler)
        return handler(req)


def static_files(app, prefix, root):
    """Serve files under root at prefix, with ETags, conditional GETs and byte ranges."""
    root = os.path.realpath(root)

    @app.route(prefix.rstrip("/") + "/{path:*}")
    def serve(req):
        return file_response(req, root, req.params["path"])

    @app.route(prefix.rstrip("/") + "/" if prefix != "/" else "/")
    def index(req):
        return file_response(req, root, "index.html")


def file_response(req, root, rel):
    full = os.path.realpath(os.path.join(root, rel.lstrip("/")))
    if full != root and not full.startswith(root + os.sep):
        return Response.error(403, "path escapes the document root")
    if os.path.isdir(full):
        full = os.path.join(full, "index.html")
    if not os.path.isfile(full):
        return Response.error(404, "file not found")
    st = os.stat(full)
    etag = '"' + hashlib.sha1(f"{st.st_mtime_ns}-{st.st_size}".encode()).hexdigest()[:16] + '"'
    ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
    if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
        ctype += "; charset=utf-8"
    headers = {"ETag": etag, "Last-Modified": email.utils.formatdate(st.st_mtime, usegmt=True),
               "Accept-Ranges": "bytes", "Cache-Control": "no-cache"}
    inm = req.header("if-none-match")
    if inm and (inm == "*" or etag in [t.strip() for t in inm.split(",")]):
        return Response(b"", 304, headers)
    ims = req.header("if-modified-since")
    if ims and not inm:
        try:
            if int(st.st_mtime) <= email.utils.parsedate_to_datetime(ims).timestamp():
                return Response(b"", 304, headers)
        except (TypeError, ValueError):
            pass
    size = st.st_size
    start, end, status = 0, size - 1, 200
    rng = req.header("range")
    if rng and (not req.header("if-range") or req.header("if-range") == etag):
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1)); end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            if start > end or start >= size:
                return Response(b"", 416, {"Content-Range": f"bytes */{size}"})
            status = 206
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    length = end - start + 1

    def stream():
        with open(full, "rb") as f:
            f.seek(start)
            left = length
            while left > 0:
                chunk = f.read(min(65536, left))
                if not chunk:
                    break
                left -= len(chunk)
                yield chunk
    headers["Content-Length"] = str(length)
    r = Response(stream() if length > 262144 else b"".join(stream()), status, headers, ctype)
    return r


class Connection:
    def __init__(self, sock, addr, server):
        self.sock, self.addr, self.server = sock, addr, server
        self.parser = RequestParser(server.max_body)
        self.out = bytearray()
        self.stream = None          # iterator of body chunks still to send
        self.stream_chunked = False
        self.close_after = False
        self.last_active = time.monotonic()
        self.sent_continue = False

    def fileno(self):
        return self.sock.fileno()


class Server:
    def __init__(self, app, host="127.0.0.1", port=8000, keepalive_timeout=5.0, header_timeout=10.0,
                 max_body=10 * 1024 * 1024, log=True):
        self.app = app
        self.keepalive_timeout = keepalive_timeout
        self.header_timeout = header_timeout
        self.max_body = max_body
        self.log = log
        self.sel = selectors.DefaultSelector()
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind((host, port))
        self.listener.listen(1024)
        self.listener.setblocking(False)
        self.port = self.listener.getsockname()[1]
        self.sel.register(self.listener, selectors.EVENT_READ, None)
        self.conns = {}
        self.running = False
        self.stats = {"requests": 0, "connections": 0}

    # lifecycle
    def serve_forever(self):
        self.running = True
        try:
            while self.running:
                for key, events in self.sel.select(timeout=0.2):
                    if key.data is None:
                        self._accept()
                        continue
                    conn = key.data
                    if events & selectors.EVENT_READ:
                        self._on_read(conn)
                    if conn.sock.fileno() != -1 and events & selectors.EVENT_WRITE:
                        self._on_write(conn)
                self._reap_idle()
        finally:
            for conn in list(self.conns.values()):
                self._close(conn)
            self.sel.unregister(self.listener)
            self.listener.close()
            self.sel.close()

    def shutdown(self):
        self.running = False

    # events
    def _accept(self):
        for _ in range(64):
            try:
                sock, addr = self.listener.accept()
            except (BlockingIOError, InterruptedError):
                return
            sock.setblocking(False)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn = Connection(sock, addr, self)
            self.conns[sock.fileno()] = conn
            self.sel.register(sock, selectors.EVENT_READ, conn)
            self.stats["connections"] += 1

    def _on_read(self, conn):
        try:
            data = conn.sock.recv(65536)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            return self._close(conn)
        if not data:
            return self._close(conn)
        conn.last_active = time.monotonic()
        if conn.close_after:
            return  # ignore input after we decided to close
        try:
            requests = conn.parser.feed(data)
        except HTTPError as e:
            self._queue(conn, Response.error(e.status, e.message), None, close=True)
            return
        if conn.parser.expect_continue and not conn.sent_continue and conn.parser.state != "head":
            conn.out += b"HTTP/1.1 100 Continue\r\n\r\n"
            conn.sent_continue = True
        for req in requests:
            conn.sent_continue = False
            self.stats["requests"] += 1
            t0 = time.perf_counter()
            try:
                resp = self.app.handle(req)
            except Exception as exc:  # a bug in a handler must not kill the server
                print(f"handler error: {exc!r}", file=sys.stderr)
                resp = Response.error(500, "internal server error")
            self._queue(conn, resp, req, close=not req.keep_alive)
            if self.log:
                print(f'{conn.addr[0]} "{req.method} {req.target} {req.version}" {resp.status} {(time.perf_counter() - t0) * 1000:.1f}ms', file=sys.stderr)
            if conn.close_after:
                break
        self._want_write(conn)

    def _queue(self, conn, resp, req, close=False):
        h = resp.headers
        body = resp.body
        head_only = req is not None and req.method == "HEAD"
        # Compress text bodies when the client accepts gzip.
        if (req is not None and isinstance(body, bytes) and len(body) > 1024 and resp.status == 200
                and "gzip" in (req.header("accept-encoding") or "") and COMPRESSIBLE.match(h.get("content-type", ""))
                and "content-encoding" not in h):
            body = gzip.compress(body, 6, mtime=0)
            h["content-encoding"] = "gzip"
            h["vary"] = "Accept-Encoding"
            h["content-length"] = str(len(body))
        chunked = False
        if resp.status in (204, 304) or (100 <= resp.status < 200):
            body = b""
            h.pop("content-length", None)
        elif isinstance(body, (bytes, bytearray)):
            h.setdefault("content-length", str(len(body)))
        elif "content-length" not in h:
            if req is not None and req.version == "HTTP/1.1":
                h["transfer-encoding"] = "chunked"; chunked = True
            else:
                close = True
        if close:
            h["connection"] = "close"
            conn.close_after = True
        elif req is not None and req.version == "HTTP/1.0":
            h["connection"] = "keep-alive"
        h.setdefault("date", email.utils.formatdate(usegmt=True))
        h.setdefault("server", "rawhttp/1.0")
        lines = [f"HTTP/1.1 {resp.status} {REASONS.get(resp.status, 'Unknown')}"]
        for k, v in h.items():
            lines.append(f"{'-'.join(p.capitalize() for p in k.split('-'))}: {v}")
        conn.out += ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
        if head_only:
            if not isinstance(body, (bytes, bytearray)) and hasattr(body, "close"):
                body.close()
        elif isinstance(body, (bytes, bytearray)):
            conn.out += body
        else:
            conn.stream, conn.stream_chunked = iter(body), chunked
        self._want_write(conn)

    def _want_write(self, conn):
        if conn.sock.fileno() == -1:
            return
        mask = selectors.EVENT_READ | (selectors.EVENT_WRITE if conn.out or conn.stream else 0)
        try:
            self.sel.modify(conn.sock, mask, conn)
        except (KeyError, ValueError):
            pass

    def _on_write(self, conn):
        while True:
            if not conn.out and conn.stream is not None:
                try:
                    chunk = next(conn.stream)
                    conn.out += (f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n") if conn.stream_chunked else chunk
                except StopIteration:
                    if conn.stream_chunked:
                        conn.out += b"0\r\n\r\n"
                    conn.stream = None
            if not conn.out:
                break
            try:
                n = conn.sock.send(conn.out)
            except (BlockingIOError, InterruptedError):
                break
            except OSError:
                return self._close(conn)
            del conn.out[:n]
            conn.last_active = time.monotonic()
            if conn.out:
                break  # kernel buffer full; wait for the next writable event
        if not conn.out and conn.stream is None and conn.close_after:
            return self._close(conn)
        self._want_write(conn)

    def _reap_idle(self):
        now = time.monotonic()
        for conn in list(self.conns.values()):
            idle = now - conn.last_active
            mid_request = conn.parser.buf or conn.parser.state != "head"
            if conn.out or conn.stream:
                continue
            if (mid_request and idle > self.header_timeout) or (not mid_request and idle > self.keepalive_timeout):
                self._close(conn)

    def _close(self, conn):
        fd = conn.sock.fileno()
        if fd == -1:
            return
        try:
            self.sel.unregister(conn.sock)
        except (KeyError, ValueError):
            pass
        self.conns.pop(fd, None)
        if conn.stream is not None and hasattr(conn.stream, "close"):
            conn.stream.close()
        try:
            conn.sock.close()
        except OSError:
            pass


def serve(app, host="127.0.0.1", port=8000, **kw):
    srv = Server(app, host, port, **kw)
    print(f"rawhttp listening on http://{host}:{srv.port}", file=sys.stderr)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
