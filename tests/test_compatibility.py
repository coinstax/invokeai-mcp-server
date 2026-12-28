"""Clients keep tools/list from an older release, so every answer must satisfy its schemas.

published_output_schemas.json holds what releases published (commit -> tool -> outputSchema).
It is frozen: add a release, never edit or remove an entry.
"""

import asyncio
import importlib
import json
from pathlib import Path
import sys

import httpx
import jsonschema
import pytest
from fastmcp import Client
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PUBLISHED = json.loads((ROOT / "tests/data/published_output_schemas.json").read_text())
MP4 = b"mp4" * 100
PNG = __import__("base64").b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")

VIDEO = {"type": "video_output", "video": {"video_name": "clip.mp4"}, "width": 832, "height": 480, "num_frames": 33}
IMAGE = {"type": "image_output", "image": {"image_name": "pic.png"}}

# Every tool call that makes a job, with the output its job ends with.
CREATING = {
    "generate_video": ({"image_path": "a.png", "prompt": "blink"}, VIDEO),
    "generate_image": ({"prompt": "egg"}, IMAGE),
    "img2img": ({"image_path": "a.png", "prompt": "egg"}, IMAGE),
    "upscale_image": ({"image_path": "a.png"}, IMAGE),
}
STATES = {
    "completed": {"completed": 1, "total": 1},
    "pending": {"pending": 1, "total": 1},
    "running": {"in_progress": 1, "total": 1},
    "failed": {"failed": 1, "total": 1},
    "canceled": {"canceled": 1, "total": 1},
    "unknown": {"total": 0},
}


class Backend:
    def __init__(self):
        self.state, self.output, self.receipts, self.down = "completed", VIDEO, {}, False

    def __call__(self, request):
        path = request.url.path
        if self.down:
            raise httpx.ConnectError("refused", request=request)
        if path == "/openapi.json":
            return httpx.Response(200, json={"paths": {"/r": {"get": {"operationId": "get_enqueue_batch_receipt"}}}})
        if path.endswith("/enqueue_batch/receipt"):
            key = request.url.params["idempotency_key"]
            return httpx.Response(200, json=self.receipts[key]) if key in self.receipts else httpx.Response(404)
        if path.endswith("/enqueue_batch/acknowledge"):
            return httpx.Response(204)
        if path.endswith("/enqueue_batch"):
            key = json.loads(request.content)["batch"].get("idempotency_key")
            result = {"batch": {"batch_id": "batch-1"}, "item_ids": [5]}
            if key:
                self.receipts[key] = {**result["batch"], "item_ids": [5]}
            return httpx.Response(201, json=result)
        answers = {
            "/api/v1/queue/default/b/batch-1/status": {**STATES[self.state], "queue_id": "default"},
            "/api/v1/queue/default/item_ids": {"item_ids": [5]},
            "/api/v1/queue/default/i/5": {"batch_id": "batch-1", "error_type": "Error", "error_message": "boom",
                                          "session": {"source_prepared_mapping": {
                                              "save_video" if self.output is VIDEO else "save_image": ["p"]},
                                                      "results": {"p": self.output}}},
            "/api/v1/queue/default/status": {"queue": {"pending": 0}},
            "/api/v2/models/": {"models": [{"name": "m", "key": "k", "base": "sdxl"}]},
            "/api/v1/videos/i/clip.mp4": {"file_size_bytes": len(MP4)},
            "/api/v1/images/i/pic.png/urls": {"image_url": "api/v1/images/i/pic.png/full"},
            "/api/v1/images/i/a.png": {"image_name": "a.png", "width": 64, "height": 64},
        }
        if path in answers:
            return httpx.Response(200, json=answers[path])
        if path == "/api/v1/videos/i/clip.mp4/full":
            return httpx.Response(200, content=MP4)
        if path in ("/api/v1/images/i/pic.png/full", "/api/v1/videos/i/clip.mp4/thumbnail"):
            return httpx.Response(200, content=PNG)
        return httpx.Response(404, json={"detail": "Not Found"})


@pytest.fixture
def setup(monkeypatch):
    mod = importlib.reload(importlib.import_module("mcp_server_invokeai.server"))
    monkeypatch.setattr(mod, "MAX_WAIT_SECONDS", 0.05)  # undone after the test, unlike an env var read on reload
    backend = Backend()
    monkeypatch.setattr(mod, "http_client", httpx.AsyncClient(
        base_url="http://invokeai.test", transport=httpx.MockTransport(backend)))

    async def graph(*args, **kwargs):
        return {}

    for name in ("create_video_graph", "create_text2img_graph", "create_img2img_graph", "create_upscale_graph"):
        if hasattr(mod, name):
            monkeypatch.setattr(mod, name, graph)

    async def resolve(path):
        return "a.png"

    async def model(*args, **kwargs):
        return {"key": "k", "base": "sdxl", "name": "m", "type": "spandrel_image_to_image", "hash": "h"}

    async def key():
        return "k"

    async def upscalers(model_type="main"):
        return [await model()]

    monkeypatch.setattr(mod, "_resolve_image", resolve)
    monkeypatch.setattr(mod, "get_model_info", model)
    monkeypatch.setattr(mod, "default_model_key", key)
    real_models = mod.list_models
    monkeypatch.setattr(mod, "list_models", lambda t="main": upscalers(t) if t != "main" else real_models(t))
    monkeypatch.setattr(mod.media, "ffmpeg_path", lambda: None)
    return mod, backend


def check(name, result):
    """What a client holding any published tools/list does with this answer."""
    assert not result.is_error, result.content
    for release, tools in PUBLISHED.items():
        schema = tools.get(name)
        if schema is not None:
            assert result.structured_content is not None, f"{name}: no structuredContent for {release}"
            jsonschema.validate(result.structured_content, schema)
    if result.structured_content is not None:
        assert set(result.structured_content) == {"result"}
        assert result.structured_content["result"] == "\n\n".join(c.text for c in result.content if c.type == "text")


def call(mod, name, arguments):
    async def run():
        async with Client(mod.mcp) as client:
            return await client.call_tool_mcp(name, arguments)
    return asyncio.run(run())


def test_published_schemas_are_neither_removed_nor_narrowed(setup):
    mod, _ = setup
    current = {t.name: t.output_schema for t in asyncio.run(mod.mcp.list_tools())}
    for release, tools in PUBLISHED.items():
        for name, old in tools.items():
            assert name in current, f"{name} of {release} is gone"
            if old is None:
                continue
            new = current[name]
            assert new is not None, f"{name}: the output schema of {release} was removed"
            assert new["type"] == old["type"]
            assert set(new["required"]) == set(old["required"])
            assert new.get("additionalProperties", True) is not False
            assert new.get("x-fastmcp-wrap-result") == old.get("x-fastmcp-wrap-result")
            for field, definition in old["properties"].items():
                assert new["properties"][field] == definition


@pytest.mark.parametrize("include_media", ["preview", "inline", "none"])
@pytest.mark.parametrize("tool", CREATING)
def test_new_call_and_idempotent_repeat(setup, tool, include_media):
    mod, backend = setup
    arguments, backend.output = CREATING[tool]
    arguments = {**arguments, "idempotency_key": "k1"}
    if tool == "generate_video":
        arguments["include_media"] = include_media
    for _ in range(2):
        check(tool, call(mod, tool, arguments))


@pytest.mark.parametrize("state", [s for s in STATES if s != "completed"])
@pytest.mark.parametrize("tool", CREATING)
def test_repeat_in_every_state(setup, tool, state):
    mod, backend = setup
    arguments, backend.output = CREATING[tool]
    arguments = {**arguments, "idempotency_key": "k1"}
    backend.state = "pending"
    check(tool, call(mod, tool, arguments))
    backend.state = state
    result = call(mod, tool, arguments)
    if not result.is_error:  # clients do not validate error results
        check(tool, result)
    else:
        assert tool != "generate_video" and state in ("failed", "canceled", "unknown"), result.content


@pytest.mark.parametrize("state", ["completed", "pending", "running"])
@pytest.mark.parametrize("include_media", ["preview", "inline", "none"])
@pytest.mark.parametrize("output", [VIDEO, IMAGE], ids=["video", "image"])
def test_generation_result(setup, output, include_media, state):
    mod, backend = setup
    backend.output, backend.state = output, state
    result = call(mod, "get_generation_result", {"batch_id": "batch-1", "include_media": include_media})
    check("get_generation_result", result)
    assert result.structured_content is None  # never had a schema


@pytest.mark.parametrize("tool, arguments", [("get_queue_status", {}), ("list_models", {})])
def test_read_tools(setup, tool, arguments):
    mod, _ = setup
    check(tool, call(mod, tool, arguments))


@pytest.mark.parametrize("tool, arguments", [
    *[(tool, arguments) for tool, (arguments, _) in CREATING.items()],
    ("get_generation_result", {"batch_id": "batch-1"}),
    ("get_queue_status", {}),
    ("list_models", {}),
])
def test_unavailable_invokeai_is_an_error_result(setup, tool, arguments):
    mod, backend = setup
    backend.down = True
    assert call(mod, tool, arguments).is_error


# ---- a real client over streamable HTTP that still holds an old tools/list

SERVE = """
import sys
sys.path.insert(0, {tests!r})
import httpx, uvicorn
import test_compatibility as t
from mcp_server_invokeai import server as mod
backend = t.Backend()
mod.http_client = httpx.AsyncClient(base_url="http://invokeai.test", transport=httpx.MockTransport(backend))
async def graph(*a, **k): return {{}}
async def resolve(path): return "a.png"
mod.create_video_graph = graph
mod._resolve_image = resolve
mod.media.ffmpeg_path = lambda: None
mod.mcp.run(transport="http", host="127.0.0.1", port={port}, show_banner=False)
"""


@pytest.fixture
def url():
    import os
    import socket
    import subprocess
    import time
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if not k.startswith("INVOKEAI_")}
    env["PYTHONPATH"] = str(ROOT)
    process = subprocess.Popen(
        [sys.executable, "-c", SERVE.format(tests=str(ROOT / "tests"), port=port)],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(200):
            assert process.poll() is None, "the server did not start"
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                time.sleep(0.1)
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        process.terminate()
        process.wait(timeout=10)


@pytest.mark.parametrize("release", PUBLISHED)
def test_client_with_an_old_tool_list(url, release):
    old = PUBLISHED[release]
    calls = [("get_queue_status", {}), ("list_models", {}),
             ("generate_video", {"image_path": "a.png", "prompt": "blink", "idempotency_key": "k1"}),
             ("generate_video", {"image_path": "a.png", "prompt": "blink", "idempotency_key": "k1",
                                 "include_media": "inline"}),
             ("get_generation_result", {"batch_id": "batch-1"})]

    async def run():
        async with streamable_http_client(url) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                # What the client remembers from its connection to the old release; it does not list again.
                session._tool_output_schemas = dict(old)
                for name, arguments in calls:
                    if name in old:
                        result = await session.call_tool(name, arguments)  # validates, raises on mismatch
                        assert not result.is_error, result.content

    asyncio.run(asyncio.wait_for(run(), 60))
