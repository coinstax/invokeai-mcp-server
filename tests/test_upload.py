import asyncio
import base64
import hashlib
import importlib
import io
import sys
from pathlib import Path

import httpx
import pytest
from fastmcp import Client
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def picture(image_format="PNG", size=(32, 32)):
    output = io.BytesIO()
    Image.effect_noise(size, 80).convert("RGB").save(output, image_format)
    return output.getvalue()


@pytest.fixture
def upload(monkeypatch):
    monkeypatch.delenv("INVOKEAI_READ_ONLY", raising=False)
    mod = importlib.reload(importlib.import_module("mcp_server_invokeai.server"))
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"image_name": "uploaded.png"})

    def call(data, **extra):
        async def run():
            async with httpx.AsyncClient(
                base_url="http://invokeai.invalid", transport=httpx.MockTransport(handler),
            ) as http:
                monkeypatch.setattr(mod, "http_client", http)
                async with Client(mod.mcp) as client:
                    text = data if isinstance(data, str) else base64.b64encode(data).decode()
                    return await client.call_tool_mcp("upload_image", {"data_base64": text, **extra})
        return asyncio.run(run())

    call.requests, call.mod = requests, mod
    return call


@pytest.mark.parametrize("image_format, mime", [("PNG", b"image/png"), ("JPEG", b"image/jpeg"), ("WEBP", b"image/webp")])
def test_uploads_the_exact_file(upload, image_format, mime):
    data = picture(image_format)
    result = upload(data, sha256=hashlib.sha256(data).hexdigest().upper())
    assert not result.is_error, result.content
    request, = upload.requests
    assert (request.method, request.url.path) == ("POST", "/api/v1/images/upload")
    assert request.url.params["is_intermediate"] == "false"
    assert data in request.content and mime in request.content
    assert "Image Name: uploaded.png" in result.content[0].text
    assert result.structured_content == {"result": result.content[0].text}


@pytest.mark.parametrize("data", [
    "not base64!", "data:image/png;base64,AAAA", b"plain text", picture()[:-400], picture("GIF"), picture("JPEG")[:-200],
])
def test_refuses_anything_but_a_whole_image(upload, data):
    assert upload(data).is_error
    assert not upload.requests


def test_refuses_a_checksum_mismatch(upload):
    result = upload(picture(), sha256="0" * 64)
    assert result.is_error and "sha256" in result.content[0].text
    assert upload(picture(), sha256="xyz").is_error
    assert not upload.requests


def test_limits(upload, monkeypatch):
    monkeypatch.setattr(upload.mod, "MAX_INLINE_UPLOAD_PIXELS", 100)
    assert "pixels" in upload(picture()).content[0].text
    monkeypatch.setattr(upload.mod, "MAX_INLINE_UPLOAD_BYTES", 100)
    assert "too large" in upload(picture()).content[0].text
    assert upload("A" * (upload.mod.MAX_INLINE_UPLOAD_CHARS + 4)).is_error
    assert not upload.requests
