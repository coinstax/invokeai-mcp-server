import asyncio
import base64
import io
import os

import httpx
import pytest
from PIL import Image

from mcp_server_invokeai import server as mod


def _client(monkeypatch, routes):
    def handler(request):
        status, payload = routes[request.url.path]
        return httpx.Response(status, json=payload)

    client = httpx.AsyncClient(base_url="http://invokeai.test", transport=httpx.MockTransport(handler))
    monkeypatch.setattr(mod, "http_client", client)


def test_http_error_carries_invokeai_detail(monkeypatch):
    _client(monkeypatch, {"/x": (422, {"detail": [{"loc": ["body", "width"], "msg": "too big", "input": "s3cret"}]})})
    with pytest.raises(mod.ToolError, match="HTTP 422: body.width: too big") as error:
        asyncio.run(mod._request("GET", "/x"))
    assert "s3cret" not in str(error.value)


def test_failed_batch_reports_queue_item_error(monkeypatch):
    _client(monkeypatch, {
        "/api/v1/queue/default/b/b1/status": (200, {"total": 1, "failed": 1}),
        "/api/v1/queue/default/item_ids": (200, {"item_ids": [7]}),
        "/api/v1/queue/default/i/7": (200, {"batch_id": "b1", "error_type": "OOMError", "error_message": "out of VRAM"}),
    })
    with pytest.raises(mod.ToolError, match="OOMError: out of VRAM"):
        asyncio.run(mod.wait_for_completion("b1"))


def test_missing_text_to_image_model_is_explained(monkeypatch):
    _client(monkeypatch, {"/api/v2/models/": (200, {"models": [{"base": "wan", "key": "k"}]})})
    with pytest.raises(mod.ToolError, match="need an sd-1 or sdxl main model"):
        asyncio.run(mod.default_model_key())


def test_large_image_is_returned_as_a_small_jpeg_preview(monkeypatch):
    png = io.BytesIO()
    Image.frombytes("RGB", (832, 1216), os.urandom(832 * 1216 * 3)).save(png, "PNG")
    client = httpx.AsyncClient(base_url="http://invokeai.test", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, content=png.getvalue(), headers={"content-type": "image/png"})))
    monkeypatch.setattr(mod, "http_client", client)
    content = asyncio.run(mod._image_content("big.png"))
    data = base64.b64decode(content.data)
    assert content.mime_type == "image/jpeg" and len(data) <= mod.MAX_INLINE_IMAGE_BYTES
    preview = Image.open(io.BytesIO(data))
    assert preview.format == "JPEG" and max(preview.size) <= mod.MAX_PREVIEW_SIDE


def _fail_with(monkeypatch, handler):
    monkeypatch.setattr(mod, "http_client", httpx.AsyncClient(
        base_url="http://invokeai.test", transport=httpx.MockTransport(handler)))


def _raising(exc):
    def handler(request):
        raise exc("boom", request=request)
    return handler


@pytest.mark.parametrize("exc, expected", [
    (httpx.ConnectError, "stopped or restarting"),
    (httpx.ConnectTimeout, "connection timed out"),
    (httpx.ReadTimeout, "API is busy"),
    (httpx.RemoteProtocolError, "connection to InvokeAI broke"),
])
def test_transport_failures_are_told_apart(monkeypatch, exc, expected):
    _fail_with(monkeypatch, _raising(exc))
    with pytest.raises(mod.InvokeAIUnavailable, match=expected):
        asyncio.run(mod._request("GET", "/api/v1/app/version"))


def test_unreachable_poll_keeps_the_batch_id(monkeypatch):
    _fail_with(monkeypatch, _raising(httpx.ConnectError))
    with pytest.raises(mod.InvokeAIUnavailable, match="batch_id b1.*do not queue it again"):
        asyncio.run(mod.wait_for_completion("b1", timeout=0))


def test_poll_survives_a_short_outage_and_reports_a_canceled_batch(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ConnectError("boom", request=request)
        return httpx.Response(200, json={"total": 1, "completed": 0, "canceled": 1})

    _fail_with(monkeypatch, handler)
    with pytest.raises(mod.ToolError, match="was canceled"):
        asyncio.run(mod.wait_for_completion("b1", timeout=5))
    assert len(calls) == 2
