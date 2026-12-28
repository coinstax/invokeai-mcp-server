"""Every response must fit the MCP client's limit for one server-sent event."""

import asyncio
import base64
import importlib
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from fastmcp import Client
from mcp import ClientSession
from mcp.client.streamable_http import DEFAULT_MAX_SSE_EVENT_SIZE, streamable_http_client
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

NAME = "clip.mp4"
KIB = 1024


def _noise(size, mode="RGB", fmt="PNG"):
    """A picture that does not compress, so previews reach their size limit."""
    image = Image.frombytes(mode, size, os.urandom(size[0] * size[1] * len(mode)))
    output = io.BytesIO()
    image.save(output, fmt)
    return output.getvalue()


GRID = _noise((1536, 1536))
PICTURE = _noise((1200, 1200))  # over 4 MB, like an upscaled image


def _answer(path, video):
    output = {"type": "video_output", "video": {"video_name": NAME},
              "width": 832, "height": 480, "num_frames": 33}
    answers = {
        "/api/v1/queue/default/b/batch-1/status": {"completed": 1, "total": 1, "failed": 0},
        "/api/v1/queue/default/item_ids": {"item_ids": [5]},
        "/api/v1/queue/default/i/5": {"batch_id": "batch-1", "session": {
            "source_prepared_mapping": {"save_video": ["p"]}, "results": {"p": output}}},
        f"/api/v1/videos/i/{NAME}": {"file_size_bytes": len(video)},
        "/api/v1/images/i/pic.png/urls": {"image_url": "api/v1/images/i/pic.png/full"},
    }
    if path in answers:
        return "application/json", json.dumps(answers[path]).encode()
    if path == f"/api/v1/videos/i/{NAME}/full":
        return "video/mp4", video
    if path in ("/api/v1/images/i/pic.png/full", f"/api/v1/videos/i/{NAME}/thumbnail"):
        return "image/png", PICTURE
    return None


@pytest.fixture
def setup(monkeypatch):
    def make(video_size, inline=None, response=None):
        for name, value in (("INVOKEAI_MAX_INLINE_BYTES", inline), ("INVOKEAI_MAX_RESPONSE_BYTES", response)):
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, str(value))
        mod = importlib.reload(importlib.import_module("mcp_server_invokeai.server"))
        video = os.urandom(video_size)

        def backend(request):
            found = _answer(request.url.path, video)
            if found is None:
                return httpx.Response(404, json={"detail": "not found"})
            return httpx.Response(200, headers={"content-type": found[0]}, content=found[1])

        monkeypatch.setattr(mod, "http_client", httpx.AsyncClient(
            base_url="http://invokeai.test", transport=httpx.MockTransport(backend)))
        monkeypatch.setattr(mod.media, "ffmpeg_path", lambda: "/usr/bin/ffmpeg")
        monkeypatch.setattr(mod.media, "frame_grid", lambda video, frames: GRID)
        return mod, video
    return make


def _wire(result):
    """Bytes of the SSE event that carries this result."""
    message = {"jsonrpc": "2.0", "id": 1000000,
               "result": result.model_dump(mode="json", by_alias=True, exclude_none=True)}
    return len(f"event: message\r\ndata: {json.dumps(message, separators=(',', ':'), ensure_ascii=False)}\r\n\r\n".encode())


def _call(mod, include_media, batch="batch-1"):
    async def run():
        async with Client(mod.mcp) as client:
            return await client.call_tool_mcp("get_generation_result", {"batch_id": batch, "include_media": include_media})
    result = asyncio.run(run())
    assert not result.is_error, result.content
    assert _wire(result) <= mod.MAX_TOOL_RESPONSE_BYTES
    return result


def _read(mod, uri):
    async def run():
        async with Client(mod.mcp) as client:
            return await client.read_resource_mcp(uri)
    result = asyncio.run(run())
    assert _wire(result) <= mod.MAX_TOOL_RESPONSE_BYTES
    return result.contents[0]


def _types(result):
    return [c.type for c in result.content]


def test_defaults(setup):
    mod, _ = setup(10)
    assert mod.MAX_TOOL_RESPONSE_BYTES == 960 * KIB < DEFAULT_MAX_SSE_EVENT_SIZE
    assert mod.MAX_INLINE_BYTES == 512 * KIB


def test_inline_that_fits_keeps_the_preview(setup):
    mod, video = setup(100 * KIB)
    result = _call(mod, "inline")
    assert _types(result) == ["text", "image", "resource", "resource_link"]
    assert base64.b64decode(result.content[2].resource.blob) == video


def test_inline_that_fits_only_without_the_preview(setup):
    mod, video = setup(500 * KIB)
    result = _call(mod, "inline")
    assert _types(result) == ["text", "resource", "resource_link"]
    assert base64.b64decode(result.content[1].resource.blob) == video
    assert "preview picture was left out" in result.content[0].text


def test_inline_over_the_response_budget(setup):
    mod, _ = setup(900 * KIB, inline=8 * KIB * KIB)
    result = _call(mod, "inline")
    assert _types(result) == ["text", "image", "resource_link"]
    text = result.content[0].text
    assert f"{900 * KIB} bytes" in text and f"INVOKEAI_MAX_RESPONSE_BYTES={960 * KIB}" in text


def test_inline_over_the_file_limit(setup):
    mod, _ = setup(600 * KIB)
    result = _call(mod, "inline")
    assert _types(result) == ["text", "image", "resource_link"]
    assert f"({600 * KIB} bytes, limit INVOKEAI_MAX_INLINE_BYTES={512 * KIB})" in result.content[0].text


@pytest.mark.parametrize("response", [256 * KIB, 400 * KIB, None])
@pytest.mark.parametrize("size", [10, 90 * KIB, 190 * KIB, 500 * KIB, 700 * KIB, 800 * KIB])
@pytest.mark.parametrize("include_media", ["preview", "inline", "none"])
def test_no_response_exceeds_the_budget(setup, response, size, include_media):
    mod, _ = setup(size, inline=8 * KIB * KIB, response=response)
    _call(mod, include_media)  # _call checks the serialized size


def test_repeated_video_call_counts_its_extra_text(setup, monkeypatch):
    mod, _ = setup(100 * KIB)

    async def existing(tool, key):
        return "batch-1"

    monkeypatch.setattr(mod, "_lookup", existing)

    async def run():
        async with Client(mod.mcp) as client:
            return await client.call_tool_mcp("generate_video", {
                "image_path": "a.png", "prompt": "blink", "idempotency_key": "k", "include_media": "inline"})

    result = asyncio.run(run())
    assert _types(result) == ["text", "text", "image", "resource", "resource_link"]
    assert _wire(result) <= mod.MAX_TOOL_RESPONSE_BYTES


def test_image_result_fits_the_smallest_budget(setup, monkeypatch):
    mod, _ = setup(10, response=1)
    assert mod.MAX_TOOL_RESPONSE_BYTES == mod.MIN_TOOL_RESPONSE_BYTES

    async def completed(batch_id, timeout):
        return {"result": {"outputs": {"a": {"type": "image_output", "image": {"image_name": "pic.png"}}}}}

    monkeypatch.setattr(mod, "wait_for_completion", completed)
    assert _types(_call(mod, "preview")) == ["text", "image", "resource_link"]


@pytest.mark.parametrize("response, inline, variable", [
    (None, None, "INVOKEAI_MAX_INLINE_BYTES"),
    (256 * KIB, 8 * KIB * KIB, "INVOKEAI_MAX_RESPONSE_BYTES"),
])
def test_video_resource_over_the_budget_is_an_error(setup, response, inline, variable):
    mod, _ = setup(900 * KIB, inline=inline, response=response)
    with pytest.raises(Exception, match=rf"too large to transfer \({900 * KIB} bytes, limit \d+ bytes set by {variable}"):
        _read(mod, f"invokeai://videos/{NAME}")


@pytest.mark.parametrize("response, inline", [(None, None), (256 * KIB, None), (None, 8 * KIB * KIB)])
def test_large_image_resource_comes_downscaled(setup, response, inline):
    mod, _ = setup(10, inline=inline, response=response)
    content = _read(mod, "invokeai://images/pic.png")
    data = base64.b64decode(content.blob)
    assert str(content.uri) == "invokeai://images/pic.png" and content.mime_type == "image/png"
    assert content.meta["downscaled"] is True and content.meta["originalBytes"] == len(PICTURE)
    image = Image.open(io.BytesIO(data))
    assert image.format == "PNG" and image.width < 1200


@pytest.mark.parametrize("inline", [0, 10])
def test_image_resource_that_cannot_shrink_is_an_error(setup, inline):
    mod, _ = setup(10, inline=inline)
    with pytest.raises(Exception, match=f"too large.*limit {inline} bytes set by INVOKEAI_MAX_INLINE_BYTES"):
        _read(mod, "invokeai://images/pic.png")


# ---- a real MCP client over streamable HTTP with its default max_sse_event_size


class _FakeInvokeAI(BaseHTTPRequestHandler):
    video = b""

    def do_GET(self):
        found = _answer(self.path.split("?")[0], self.video)
        status, (kind, body) = (200, found) if found else (404, ("application/json", b'{"detail":"no"}'))
        self.send_response(status)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def served():
    """Start the server over streamable HTTP against a fake InvokeAI on localhost."""
    running = []

    def start(video_size, **environment):
        handler = type("Handler", (_FakeInvokeAI,), {"video": os.urandom(video_size)})
        backend = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=backend.serve_forever, daemon=True).start()
        port = _free_port()
        env = {k: v for k, v in os.environ.items() if not k.startswith("INVOKEAI_")}
        env.update(INVOKEAI_BASE_URL=f"http://127.0.0.1:{backend.server_port}", PYTHONPATH=str(ROOT), **environment)
        process = subprocess.Popen([sys.executable, "-c", (
            "from mcp_server_invokeai import server; "
            f"server.mcp.run(transport='http', host='127.0.0.1', port={port}, show_banner=False)"
        )], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        running.append((process, backend))
        for _ in range(200):
            assert process.poll() is None, "the server did not start"
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                return f"http://127.0.0.1:{port}/mcp", handler.video
            except OSError:
                time.sleep(0.1)
        pytest.fail("the server did not listen in time")

    yield start
    for process, backend in running:
        process.terminate()
        process.wait(timeout=10)
        backend.shutdown()
        backend.server_close()


def _over_http(url, action):
    async def run():
        async with streamable_http_client(url) as streams:  # default max_sse_event_size
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                return await action(session)

    async def limited():
        return await asyncio.wait_for(run(), 60)

    return asyncio.run(limited())


def _inline(session):
    return session.call_tool("get_generation_result", {"batch_id": "batch-1", "include_media": "inline"})


def test_http_inline_just_under_the_budget_arrives(served):
    # base64 of this video plus text, link and envelope is within 1 KiB of the budget
    size = (960 * KIB - 4096 - 1500) // 4 * 3
    url, video = served(size, INVOKEAI_MAX_INLINE_BYTES=str(KIB * KIB))
    result = _over_http(url, _inline)
    resource = next(c for c in result.content if c.type == "resource")
    assert base64.b64decode(resource.resource.blob) == video
    assert _wire(result) > 954 * KIB  # within 6 KiB of the budget


@pytest.mark.parametrize("size", [720 * KIB, 4 * KIB * KIB])
def test_http_inline_over_the_budget_is_explained(served, size):
    url, _ = served(size, INVOKEAI_MAX_INLINE_BYTES=str(8 * KIB * KIB))
    result = _over_http(url, _inline)
    assert not result.is_error
    assert [c.type for c in result.content] == ["text", "image", "resource_link"]
    assert f"{size} bytes" in result.content[0].text and "INVOKEAI_MAX_RESPONSE_BYTES" in result.content[0].text


def test_http_resources(served):
    url, _ = served(2 * KIB * KIB)

    async def action(session):
        image = await session.read_resource("invokeai://images/pic.png")
        try:
            await session.read_resource(f"invokeai://videos/{NAME}")
        except Exception as exc:
            return image, str(exc)

    image, error = _over_http(url, action)
    assert image.contents[0].meta["downscaled"] is True
    assert "too large to transfer" in error and "SSE stream ended" not in error


def test_http_control_a_larger_budget_breaks_the_client(served):
    """Why the budget exists: the same client cannot receive a 1 MiB event."""
    url, _ = served(900 * KIB, INVOKEAI_MAX_INLINE_BYTES=str(8 * KIB * KIB),
                    INVOKEAI_MAX_RESPONSE_BYTES=str(8 * KIB * KIB))
    with pytest.raises(BaseException) as error:
        _over_http(url, _inline)
    print("control:", repr(error.value))
