"""Demo: a small notes API plus a static site, served by rawhttp.

    python examples/app.py            then open http://127.0.0.1:8000
"""
import itertools
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from rawhttp import App, Response, serve, static_files  # noqa: E402

app = App()
notes = {}
ids = itertools.count(1)


@app.use
def timing(req, nxt):
    t = time.perf_counter()
    resp = nxt(req)
    resp.headers["server-timing"] = f"app;dur={(time.perf_counter() - t) * 1000:.2f}"
    return resp


@app.route("/api/notes", methods=["GET", "POST"])
def notes_collection(req):
    if req.method == "POST":
        data = req.json() or {}
        text = str(data.get("text", "")).strip()
        if not text:
            return Response.error(400, "text is required")
        note = {"id": next(ids), "text": text[:500], "created": int(time.time())}
        notes[note["id"]] = note
        return Response.json(note, 201)
    q = req.query.get("q", "").lower()
    return [n for n in notes.values() if q in n["text"].lower()]


@app.route("/api/notes/{id}", methods=["GET", "DELETE"])
def note_item(req):
    try:
        nid = int(req.params["id"])
    except ValueError:
        return Response.error(400, "id must be a number")
    if nid not in notes:
        return Response.error(404, "no such note")
    if req.method == "DELETE":
        del notes[nid]
        return None
    return notes[nid]


@app.route("/api/stream")
def stream(req):
    """Chunked transfer encoding: the body is sent as it is produced."""
    def gen():
        for i in range(5):
            yield f"tick {i}\n".encode()
    return Response(gen(), content_type="text/plain")


static_files(app, "/", os.path.join(os.path.dirname(__file__), "static"))

if __name__ == "__main__":
    serve(app, port=int(os.environ.get("PORT", 8000)))
