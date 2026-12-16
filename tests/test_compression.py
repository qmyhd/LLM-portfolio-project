"""JSON is gzipped for callers that accept it; chat never is, streamed or not."""

from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

from app.compression import JsonGZipMiddleware
from app.main import app as real_app

app = FastAPI()
app.add_middleware(JsonGZipMiddleware, minimum_size=1024)


@app.get("/big")
def big():
    return {"rows": ["abc"] * 2000}


@app.get("/small")
def small():
    return {"ok": True}


@app.post("/stocks/X/chat")
def chat():
    return StreamingResponse(iter(["word " * 500] * 3), media_type="text/plain")


client = TestClient(app)


def test_big_json_is_compressed_only_when_accepted():
    resp = client.get("/big", headers={"Accept-Encoding": "gzip"})
    assert resp.headers["content-encoding"] == "gzip" and "accept-encoding" in resp.headers["vary"].lower()
    assert int(resp.headers["content-length"]) < 1000 and len(resp.json()["rows"]) == 2000
    assert "content-encoding" not in client.get("/big", headers={"Accept-Encoding": "identity"}).headers


def test_small_responses_and_chat_are_left_alone():
    assert "content-encoding" not in client.get("/small", headers={"Accept-Encoding": "gzip"}).headers
    resp = client.post("/stocks/X/chat", headers={"Accept-Encoding": "gzip"})
    assert "content-encoding" not in resp.headers and resp.text.startswith("word ")


def test_the_api_uses_it():
    assert JsonGZipMiddleware in [m.cls for m in real_app.user_middleware]
