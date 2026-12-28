import asyncio
import importlib
import json
from pathlib import Path
import sys

import httpx
import pytest
from fastmcp import Client

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class FakeClock:
    """Virtual time, so waiting tests take no real seconds."""

    def __init__(self):
        self.now = 0.0

    async def sleep(self, seconds):
        self.now += seconds
        await _real_sleep(0)


_real_sleep = asyncio.sleep


class FakeInvokeAI:
    def __init__(self, status=None):
        self.status = status or {"total": 1, "completed": 0, "in_progress": 1}
        self.receipts = {}
        self.enqueued = []
        self.acknowledged = []
        self.requests = []
        self.lose_answer = False
        self.schema = "receipts"  # "receipts", "old", or an HTTP status for an unreadable schema
        self.old_key_answer = None  # how an old InvokeAI treats batch.idempotency_key
        self.batches = []
        self.enqueue_status = None

    def __call__(self, request):
        path = request.url.path
        self.requests.append(path)
        if path == "/openapi.json":
            if isinstance(self.schema, int):
                return httpx.Response(self.schema, json={"detail": "Not Found"})
            operation = "get_enqueue_batch_receipt" if self.schema == "receipts" else "enqueue_batch"
            padding = "x" * 100_000  # the marker sits far inside the real schema
            return httpx.Response(200, content=json.dumps(
                {"openapi": "3.1.0", "info": padding, "paths": {"/p": {"get": {"operationId": operation}}}},
            ).encode())
        if path.endswith("/enqueue_batch/receipt"):
            key = request.url.params["idempotency_key"]
            if key not in self.receipts:
                return httpx.Response(404, json={"detail": "Enqueue receipt not found"})
            return httpx.Response(200, json={"batch_id": self.receipts[key], "item_ids": [7]})
        if path.endswith("/enqueue_batch/acknowledge"):
            self.acknowledged.append(json.loads(request.content)["idempotency_key"])
            return httpx.Response(204)
        if path.endswith("/enqueue_batch"):
            batch = json.loads(request.content)["batch"]
            self.batches.append(batch)
            if self.enqueue_status:
                return httpx.Response(self.enqueue_status, json={"detail": "Too many unacknowledged enqueue requests"})
            if "idempotency_key" in batch and self.old_key_answer == 422:
                return httpx.Response(422, json={"detail": "Extra inputs are not permitted"})
            key = batch.get("idempotency_key")
            batch_id = f"batch-{len(self.enqueued) + 1}"
            self.enqueued.append(key)
            self.receipts[key] = batch_id
            if self.lose_answer:
                raise httpx.ReadTimeout("lost", request=request)
            return httpx.Response(201, json={"batch": {"batch_id": batch_id}, "item_ids": [7]})
        if path.endswith("/status"):
            return httpx.Response(200, json=self.status)
        if path.endswith("/previews"):
            return httpx.Response(200, json=[{"item_id": 7, "message": "Denoising", "percentage": 0.5}])
        if path.endswith("/item_ids"):
            return httpx.Response(200, json={"item_ids": [7]})
        if path.endswith("/i/7"):
            return httpx.Response(200, json={"item_id": 7, "batch_id": "b1"})
        pytest.fail(f"Unexpected request: {path}")


@pytest.fixture
def setup(monkeypatch):
    def make(cap=None, status=None):
        monkeypatch.delenv("INVOKEAI_READ_ONLY", raising=False)
        if cap is None:
            monkeypatch.delenv("INVOKEAI_MAX_WAIT_SECONDS", raising=False)
        else:
            monkeypatch.setenv("INVOKEAI_MAX_WAIT_SECONDS", cap)
        mod = importlib.reload(importlib.import_module("mcp_server_invokeai.server"))
        backend = FakeInvokeAI(status)
        clock = FakeClock()
        monkeypatch.setattr(mod, "http_client", httpx.AsyncClient(
            base_url="http://invokeai.test", transport=httpx.MockTransport(backend)))
        monkeypatch.setattr(mod.asyncio, "sleep", clock.sleep)
        monkeypatch.setattr(asyncio.BaseEventLoop, "time", lambda loop: clock.now)

        async def graph(*args, **kwargs):
            return {}

        for name in ("create_video_graph", "create_text2img_graph", "create_img2img_graph"):
            monkeypatch.setattr(mod, name, graph)
        return mod, backend, clock

    return make


def test_long_wait_is_clipped_and_tells_how_to_continue(setup):
    mod, backend, clock = setup()

    async def run():
        async with Client(mod.mcp) as client:
            return await client.call_tool("get_generation_result", {"batch_id": "b1", "wait_seconds": 300})

    text = asyncio.run(run()).content[0].text
    assert 20 <= clock.now <= 25
    assert "batch_id=\"b1\"" in text and "Do not queue it again" in text
    statuses = [p for p in backend.requests if p.endswith("/status")]
    assert len(statuses) <= 25 / mod.POLL_SECONDS + 1


def test_cap_is_configurable_and_advertised(setup):
    mod, _, clock = setup(cap="8")
    tool = next(t for t in asyncio.run(mod.mcp.list_tools()) if t.name == "get_generation_result")
    schema = tool.parameters["properties"]["wait_seconds"]
    assert schema["maximum"] == 8 and schema["default"] == 8
    assert "8" in schema["description"] and "8 s" in tool.description
    asyncio.run(mod.get_generation_result("b1", wait_seconds=300))
    assert clock.now <= 8


@pytest.mark.parametrize("status, message", [
    ({"total": 1, "canceled": 1}, "was canceled.*Queue it again only if"),
    ({"total": 1, "failed": 1}, "batch_id b1.*only after fixing"),
    ({"total": 0}, "no queue item for batch_id b1.*unknown"),
])
def test_every_state_names_the_batch_and_what_to_do(setup, status, message):
    mod, _, _ = setup(status=status)
    with pytest.raises(mod.ToolError, match=message):
        asyncio.run(mod.wait_for_completion("b1", timeout=0))


def test_progress_is_sent_with_a_progress_token(setup):
    mod, backend, clock = setup()
    seen = []

    async def handler(progress, total, message):
        seen.append((progress, total, message))

    async def run():
        async with Client(mod.mcp, progress_handler=handler) as client:
            await client.call_tool("get_generation_result", {"batch_id": "b1", "wait_seconds": 25})

    asyncio.run(run())
    times = [progress for progress, _, _ in seen]
    assert len(times) >= 3 and all(b - a >= mod.PROGRESS_SECONDS for a, b in zip(times, times[1:]))
    assert seen[0][1] == 25 and "Denoising 50%" in seen[0][2] and "b1" in seen[0][2]


def test_nothing_extra_happens_without_a_progress_token(setup):
    mod, backend, _ = setup()
    asyncio.run(mod.mcp.call_tool("get_generation_result", {"batch_id": "b1", "wait_seconds": 25}))
    # only the closing "still running" answer reads them, once
    assert len([p for p in backend.requests if p.endswith("/previews")]) <= 1


def _video(mod, **extra):
    return asyncio.run(mod.generate_video("first.png", "move", **extra))


def test_same_key_queues_once_and_reports_the_state(setup):
    mod, backend, _ = setup()
    assert "batch-1" in _video(mod, idempotency_key="k1")
    repeat = _video(mod, idempotency_key="k1")
    assert len(backend.enqueued) == 1 and backend.acknowledged == backend.enqueued
    assert "Nothing new was queued" in repeat and "batch-1" in repeat and "running" in repeat


def test_different_keys_queue_twice(setup):
    mod, backend, _ = setup()
    _video(mod, idempotency_key="k1")
    assert "batch-2" in _video(mod, idempotency_key="k2")
    assert len(backend.enqueued) == 2


def test_key_survives_a_restart_of_the_server(setup):
    mod, backend, _ = setup()
    _video(mod, idempotency_key="k1")
    mod._ITEM_IDS.clear()  # nothing about the key is held by the MCP server
    backend.status = {"total": 1, "canceled": 1}
    repeat = _video(mod, idempotency_key="k1")
    assert len(backend.enqueued) == 1 and "batch-1" in repeat and "canceled" in repeat


def test_lost_enqueue_answer_is_resolved_from_the_receipt(setup):
    mod, backend, _ = setup()
    backend.lose_answer = True
    assert "batch-1" in _video(mod)
    assert len(backend.enqueued) == 1


@pytest.mark.parametrize("tool, arguments", [
    ("generate_image", {"prompt": "egg"}),
    ("img2img", {"image_path": "a.png", "prompt": "egg"}),
])
def test_repeated_image_call_queues_once(setup, tool, arguments):
    mod, backend, _ = setup()

    async def run():
        async with Client(mod.mcp) as client:
            for _ in range(2):
                result = await client.call_tool(tool, {**arguments, "idempotency_key": "k1"})
                assert "batch-1" in result.content[0].text

    asyncio.run(run())
    assert backend.enqueued == [f"mcp:{tool}:k1"]


@pytest.mark.parametrize("old_key_answer", [None, 422], ids=["key-ignored-404", "key-rejected-422"])
def test_without_receipt_api_jobs_queue_without_a_key(setup, old_key_answer):
    mod, backend, _ = setup()
    backend.schema, backend.old_key_answer = "old", old_key_answer
    assert "batch-1" in _video(mod)
    assert "batch-2" in _video(mod)
    assert all("idempotency_key" not in batch for batch in backend.batches)
    assert not [p for p in backend.requests if p.endswith(("/receipt", "/acknowledge"))]
    assert backend.requests.count("/openapi.json") == 1  # asked once


@pytest.mark.parametrize("schema, message", [
    ("old", "does not support idempotency keys"),
    (404, "could not be verified"),
    (503, "could not be verified"),
])
@pytest.mark.parametrize("tool, arguments", [
    ("generate_video", {"image_path": "a.png", "prompt": "egg"}),
    ("generate_image", {"prompt": "egg"}),
    ("img2img", {"image_path": "a.png", "prompt": "egg"}),
    ("upscale_image", {"image_path": "a.png"}),
])
def test_a_key_is_refused_without_the_guarantee(setup, schema, message, tool, arguments):
    mod, backend, _ = setup()
    backend.schema = schema

    async def run():
        async with Client(mod.mcp) as client:
            await client.call_tool(tool, {**arguments, "idempotency_key": "k1"})

    with pytest.raises(Exception, match=message):
        asyncio.run(run())
    assert backend.enqueued == [] and backend.batches == []
    assert not [p for p in backend.requests if p.endswith(("/receipt", "/upload"))]


def test_unreadable_schema_warns_without_url_and_is_asked_again(setup, caplog):
    mod, backend, _ = setup()
    backend.schema = 503
    assert "batch-1" in _video(mod)
    warning = next(r.getMessage() for r in caplog.records if "API schema" in r.getMessage())
    assert "503" in warning and "invokeai.test" not in warning and "http://" not in warning
    assert "idempotency_key" not in backend.batches[0]
    backend.schema = "receipts"  # InvokeAI came back
    _video(mod, idempotency_key="k1")
    assert backend.batches[1]["idempotency_key"] == "mcp:generate_video:k1"


def test_lost_answer_without_receipts_does_not_promise_a_safe_retry(setup):
    mod, backend, _ = setup()
    backend.schema, backend.lose_answer = "old", True
    with pytest.raises(mod.ToolError, match="unknown whether the job was queued") as error:
        _video(mod)
    assert "check get_queue_status" in str(error.value) and "idempotency_key=" not in str(error.value)
    assert len(backend.enqueued) == 1


@pytest.mark.parametrize("schema", ["receipts", "old"])
def test_too_many_receipts_is_explained(setup, schema):
    mod, backend, _ = setup()
    backend.schema, backend.enqueue_status = schema, 429
    with pytest.raises(mod.ToolError, match="refusing new jobs.*Too many unacknowledged.*acknowledged"):
        _video(mod)
    assert backend.enqueued == [] and not [p for p in backend.requests if p.endswith("/receipt")]
