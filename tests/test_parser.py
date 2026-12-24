import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from rawhttp.parser import HTTPError, RequestParser  # noqa: E402

GET = b"GET /a%20b?x=1&y=two HTTP/1.1\r\nHost: example\r\nUser-Agent: t\r\n\r\n"


class ParserTests(unittest.TestCase):
    def test_simple_get(self):
        [r] = RequestParser().feed(GET)
        self.assertEqual((r.method, r.path, r.query, r.version), ("GET", "/a b", {"x": "1", "y": "two"}, "HTTP/1.1"))
        self.assertEqual(r.header("user-agent"), "t")
        self.assertTrue(r.keep_alive)

    def test_byte_by_byte_fragmentation(self):
        p = RequestParser()
        msg = b"POST /n HTTP/1.1\r\nHost: h\r\nContent-Length: 11\r\n\r\nhello world"
        got = []
        for i in range(len(msg)):
            got += p.feed(msg[i:i + 1])
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].body, b"hello world")

    def test_pipelined_requests_in_one_read(self):
        msg = GET + b"POST /p HTTP/1.1\r\nHost: h\r\nContent-Length: 3\r\n\r\nabc" + GET
        reqs = RequestParser().feed(msg)
        self.assertEqual([r.method for r in reqs], ["GET", "POST", "GET"])
        self.assertEqual(reqs[1].body, b"abc")

    def test_chunked_body_with_extensions_and_trailers(self):
        msg = (b"POST /c HTTP/1.1\r\nHost: h\r\nTransfer-Encoding: chunked\r\n\r\n"
               b"5;ext=1\r\nhello\r\n6\r\n world\r\n0\r\nX-Trailer: yes\r\n\r\n")
        [r] = RequestParser().feed(msg)
        self.assertEqual(r.body, b"hello world")

    def test_http10_defaults_to_close(self):
        [r] = RequestParser().feed(b"GET / HTTP/1.0\r\n\r\n")
        self.assertFalse(r.keep_alive)
        [r] = RequestParser().feed(b"GET / HTTP/1.0\r\nConnection: keep-alive\r\n\r\n")
        self.assertTrue(r.keep_alive)

    def test_rejections(self):
        cases = [
            (b"GARBAGE\r\n\r\n", 400),
            (b"GET / HTTP/2.0\r\nHost: h\r\n\r\n", 505),
            (b"GET / HTTP/1.1\r\n\r\n", 400),  # missing Host
            (b"GET / HTTP/1.1\r\nHost: h\r\nBad Header\r\n\r\n", 400),
            (b"GET / HTTP/1.1\r\nHost: h\r\n folded\r\n\r\n", 400),
            (b"POST / HTTP/1.1\r\nHost: h\r\nContent-Length: 5\r\nTransfer-Encoding: chunked\r\n\r\n", 400),  # smuggling
            (b"POST / HTTP/1.1\r\nHost: h\r\nContent-Length: 1\r\nContent-Length: 2\r\n\r\n", 400),
            (b"POST / HTTP/1.1\r\nHost: h\r\nContent-Length: -1\r\n\r\n", 400),
            (b"POST / HTTP/1.1\r\nHost: h\r\nTransfer-Encoding: gzip\r\n\r\n", 501),
            (b"POST / HTTP/1.1\r\nHost: h\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n", 400),
        ]
        for raw, status in cases:
            with self.assertRaises(HTTPError, msg=raw) as cm:
                RequestParser().feed(raw)
            self.assertEqual(cm.exception.status, status, raw)

    def test_limits(self):
        with self.assertRaises(HTTPError) as cm:
            RequestParser().feed(b"GET / HTTP/1.1\r\nHost: h\r\nX: " + b"a" * 20000)
        self.assertEqual(cm.exception.status, 431)
        with self.assertRaises(HTTPError) as cm:
            RequestParser(max_body=10).feed(b"POST / HTTP/1.1\r\nHost: h\r\nContent-Length: 11\r\n\r\n")
        self.assertEqual(cm.exception.status, 413)


if __name__ == "__main__":
    unittest.main()
