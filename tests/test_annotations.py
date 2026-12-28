import asyncio
import importlib
import ast
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import httpx
import pytest
from mcp.types import ImageContent

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
EXTENSION = "cz.vitexsoftware.mcp"
SERVER_UUID = "2a098b71-e4ec-441b-932a-b34212aaadba"


def _tools(monkeypatch, read_only=False):
    if read_only:
        monkeypatch.setenv("INVOKEAI_READ_ONLY", "true")
    else:
        monkeypatch.delenv("INVOKEAI_READ_ONLY", raising=False)
    mod = importlib.import_module("mcp_server_invokeai.server")
    importlib.reload(mod)
    sys.modules["invokeai_mcp_server"] = mod
    return asyncio.run(mod.mcp.list_tools())


def test_every_tool_has_title_and_annotations(monkeypatch):
    tools = _tools(monkeypatch)
    assert {t.name for t in tools} == {
        "generate_image", "img2img", "upscale_image", "list_models", "get_queue_status",
        "get_generation_result", "generate_video", "upload_image",
    }
    for t in tools:
        assert t.title and t.title != t.name
        a = t.annotations
        assert a is not None
        for hint in ("read_only_hint", "destructive_hint", "idempotent_hint", "open_world_hint"):
            assert getattr(a, hint) is not None
        assert not (a.read_only_hint and a.destructive_hint)
        if t.name.startswith(("get_", "list_")):
            assert a.read_only_hint is True
        if "delete" in t.name or "remove" in t.name:
            assert a.destructive_hint is True
        for parameter in t.parameters.get("properties", {}).values():
            assert parameter.get("description")


def test_generate_image_returns_standard_mcp_image_content(monkeypatch):
    mod = importlib.import_module("mcp_server_invokeai.server")
    importlib.reload(mod)

    async def fake_graph(**kwargs):
        return {}

    async def fake_run(graph, tool, idempotency_key=None):
        return "batch", "generated.png"

    async def fake_url(name):
        return "http://invoke.test/generated.png"

    async def fake_content(name):
        return ImageContent(data="aGVsbG8=", mimeType="image/png")

    monkeypatch.setattr(mod, "create_text2img_graph", fake_graph)
    monkeypatch.setattr(mod, "_run_graph", fake_run)
    monkeypatch.setattr(mod, "get_image_url", fake_url)
    monkeypatch.setattr(mod, "_image_content", fake_content)

    result = asyncio.run(mod.mcp.call_tool("generate_image", {"prompt": "elf"}))
    assert [item.type for item in result.content] == ["text", "image", "resource_link"]
    assert result.content[1].data == "aGVsbG8="


def test_read_only_mode_registers_only_read_tools(monkeypatch):
    tools = _tools(monkeypatch, read_only=True)
    assert {t.name for t in tools} == {"list_models", "get_queue_status", "get_generation_result"}
    assert all(t.annotations.read_only_hint for t in tools)


def test_upload_path_confinement(monkeypatch, tmp_path):
    _tools(monkeypatch)
    mod = sys.modules["invokeai_mcp_server"]
    monkeypatch.setenv("INVOKEAI_UPLOAD_ROOT", str(tmp_path))
    good = tmp_path / "a.png"
    good.write_bytes(b"x")
    assert mod._safe_upload_path(str(good)) == good.resolve()
    with pytest.raises(mod.ToolError):
        mod._safe_upload_path("/etc/passwd")
    (tmp_path / "n.txt").write_text("x")
    with pytest.raises(mod.ToolError):
        mod._safe_upload_path(str(tmp_path / "n.txt"))
    link = tmp_path / "l.png"
    link.symlink_to("/etc/passwd")
    with pytest.raises(mod.ToolError):
        mod._safe_upload_path(str(link))


def test_manifest_matches_tools_and_environment(monkeypatch):
    tools = _tools(monkeypatch)
    manifest = json.loads((ROOT / "server.json").read_text())
    extension = manifest["_meta"]["io.modelcontextprotocol.registry/publisher-provided"][EXTENSION]
    assert extension["uuid"] == SERVER_UUID
    legacy = json.loads((ROOT / "lhm.plugin.json").read_text())
    assert legacy["uuid"] == SERVER_UUID
    assert manifest["title"] == legacy["name"]
    assert manifest["description"] == legacy["description"]
    assert manifest["version"] == legacy["version"]
    assert extension["author"]["name"] == legacy["author"]
    assert manifest["websiteUrl"] == legacy["homepage"]
    assert {t["name"] for t in extension["tools"]} == {t.name for t in tools}
    for tool in tools:
        entry = next(t for t in extension["tools"] if t["name"] == tool.name)
        assert entry["inputSchema"] == tool.parameters
        assert entry["annotations"] == tool.annotations.model_dump(by_alias=True, exclude_none=True)

    tree = ast.parse((ROOT / "mcp_server_invokeai/server.py").read_text())
    env_names = {
        node.args[0].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and ast.unparse(node.func) in ("os.environ.get", "os.getenv")
        and node.args and isinstance(node.args[0], ast.Constant)
    }
    variables = manifest["packages"][0]["environmentVariables"]
    assert {v["name"] for v in variables} == env_names
    readme = (ROOT / "README.md").read_text()
    assert all(re.search(rf"^\|\s*`{name}`\s*\|", readme, re.MULTILINE) for name in env_names)

    previous = subprocess.run(
        ["git", "show", "HEAD:server.json"], cwd=ROOT, capture_output=True, text=True,
    )
    if previous.returncode == 0:
        old = json.loads(previous.stdout)
        assert old["_meta"]["io.modelcontextprotocol.registry/publisher-provided"][EXTENSION]["uuid"] == SERVER_UUID


def test_manifest_validator():
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, [
        "/usr/lib/mcprack", os.environ.get("PYTHONPATH"),
    ])))
    result = subprocess.run(
        [sys.executable, "-m", "mcprack.manifest", "validate", str(ROOT / "server.json")],
        capture_output=True, text=True, env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("failure", ["status", "network", "json", "oversize"])
def test_backend_failures_are_safe(monkeypatch, caplog, failure):
    _tools(monkeypatch)
    mod = sys.modules["invokeai_mcp_server"]
    secret = "private-token-must-not-leak"

    def handler(request):
        if failure == "network":
            raise httpx.ConnectError(secret, request=request)
        if failure == "status":
            return httpx.Response(500, text=secret)
        if failure == "json":
            return httpx.Response(200, text=secret)
        return httpx.Response(200, content=b"x" * (mod.MAX_API_RESPONSE_BYTES + 1))

    async def run():
        from fastmcp import Client

        async with httpx.AsyncClient(
            base_url="http://invokeai.invalid", transport=httpx.MockTransport(handler),
        ) as client:
            monkeypatch.setattr(mod, "http_client", client)
            async with Client(mod.mcp) as mcp_client:
                result = await mcp_client.call_tool("get_queue_status", {}, raise_on_error=False)
                assert result.is_error
                assert "InvokeAI" in str(result.content)
                assert secret not in str(result.content)

    asyncio.run(run())
    assert secret not in caplog.text


def test_output_cap_and_input_validation(monkeypatch):
    _tools(monkeypatch)
    mod = sys.modules["invokeai_mcp_server"]

    def handler(request):
        return httpx.Response(200, json={"models": [
            {"name": "a" * 1000, "key": str(i), "base": "sdxl"} for i in range(40)
        ]})

    async def run():
        from fastmcp import Client

        async with httpx.AsyncClient(
            base_url="http://invokeai.invalid", transport=httpx.MockTransport(handler),
        ) as client:
            monkeypatch.setattr(mod, "http_client", client)
            text = await mod.list_models_tool()
            assert len(text) == mod.MAX_OUTPUT_CHARS
            assert text.endswith("[Output truncated to 16000 characters.]")
            async with Client(mod.mcp) as mcp_client:
                for name, args in [
                    ("get_queue_status", {"queue_id": "../other"}),
                    ("get_queue_status", {"queue_id": ".."}),
                    ("generate_image", {"prompt": ""}),
                    ("generate_image", {"prompt": "x", "seed": -1}),
                    ("generate_image", {"prompt": "x", "width": 4096}),
                    ("img2img", {"image_path": "x.png", "prompt": "x" * 10001}),
                ]:
                    result = await mcp_client.call_tool(name, args, raise_on_error=False)
                    assert result.is_error

    asyncio.run(run())


def test_credential_url_is_rejected_without_leaking(monkeypatch, caplog):
    _tools(monkeypatch)
    mod = sys.modules["invokeai_mcp_server"]
    monkeypatch.setattr(mod, "INVOKEAI_BASE_URL", "http://user:private-token@localhost:9090")
    from fastmcp.exceptions import ToolError

    with pytest.raises(ToolError, match="without credentials") as exc:
        mod.get_client()
    assert "private-token" not in str(exc.value) + caplog.text


def test_completed_batch_never_returns_another_users_image(monkeypatch):
    _tools(monkeypatch)
    mod = sys.modules["invokeai_mcp_server"]
    from fastmcp.exceptions import ToolError

    def handler(request):
        if request.url.path.endswith("/status"):
            return httpx.Response(200, json={"total": 1, "completed": 1})
        if request.url.path.endswith("/item_ids"):
            assert request.url.params["limit"] == "50"
            return httpx.Response(200, json={"item_ids": [1]})
        if request.url.path.endswith("/i/1"):
            return httpx.Response(200, json={"batch_id": "someone-else"})
        pytest.fail(f"Unexpected gallery request: {request.url.path}")

    async def run():
        async with httpx.AsyncClient(
            base_url="http://invokeai.invalid", transport=httpx.MockTransport(handler),
        ) as client:
            monkeypatch.setattr(mod, "http_client", client)
            with pytest.raises(ToolError, match="without an identifiable output"):
                await mod.wait_for_completion("our-batch")

    asyncio.run(run())


def _status_client(monkeypatch, mod, status):
    def handler(request):
        if request.url.path.endswith("/status"):
            return httpx.Response(200, json=status)
        if request.url.path.endswith("/item_ids"):
            return httpx.Response(200, json={"item_ids": []})
        pytest.fail(f"Unexpected request: {request.url.path}")

    return httpx.AsyncClient(base_url="http://invokeai.invalid", transport=httpx.MockTransport(handler))


def test_slow_generation_is_reported_pending_not_failed(monkeypatch):
    _tools(monkeypatch)
    mod = sys.modules["invokeai_mcp_server"]
    monkeypatch.setattr(mod, "GENERATION_TIMEOUT", 0.0)
    status = {"total": 1, "completed": 0, "pending": 0, "in_progress": 1}

    async def fake_graph(**kwargs):
        return {}

    async def fake_enqueue(graph, tool, idempotency_key=None):
        return "slow-batch"

    monkeypatch.setattr(mod, "create_text2img_graph", fake_graph)
    monkeypatch.setattr(mod, "enqueue_graph", fake_enqueue)

    async def run():
        async with _status_client(monkeypatch, mod, status) as client:
            monkeypatch.setattr(mod, "http_client", client)
            result = await mod.mcp.call_tool("generate_image", {"prompt": "egg"})
            text = result.content[0].text
            assert "slow-batch" in text and "get_generation_result" in text
            assert [c.type for c in result.content] == ["text"]

    asyncio.run(run())


def test_get_generation_result_pending_and_failed(monkeypatch):
    _tools(monkeypatch)
    mod = sys.modules["invokeai_mcp_server"]
    from fastmcp.exceptions import ToolError

    async def run():
        async with _status_client(monkeypatch, mod, {"total": 1, "completed": 0, "in_progress": 1}) as client:
            monkeypatch.setattr(mod, "http_client", client)
            result = await mod.get_generation_result("b1", wait_seconds=0)
            assert "b1" in result[0].text and "still being generated" in result[0].text
        async with _status_client(monkeypatch, mod, {"total": 1, "failed": 1}) as client:
            monkeypatch.setattr(mod, "http_client", client)
            with pytest.raises(ToolError, match="failed"):
                await mod.get_generation_result("b1", wait_seconds=0)

    asyncio.run(run())


def test_get_generation_result_returns_image(monkeypatch):
    _tools(monkeypatch)
    mod = sys.modules["invokeai_mcp_server"]

    async def fake_wait(batch_id, queue_id="default", timeout=None):
        return {"result": {"outputs": {"save_image": {"type": "image_output", "image": {"image_name": "done.png"}}}}}

    async def fake_url(name):
        return "http://invoke.test/done.png"

    async def fake_content(name):
        return ImageContent(data="aGVsbG8=", mimeType="image/png")

    monkeypatch.setattr(mod, "wait_for_completion", fake_wait)
    monkeypatch.setattr(mod, "get_image_url", fake_url)
    monkeypatch.setattr(mod, "_image_content", fake_content)
    result = asyncio.run(mod.get_generation_result("b1", wait_seconds=0))
    assert [c.type for c in result] == ["text", "image", "resource_link"]


def test_upload_endpoint_and_default_sdxl_model(monkeypatch, tmp_path):
    _tools(monkeypatch)
    mod = sys.modules["invokeai_mcp_server"]
    monkeypatch.setenv("INVOKEAI_UPLOAD_ROOT", str(tmp_path))
    image = tmp_path / "source.jpg"
    image.write_bytes(b"test")

    def handler(request):
        if request.method == "POST":
            assert request.url.path == "/api/v1/images/upload"
            assert request.url.params["is_intermediate"] == "false"
            assert b"image/jpeg" in request.content
            return httpx.Response(200, json={"image_name": "uploaded.jpg"})
        return httpx.Response(200, json={"models": [{"key": "sdxl-key", "base": "sdxl"}]})

    async def run():
        async with httpx.AsyncClient(
            base_url="http://invokeai.invalid", transport=httpx.MockTransport(handler),
        ) as client:
            monkeypatch.setattr(mod, "http_client", client)
            assert await mod.upload_image(str(image)) == "uploaded.jpg"
            assert await mod.default_model_key() == "sdxl-key"

    asyncio.run(run())


def test_timeout_env_parsing():
    from mcp_server_invokeai.server import _positive_seconds

    assert _positive_seconds("X", None, 300.0) == 300.0
    assert _positive_seconds("X", "", 300.0) == 300.0
    assert _positive_seconds("X", "1800", 300.0) == 1800.0
    assert _positive_seconds("X", " 12.5 ", 300.0) == 12.5
    for bad in ("0", "-5", "abc", "nan", "inf", "86401"):
        assert _positive_seconds("X", bad, 300.0) == 300.0
