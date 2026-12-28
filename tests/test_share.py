"""Temporary download links; InvokeAI is mocked."""

import asyncio
import json
import os
import re
import stat
import time

import httpx
import pytest

from mcp_server_invokeai import server as mod
from mcp_server_invokeai.share import ShareStore, from_config

VIDEO = b"\x00\x00\x00 ftypisom" + b"x" * 5000
OUTPUT = {"video": {"video_name": "abc.mp4"}, "width": 832, "height": 480, "num_frames": 33}
BASE = "https://mcp.example.com/invokeai-files"


def _wire(monkeypatch, tmp_path, status=200, body=VIDEO, **limits):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(status, content=body)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://invokeai.invalid")
    monkeypatch.setattr(mod, "get_client", lambda: client)
    monkeypatch.setattr(mod, "SHARES", ShareStore(str(tmp_path), BASE + "/", **limits))
    return calls


def _text():
    return asyncio.run(mod._video_result("b1", OUTPUT, "none"))[0].text


def _shared(text, tmp_path):
    code = re.search(re.escape(BASE) + r"/([A-Za-z0-9_-]{43})/abc\.mp4", text).group(1)
    return tmp_path / code / "abc.mp4"


def test_link_serves_the_whole_file_and_is_reused(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path)
    old = os.umask(0o077)
    try:
        first = _text()
    finally:
        os.umask(old)
    path = _shared(first, tmp_path)
    assert path.read_bytes() == VIDEO
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o755
    assert _text() == first
    assert len(calls) == 1 and len(list(tmp_path.iterdir())) == 1


def test_expired_share_is_removed_and_foreign_files_stay(monkeypatch, tmp_path):
    _wire(monkeypatch, tmp_path)
    (tmp_path / "keep").mkdir()
    path = _shared(_text(), tmp_path)
    past = time.time() - 25 * 3600
    for directory in (path.parent, tmp_path / "keep"):
        os.utime(directory, (past, past))
    new = _shared(_text(), tmp_path)
    assert not path.parent.exists() and new.exists() and new != path
    assert (tmp_path / "keep").exists()


@pytest.mark.parametrize("kwargs", [
    {"status": 500}, {"body": b""}, {"max_bytes": "100"}, {"total_bytes": 100},
    {"body": b"<html>not a video</html>"},
])
def test_failure_keeps_the_answer_and_leaves_nothing(monkeypatch, tmp_path, kwargs):
    _wire(monkeypatch, tmp_path, **kwargs)
    text = _text()
    assert "Video generated successfully" in text
    assert "could not be created" in text and BASE not in text
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("directory,url", [("", BASE), ("relative", BASE), ("/tmp/x", ""), ("/tmp/x", "file:///x")])
def test_off_unless_both_settings_are_usable(monkeypatch, directory, url):
    monkeypatch.setattr(mod, "SHARES", ShareStore(directory, url))
    assert "Download link" not in _text()


@pytest.mark.parametrize("name", ["../x.mp4", "a/b.mp4", ".partial", "*.mp4", "", "setup.exe", "page.html"])
def test_unexpected_names_are_not_published(name):
    assert not ShareStore.valid_name(name)


def test_log_does_not_contain_the_code(monkeypatch, tmp_path, caplog):
    _wire(monkeypatch, tmp_path)
    code = _shared(_text(), tmp_path).parent.name
    assert code not in caplog.text


def test_another_account_does_not_get_the_same_link(monkeypatch, tmp_path):
    _wire(monkeypatch, tmp_path, owner="alice")
    first = _text()
    calls = _wire(monkeypatch, tmp_path, owner="bob")
    assert _shared(_text(), tmp_path) != _shared(first, tmp_path)
    assert len(calls) == 1


def test_parallel_writers_cannot_exceed_the_total_cap(tmp_path):
    store = ShareStore(str(tmp_path), "https://example.test/files", total_bytes=100)

    async def chunks():
        yield b"\0\0\0\x18ftypmp42" + b"x" * 40
        other = tmp_path / ("a" * 43)  # another process wrote its share meanwhile
        other.mkdir()
        (other / ".partial").write_bytes(b"x" * 80)

    with pytest.raises(ValueError, match="full"):
        asyncio.run(store.publish("v.mp4", chunks()))
    assert not list(tmp_path.glob("*/v.mp4"))


@pytest.mark.parametrize("base_url, enabled", [
    ("http://ours:9090/", True), ("http://theirs:9090", False),
])
def test_only_the_listed_invokeai_is_shared(tmp_path, base_url, enabled):
    config = tmp_path / "share.json"
    config.write_text(json.dumps({"directory": str(tmp_path), "url": BASE, "invokeai_urls": ["http://ours:9090"]}))
    assert from_config(config, base_url, "o").enabled is enabled


@pytest.mark.parametrize("content", [None, "not json", "[]", "{}"])
def test_missing_or_broken_configuration_disables_sharing(tmp_path, content):
    config = tmp_path / "share.json"
    if content is not None:
        config.write_text(content)
    assert not from_config(config, "http://ours:9090", "o").enabled


def test_environment_cannot_enable_sharing(monkeypatch, tmp_path):
    monkeypatch.setenv("INVOKEAI_SHARE_DIR", str(tmp_path))
    monkeypatch.setenv("INVOKEAI_SHARE_URL", BASE)
    assert not from_config(tmp_path / "none.json", mod.INVOKEAI_BASE_URL, "o").enabled
