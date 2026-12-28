import asyncio
import base64
import importlib
import io
from pathlib import Path
import shutil
import subprocess
import sys

import httpx
import pytest
from fastmcp import Client
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

VIDEO = b"not really an mp4" * 10
NAME = "clip.mp4"


def _picture(fmt="WEBP", size=(1600, 900), color="red"):
    output = io.BytesIO()
    Image.new("RGB", size, color).save(output, fmt)
    return output.getvalue()


class Backend:
    def __init__(self, video=VIDEO, thumbnail=True):
        self.video = video
        self.thumbnail = thumbnail
        self.paths = []

    def __call__(self, request):
        path = request.url.path
        self.paths.append(path)
        output = {"type": "video_output", "video": {"video_name": NAME},
                  "width": 832, "height": 480, "num_frames": 33}
        answers = {
            "/api/v1/queue/default/b/batch-1/status": {"completed": 1, "total": 1, "failed": 0},
            "/api/v1/queue/default/item_ids": {"item_ids": [5]},
            "/api/v1/queue/default/i/5": {"batch_id": "batch-1", "session": {
                "source_prepared_mapping": {"save_video": ["p"]}, "results": {"p": output}}},
            f"/api/v1/videos/i/{NAME}": {"file_size_bytes": len(self.video)},
        }
        if path in answers:
            return httpx.Response(200, json=answers[path])
        if path == f"/api/v1/videos/i/{NAME}/full":
            return httpx.Response(200, content=self.video)
        if path == f"/api/v1/videos/i/{NAME}/thumbnail" and self.thumbnail:
            return httpx.Response(200, content=_picture())
        if path == "/api/v1/images/i/pic.png/full":
            return httpx.Response(200, content=_picture("PNG"))
        return httpx.Response(404, json={"detail": "not found"})


@pytest.fixture
def setup(monkeypatch):
    def make(limit=None, ffmpeg=True, **backend_args):
        monkeypatch.delenv("INVOKEAI_READ_ONLY", raising=False)
        if limit is None:
            monkeypatch.delenv("INVOKEAI_MAX_INLINE_BYTES", raising=False)
        else:
            monkeypatch.setenv("INVOKEAI_MAX_INLINE_BYTES", limit)
        mod = importlib.reload(importlib.import_module("mcp_server_invokeai.server"))
        backend = Backend(**backend_args)
        monkeypatch.setattr(mod, "http_client", httpx.AsyncClient(
            base_url="http://invokeai.test", transport=httpx.MockTransport(backend)))
        if ffmpeg:
            monkeypatch.setattr(mod.media, "ffmpeg_path", lambda: "/usr/bin/ffmpeg")
            monkeypatch.setattr(mod.media, "frame_grid", lambda video, frames: _picture("PNG", (772, 448)))
        else:
            monkeypatch.setattr(mod.media.shutil, "which", lambda name: None)
        return mod, backend
    return make


def _call(mod, **arguments):
    async def run():
        async with Client(mod.mcp) as client:
            return await client.call_tool("get_generation_result", {"batch_id": "batch-1", **arguments})
    return asyncio.run(run())


def _types(result):
    return [c.type for c in result.content]


def test_preview_is_default_and_carries_no_video(setup):
    mod, _ = setup()
    result = _call(mod)
    assert _types(result) == ["text", "image", "resource_link"]
    assert result.structured_content is None
    image = Image.open(io.BytesIO(base64.b64decode(result.content[1].data)))
    assert image.format == "JPEG" and max(image.size) <= 768
    assert str(result.content[2].uri) == f"invokeai://videos/{NAME}"
    assert result.content[2].size == len(VIDEO)
    assert "internal network only" in result.content[0].text


def test_inline_embeds_the_whole_video(setup):
    mod, _ = setup()
    result = _call(mod, include_media="inline")
    assert _types(result) == ["text", "image", "resource", "resource_link"]
    resource = result.content[2].resource
    assert base64.b64decode(resource.blob) == VIDEO
    assert resource.model_dump(by_alias=True)["mimeType"] == "video/mp4"


def test_inline_over_limit_sends_preview_and_size(setup):
    mod, _ = setup(limit="10")
    result = _call(mod, include_media="inline")
    assert _types(result) == ["text", "image", "resource_link"]
    assert f"too large for inline transfer ({len(VIDEO)} bytes, limit INVOKEAI_MAX_INLINE_BYTES=10)" in result.content[0].text


def test_none_is_text_only_and_downloads_nothing(setup):
    mod, backend = setup()
    result = _call(mod, include_media="none")
    assert _types(result) == ["text"]
    assert not any(p.endswith(("/full", "/thumbnail")) for p in backend.paths)


def test_without_ffmpeg_the_thumbnail_is_used_and_video_not_downloaded(setup):
    mod, backend = setup(ffmpeg=False)
    result = _call(mod)
    assert _types(result) == ["text", "image", "resource_link"]
    assert "single frame" in result.content[0].text and "ffmpeg is not installed" in result.content[0].text
    assert f"/api/v1/videos/i/{NAME}/full" not in backend.paths


def test_without_ffmpeg_and_thumbnail_the_tool_still_succeeds(setup):
    mod, _ = setup(ffmpeg=False, thumbnail=False)
    result = _call(mod)
    assert not result.is_error
    assert _types(result) == ["text", "resource_link"]
    assert "No preview: ffmpeg is not installed" in result.content[0].text


def test_resources_read_and_templates(setup):
    mod, _ = setup()

    async def run():
        async with Client(mod.mcp) as client:
            templates = await client.list_resource_templates()
            video = await client.read_resource(f"invokeai://videos/{NAME}")
            image = await client.read_resource("invokeai://images/pic.png")
            return templates, video, image

    templates, video, image = asyncio.run(run())
    assert len(templates) == 2
    assert base64.b64decode(video[0].blob) == VIDEO
    assert base64.b64decode(image[0].blob) == _picture("PNG")


def test_resource_over_limit_is_refused_with_size(setup):
    mod, _ = setup(limit="10")

    async def run():
        async with Client(mod.mcp) as client:
            await client.read_resource(f"invokeai://videos/{NAME}")

    with pytest.raises(Exception, match=f"too large.*{len(VIDEO)} bytes"):
        asyncio.run(run())


@pytest.mark.parametrize("name", ["..", "..%2F..%2Fetc%2Fpasswd", ".hidden", "a%20b", "a%3Fx=1"])
def test_invalid_resource_name_never_reaches_invokeai(setup, name):
    mod, backend = setup()

    async def run():
        async with Client(mod.mcp) as client:
            await client.read_resource(f"invokeai://videos/{name}")

    with pytest.raises(Exception):
        asyncio.run(run())
    assert backend.paths == []


@pytest.mark.parametrize("name", ["..", "../x", "a/b", ".hidden", "a?x=1", ""])
def test_name_check(setup, name):
    mod, _ = setup()
    with pytest.raises(mod.ResourceError, match="Invalid file name"):
        mod._resource_name(name)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_real_ffmpeg_grid_shows_different_moments(setup, tmp_path):
    mod, _ = setup()
    importlib.reload(mod.media)
    clip = tmp_path / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=832x480:rate=16", "-frames:v", "33",
         "-pix_fmt", "yuv420p", str(clip)], check=True, timeout=60,
    )
    grid = Image.open(io.BytesIO(mod.media.frame_grid(clip.read_bytes(), 33))).convert("RGB")
    w, h = grid.width // 2, grid.height // 2
    cells = {grid.crop((x, y, x + w - 4, y + h - 4)).tobytes() for x in (0, w + 2) for y in (0, h + 2)}
    assert grid.width > w and len(cells) == 4
    with pytest.raises(mod.media.FrameError):
        mod.media.frame_grid(b"#EXTM3U\n/etc/passwd\n", 33)


def test_repeated_generate_video_returns_the_finished_result(setup, monkeypatch):
    mod, _ = setup()

    async def existing(tool, key):
        return "batch-1"

    monkeypatch.setattr(mod, "_lookup", existing)

    async def run():
        async with Client(mod.mcp) as client:
            return await client.call_tool("generate_video", {
                "image_path": "start.png", "prompt": "blink", "idempotency_key": "abcdefgh12345678"})

    result = asyncio.run(run())
    assert _types(result) == ["text", "text", "image", "resource_link"]


@pytest.mark.parametrize("include_media,types", [
    ("preview", ["text", "image", "resource_link"]),
    ("inline", ["text", "image", "resource_link"]),
    ("none", ["text"]),
])
def test_image_result(setup, monkeypatch, include_media, types):
    mod, _ = setup()

    async def completed(batch_id, timeout):
        return {"result": {"outputs": {"a": {"type": "image_output", "image": {"image_name": "pic.png"}}}}}

    async def image_url(name):
        return f"http://invokeai.test/api/v1/images/i/{name}/full"

    monkeypatch.setattr(mod, "wait_for_completion", completed)
    monkeypatch.setattr(mod, "get_image_url", image_url)
    result = _call(mod, include_media=include_media)
    assert _types(result) == types
    if include_media != "none":
        assert str(result.content[2].uri) == "invokeai://images/pic.png"
