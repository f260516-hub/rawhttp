import gzip
import http.client
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from rawhttp import App, Response, Server, static_files  # noqa: E402


def make_app(root):
    app = App()

    @app.route("/hello")
    def hello(req):
        return {"hello": req.query.get("name", "world")}

    @app.route("/echo", methods=["POST"])
    def echo(req):
        return Response(req.body, content_type="application/octet-stream")

    @app.route("/users/{id}")
    def user(req):
        return {"id": req.params["id"]}

    @app.route("/big")
    def big(req):
        return Response("x" * 50000, content_type="text/plain")

    @app.route("/stream")
    def stream(req):
        return Response((f"part{i};".encode() for i in range(4)), content_type="text/plain")

    @app.route("/boom")
    def boom(req):
        raise RuntimeError("bug")

    static_files(app, "/static", root)
    return app


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = cls.tmp.name
        with open(os.path.join(cls.root, "index.html"), "w") as f:
            f.write("<h1>home</h1>")
        cls.data = os.urandom(300000)
        with open(os.path.join(cls.root, "blob.bin"), "wb") as f:
            f.write(cls.data)
        with open(os.path.join(os.path.dirname(cls.root), "secret.txt"), "w") as f:
            f.write("top secret")
        cls.server = Server(make_app(cls.root), port=0, keepalive_timeout=1.0, header_timeout=1.0, log=False)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join(2)
        os.remove(os.path.join(os.path.dirname(cls.root), "secret.txt"))
        cls.tmp.cleanup()

    def conn(self):
        c = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=5)
        self.addCleanup(c.close)
        return c

    def raw(self, data, read_for=0.3):
        s = socket.create_connection(("127.0.0.1", self.server.port), timeout=3)
        s.sendall(data)
        s.settimeout(read_for)
        out = b""
        try:
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                out += chunk
        except socket.timeout:
            pass
        s.close()
        return out

    def test_json_route_and_query(self):
        c = self.conn(); c.request("GET", "/hello?name=Aoun")
        r = c.getresponse()
        self.assertEqual(r.status, 200)
        self.assertEqual(r.getheader("Content-Type"), "application/json")
        self.assertEqual(json.loads(r.read()), {"hello": "Aoun"})

    def test_path_params_404_405(self):
        c = self.conn()
        c.request("GET", "/users/42"); self.assertEqual(json.loads(c.getresponse().read()), {"id": "42"})
        c.request("GET", "/nope"); r = c.getresponse(); r.read(); self.assertEqual(r.status, 404)
        c.request("DELETE", "/hello"); r = c.getresponse(); r.read()
        self.assertEqual(r.status, 405); self.assertIn("GET", r.getheader("Allow"))

    def test_keep_alive_reuses_one_connection(self):
        c = self.conn()
        for i in range(20):
            c.request("POST", "/echo", body=f"msg {i}".encode())
            self.assertEqual(c.getresponse().read(), f"msg {i}".encode())
        self.assertIsNotNone(c.sock)

    def test_pipelining_preserves_order(self):
        reqs = b"".join(f"GET /users/{i} HTTP/1.1\r\nHost: x\r\n\r\n".encode() for i in range(5))
        out = self.raw(reqs)
        ids = [json.loads(part.split(b"\r\n\r\n", 1)[1][:20].split(b"}")[0] + b"}")["id"] for part in out.split(b"HTTP/1.1 200 OK")[1:]]
        self.assertEqual(ids, ["0", "1", "2", "3", "4"])

    def test_chunked_request_and_streamed_response(self):
        out = self.raw(b"POST /echo HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n2\r\nde\r\n0\r\n\r\n")
        self.assertTrue(out.endswith(b"abcde"))
        c = self.conn(); c.request("GET", "/stream"); r = c.getresponse()
        self.assertEqual(r.getheader("Transfer-Encoding"), "chunked")
        self.assertEqual(r.read(), b"part0;part1;part2;part3;")

    def test_gzip_negotiation(self):
        c = self.conn(); c.request("GET", "/big", headers={"Accept-Encoding": "gzip, br"})
        r = c.getresponse(); body = r.read()
        self.assertEqual(r.getheader("Content-Encoding"), "gzip")
        self.assertLess(len(body), 1000)
        self.assertEqual(gzip.decompress(body), b"x" * 50000)
        c.request("GET", "/big"); r = c.getresponse()
        self.assertIsNone(r.getheader("Content-Encoding")); self.assertEqual(len(r.read()), 50000)

    def test_static_files_etag_and_ranges(self):
        c = self.conn()
        c.request("GET", "/static/blob.bin"); r = c.getresponse(); body = r.read()
        self.assertEqual(body, self.data)
        etag = r.getheader("ETag")
        c.request("GET", "/static/blob.bin", headers={"If-None-Match": etag}); r = c.getresponse()
        self.assertEqual(r.status, 304); self.assertEqual(r.read(), b"")
        c.request("GET", "/static/blob.bin", headers={"Range": "bytes=100-199"}); r = c.getresponse()
        self.assertEqual(r.status, 206); self.assertEqual(r.read(), self.data[100:200])
        self.assertEqual(r.getheader("Content-Range"), f"bytes 100-199/{len(self.data)}")
        c.request("GET", "/static/blob.bin", headers={"Range": "bytes=-10"}); r = c.getresponse()
        self.assertEqual(r.read(), self.data[-10:])
        c.request("GET", "/static/blob.bin", headers={"Range": "bytes=999999-"}); r = c.getresponse(); r.read()
        self.assertEqual(r.status, 416)
        c.request("GET", "/static/"); r = c.getresponse()
        self.assertEqual(r.read(), b"<h1>home</h1>")

    def test_path_traversal_is_blocked(self):
        for path in ["/static/../secret.txt", "/static/%2e%2e/secret.txt", "/static/..%2fsecret.txt"]:
            out = self.raw(f"GET {path} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode())
            self.assertNotIn(b"top secret", out, path)
            self.assertTrue(out.startswith(b"HTTP/1.1 403") or out.startswith(b"HTTP/1.1 404"), out[:40])

    def test_head_has_headers_but_no_body(self):
        c = self.conn(); c.request("HEAD", "/big"); r = c.getresponse()
        self.assertEqual(r.getheader("Content-Length"), "50000"); self.assertEqual(r.read(), b"")

    def test_malformed_requests_get_400_and_close(self):
        out = self.raw(b"BROKEN REQUEST\r\n\r\n")
        self.assertTrue(out.startswith(b"HTTP/1.1 400"))
        self.assertIn(b"Connection: close", out)

    def test_handler_exception_returns_500_and_server_survives(self):
        c = self.conn(); c.request("GET", "/boom"); r = c.getresponse(); r.read()
        self.assertEqual(r.status, 500)
        c.request("GET", "/hello"); self.assertEqual(c.getresponse().status, 200)

    def test_expect_100_continue(self):
        out = self.raw(b"POST /echo HTTP/1.1\r\nHost: x\r\nContent-Length: 4\r\nExpect: 100-continue\r\n\r\n", read_for=0.2)
        self.assertTrue(out.startswith(b"HTTP/1.1 100 Continue"))

    def test_slow_client_is_disconnected(self):
        s = socket.create_connection(("127.0.0.1", self.server.port))
        s.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n")  # never finishes the headers
        s.settimeout(5)
        t = time.time()
        self.assertEqual(s.recv(100), b"")
        self.assertLess(time.time() - t, 4)
        s.close()

    def test_many_concurrent_connections(self):
        results = []

        def worker():
            c = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=5)
            for _ in range(5):
                c.request("GET", "/hello"); results.append(c.getresponse().read())
            c.close()
        threads = [threading.Thread(target=worker) for _ in range(40)]
        for t in threads: t.start()
        for t in threads: t.join()
        self.assertEqual(len(results), 200)
        self.assertTrue(all(r == b'{"hello":"world"}' for r in results))


if __name__ == "__main__":
    unittest.main()
