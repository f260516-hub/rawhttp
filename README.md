# rawhttp

**An HTTP/1.1 web server written from raw sockets in pure Python**, with no dependencies and no `http.server`, `asyncio` or framework underneath. It runs its own event loop on the operating system's readiness API (epoll on Linux, kqueue on macOS) and serves thousands of keep-alive connections from a single thread.

On a 4-core cloud VM the demo API handles **about 22,000 requests per second** across 50 keep-alive connections, with a p99 latency of 3.4 ms (`tools/bench.py`, request logging on).

```python
from rawhttp import App, Response, serve, static_files

app = App()

@app.route("/api/users/{id}")
def user(req):
    return {"id": req.params["id"], "q": req.query.get("q")}

@app.route("/api/upload", methods=["POST"])
def upload(req):
    return Response.json({"bytes": len(req.body)}, status=201)

static_files(app, "/", "public")
serve(app, port=8000)
```

## What it implements

**Protocol (RFC 9112)**
- Incremental request parser: works with any fragmentation, down to one byte per `recv`, and with **pipelined** requests in a single read
- `Content-Length` and **chunked** request bodies (with chunk extensions and trailers); `Expect: 100-continue`
- Persistent connections (HTTP/1.1 default, HTTP/1.0 `keep-alive`), `HEAD`, `Connection: close`
- Streaming responses with **chunked transfer encoding** from any Python iterator
- **Security hardening:** rejects requests with both `Content-Length` and `Transfer-Encoding` (request smuggling), duplicate `Content-Length`/`Host`, obsolete header folding, bad tokens; limits on header size (431), header count and body size (413); a missing `Host` on HTTP/1.1 is a 400
- **Slowloris protection:** clients that stop mid-request or sit idle are disconnected after a timeout

**Server features**
- Router with path parameters (`/users/{id}`, `/files/{path:*}`), automatic `405` with an `Allow` header, middleware chain
- Return a dict/list (JSON), str (HTML or text), bytes, `None` (204) or a `Response`
- **Static files** with `ETag` and `Last-Modified`, conditional requests (`304 Not Modified`), **byte ranges** (`206`, suffix ranges, `416`), MIME types, and path-traversal protection (including percent-encoded `..`)
- **gzip compression** negotiated from `Accept-Encoding` for text responses, with `Vary`
- Large files are streamed in 64 KB pieces only as fast as the socket accepts them
- An exception in a handler returns a 500; the server keeps running

## Run it

```bash
python examples/app.py                                   # notes API + web page on http://127.0.0.1:8000
python tools/bench.py http://127.0.0.1:8000/api/notes -c 50 -d 5
python -m unittest discover -s tests                     # 21 tests
```

## Tests

21 tests: 7 parser tests (byte-by-byte fragmentation, pipelining, chunked bodies with extensions and trailers, HTTP/1.0 semantics, ten kinds of malformed or malicious requests including smuggling attempts, size limits) and 14 end-to-end tests against a live server on a random port: JSON routes, path parameters, 404/405, 20 requests over one keep-alive connection, pipelined responses in order, chunked uploads and streamed downloads, gzip negotiation, ETag/304, byte ranges, three path-traversal attempts, HEAD, malformed input, handler crashes, `100 Continue`, slow-client disconnection, and 40 concurrent clients.

## Code layout

```
rawhttp/parser.py   incremental HTTP/1.1 request parser
rawhttp/server.py   event loop, connections, response writer, router, static files
examples/app.py     demo notes API and page
tools/bench.py      keep-alive load generator (req/s and latency percentiles)
```

## Built with AI

This project was built openly with AI.

- **Aoun** chose the project, set the goals (a real HTTP/1.1 server from raw sockets, hardened against common attacks, measured and tested) and directs the work.
- **Claude** (Anthropic's AI assistant) wrote the server, the tests and this README.
- Tests run on every push with GitHub Actions.

## License

MIT
