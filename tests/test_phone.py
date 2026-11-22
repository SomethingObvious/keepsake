"""The phone link answers only with its code, queues what is sent and serves only what it lists."""

import http.client
import urllib.parse
from pathlib import Path

import pytest

from keepsake import phone


def fetch(url: str, body: bytes | None = None) -> tuple[int, bytes]:
    """Return the status and body of a request, errors included."""
    parts = urllib.parse.urlsplit(url)
    connection = http.client.HTTPConnection("127.0.0.1", parts.port, timeout=5)
    headers = {"Content-Type": "application/x-www-form-urlencoded"} if body else {}
    connection.request("POST" if body else "GET", parts.path, body, headers)
    answer = connection.getresponse()
    try:
        return answer.status, answer.read()
    finally:
        connection.close()


def test_only_the_code_holder_gets_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A guessed code, a path or an unlisted file all get the same 404."""
    monkeypatch.setattr(phone, "own_address", lambda: "127.0.0.1")
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"video")
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"no")
    queued: list[str] = []

    def add(text: str) -> int:
        queued.append(text)
        return 1

    link = phone.Link(add, lambda: [clip])
    status = link.start()
    try:
        url = str(status["url"])
        base = url.rsplit("/", 2)[0]
        assert status["on"]
        assert "<svg" in str(status["qr"])
        assert fetch(url)[0] == 200
        assert fetch(base + "/wrongcode1/")[0] == 404
        assert fetch(url + "f/" + phone.file_id(clip)) == (200, b"video")
        assert fetch(url + "f/" + phone.file_id(secret))[0] == 404
        form = urllib.parse.urlencode({"links": "https://example.com/v/1"}).encode()
        code, page = fetch(url + "add", form)
        assert code == 200
        assert b"Added 1 to the queue." in page
        assert queued == ["https://example.com/v/1"]
        link.send([secret])
        assert fetch(url + "f/" + phone.file_id(secret)) == (200, b"no")
    finally:
        link.stop()
    assert link.status()["on"] is False
