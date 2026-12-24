"""Incremental HTTP/1.1 request parser (RFC 9112).

Feed it bytes as they arrive from the socket, in any fragmentation; it yields
complete Request objects, including several pipelined requests in one read.
"""
from dataclasses import dataclass, field
from urllib.parse import parse_qs, unquote, urlsplit

MAX_LINE = 8192
MAX_HEADERS_BYTES = 16384
MAX_HEADERS = 100
TOKEN_CHARS = set("!#$%&'*+-.^_`|~0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ")


class HTTPError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass
class Request:
    method: str
    target: str
    version: str
    headers: dict            # lower-case name -> value (repeated headers joined with ", ")
    body: bytes = b""
    path: str = ""
    query: dict = field(default_factory=dict)
    params: dict = field(default_factory=dict)  # filled in by the router

    def header(self, name, default=None):
        return self.headers.get(name.lower(), default)

    @property
    def keep_alive(self):
        conn = self.header("connection", "").lower()
        if self.version == "HTTP/1.0":
            return "keep-alive" in conn
        return "close" not in conn

    def json(self):
        import json
        return json.loads(self.body.decode("utf-8") or "null")


class RequestParser:
    def __init__(self, max_body=10 * 1024 * 1024):
        self.buf = bytearray()
        self.max_body = max_body
        self._reset()

    def _reset(self):
        self.state = "head"
        self.req = None
        self.remaining = 0
        self.chunks = bytearray()
        self.expect_continue = False

    def feed(self, data):
        """Add bytes; return a list of complete requests (possibly empty)."""
        self.buf += data
        out = []
        while True:
            if self.state == "head":
                if not self._parse_head():
                    break
            if self.state == "body":
                if len(self.buf) < self.remaining:
                    break
                self.req.body = bytes(self.buf[:self.remaining])
                del self.buf[:self.remaining]
                out.append(self.req); self._reset()
            elif self.state == "chunk-size":
                if not self._parse_chunk_size():
                    break
            elif self.state == "chunk-data":
                if len(self.buf) < self.remaining + 2:
                    break
                if self.buf[self.remaining:self.remaining + 2] != b"\r\n":
                    raise HTTPError(400, "chunk not terminated by CRLF")
                self.chunks += self.buf[:self.remaining]
                del self.buf[:self.remaining + 2]
                self.state = "chunk-size"
            elif self.state == "trailers":
                end = self.buf.find(b"\r\n")
                if end < 0:
                    if len(self.buf) > MAX_LINE:
                        raise HTTPError(431, "trailer too large")
                    break
                line = bytes(self.buf[:end]); del self.buf[:end + 2]
                if line == b"":
                    self.req.body = bytes(self.chunks)
                    out.append(self.req); self._reset()
            elif self.state == "done":
                out.append(self.req); self._reset()
        return out

    def _parse_head(self):
        # Tolerate stray CRLFs between pipelined requests (RFC 9112 §2.2).
        while self.buf.startswith(b"\r\n"):
            del self.buf[:2]
        end = self.buf.find(b"\r\n\r\n")
        if end < 0:
            if len(self.buf) > MAX_HEADERS_BYTES:
                raise HTTPError(431, "request header fields too large")
            return False
        if end > MAX_HEADERS_BYTES:
            raise HTTPError(431, "request header fields too large")
        head = bytes(self.buf[:end]).decode("latin-1")
        del self.buf[:end + 4]
        lines = head.split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) != 3:
            raise HTTPError(400, "malformed request line")
        method, target, version = parts
        if not method or not set(method) <= TOKEN_CHARS:
            raise HTTPError(400, "invalid method")
        if version not in ("HTTP/1.1", "HTTP/1.0"):
            raise HTTPError(505 if version.startswith("HTTP/") else 400, "HTTP version not supported")
        if len(lines) - 1 > MAX_HEADERS:
            raise HTTPError(431, "too many headers")
        headers = {}
        for line in lines[1:]:
            if line[:1] in (" ", "\t"):
                raise HTTPError(400, "obsolete header folding is not allowed")
            name, sep, value = line.partition(":")
            if not sep or not name or not set(name) <= TOKEN_CHARS:
                raise HTTPError(400, f"malformed header line")
            name = name.lower()
            value = value.strip(" \t")
            if name in headers:
                if name in ("content-length", "host"):
                    raise HTTPError(400, f"duplicate {name} header")
                headers[name] += ", " + value
            else:
                headers[name] = value
        if version == "HTTP/1.1" and "host" not in headers:
            raise HTTPError(400, "missing Host header")
        split = urlsplit(target)
        if not target.startswith("/") and target != "*" and not split.scheme:
            raise HTTPError(400, "invalid request target")
        req = Request(method, target, version, headers, path=unquote(split.path) or "/",
                      query={k: v[-1] for k, v in parse_qs(split.query, keep_blank_values=True).items()})
        self.req = req
        self.expect_continue = headers.get("expect", "").lower() == "100-continue"
        te = headers.get("transfer-encoding", "").lower()
        cl = headers.get("content-length")
        if te:
            # Both headers at once is the classic request-smuggling setup: reject it.
            if cl is not None:
                raise HTTPError(400, "both Content-Length and Transfer-Encoding")
            if te != "chunked":
                raise HTTPError(501, "unsupported transfer encoding")
            self.state = "chunk-size"
        elif cl is not None:
            if not cl.isdigit():
                raise HTTPError(400, "invalid Content-Length")
            n = int(cl)
            if n > self.max_body:
                raise HTTPError(413, "request body too large")
            self.remaining = n
            self.state = "body"
        else:
            self.state = "done"
        return True

    def _parse_chunk_size(self):
        end = self.buf.find(b"\r\n")
        if end < 0:
            if len(self.buf) > MAX_LINE:
                raise HTTPError(400, "chunk size line too long")
            return False
        line = bytes(self.buf[:end]).split(b";")[0].strip()
        del self.buf[:end + 2]
        try:
            size = int(line, 16)
        except ValueError:
            raise HTTPError(400, "invalid chunk size")
        if size < 0:
            raise HTTPError(400, "invalid chunk size")
        if len(self.chunks) + size > self.max_body:
            raise HTTPError(413, "request body too large")
        if size == 0:
            self.state = "trailers"
        else:
            self.remaining = size
            self.state = "chunk-data"
        return True
