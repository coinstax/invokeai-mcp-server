import asyncio
import importlib
import json
from pathlib import Path
import sys

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _module():
    return importlib.reload(importlib.import_module("mcp_server_invokeai.server"))


def _server(mod, logins, expired=()):
    def handler(request):
        if request.url.path == "/api/v1/auth/login":
            body = json.loads(request.content)
            if body != {"email": "user@example.com", "password": "secret"}:
                return httpx.Response(401, json={})
            logins.append(body)
            return httpx.Response(200, json={"token": f"token-{len(logins)}"})
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        if not token or token in expired:
            return httpx.Response(401, json={})
        return httpx.Response(200, json={})

    def use(password="secret"):
        mod.http_client = httpx.AsyncClient(
            base_url="http://invoke", transport=httpx.MockTransport(handler),
            auth=mod.InvokeAIAuth("user@example.com", password),
        )
    return use


def test_signs_in_once_and_again_when_the_token_expires():
    mod = _module()
    logins, expired = [], set()
    _server(mod, logins, expired)()

    async def run():
        await mod._request("GET", "/api/v1/queue/default/status")
        await mod._request("GET", "/api/v1/queue/default/status")
        assert len(logins) == 1
        expired.add("token-1")
        await mod._request("POST", "/api/v1/images/upload", files={"file": ("a.png", b"x")})
        assert len(logins) == 2

    asyncio.run(run())


def test_wrong_password_is_reported_without_echoing_it():
    mod = _module()
    _server(mod, [])(password="wrong-password")
    with pytest.raises(mod.ToolError, match="sign-in failed") as error:
        asyncio.run(mod._request("GET", "/api/v1/queue/default/status"))
    assert "wrong-password" not in str(error.value)


def test_half_configured_credentials_are_rejected(monkeypatch):
    monkeypatch.setenv("INVOKEAI_EMAIL", "user@example.com")
    monkeypatch.delenv("INVOKEAI_PASSWORD", raising=False)
    mod = _module()
    with pytest.raises(mod.ToolError):
        mod._credentials()


def _models():
    def model(kind, base="wan", expert=None, variant=None):
        name = f"{kind}-{expert}"
        return {"key": name, "hash": "h", "name": name, "base": base, "type": kind,
                "expert": expert, "variant": variant}
    return [model("main", expert="high", variant="i2v_a14b"), model("main", expert="low", variant="i2v_a14b"),
            model("lora", expert="high"), model("lora", expert="low"), model("vae"),
            model("wan_t5_encoder", base="any")]


def test_generate_video_only_queues_and_links_every_node(monkeypatch):
    mod = _module()
    queued = []

    async def fake_list(model_type="main"):
        return [m for m in _models() if m["type"] == model_type]

    async def fake_enqueue(graph, tool, idempotency_key=None):
        queued.append(graph)
        return {"batch": {"batch_id": "batch-1"}}

    monkeypatch.setattr(mod, "list_models", fake_list)
    monkeypatch.setattr(mod, "enqueue_graph", fake_enqueue)
    text = asyncio.run(mod.generate_video("image.png", "clouds drift", 832, 480, 33, 16, 4, 7))

    assert "batch-1" in text
    graph = queued[0]
    assert graph["nodes"]["load"]["model"]["key"] == "main-high"
    assert graph["nodes"]["load"]["transformer_low_noise_model"]["key"] == "main-low"
    assert graph["nodes"]["denoise"]["seed"] == 7
    for edge in graph["edges"]:
        assert edge["source"]["node_id"] in graph["nodes"]
        assert edge["destination"]["node_id"] in graph["nodes"]


def test_generate_video_rejects_frame_count():
    mod = _module()
    with pytest.raises(mod.ToolError, match="4n\\+1"):
        asyncio.run(mod.generate_video("image.png", "move", 832, 480, 32, 16, 4, 1))


def test_get_generation_result_returns_video(monkeypatch):
    mod = _module()
    session = {
        "source_prepared_mapping": {"save_video": ["prepared"]},
        "results": {"prepared": {"type": "video_output", "video": {"video_name": "clip.mp4"},
                                 "width": 832, "height": 480, "num_frames": 33}},
    }
    answers = {
        "/api/v1/queue/default/b/batch-1/status": {"completed": 1, "total": 1, "failed": 0},
        "/api/v1/queue/default/item_ids": {"item_ids": [5]},
        "/api/v1/queue/default/i/5": {"batch_id": "batch-1", "session": session},
    }
    mod.http_client = httpx.AsyncClient(
        base_url="http://invoke",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=answers[r.url.path])),
    )
    result = asyncio.run(mod.get_generation_result("batch-1", 0, "none"))
    assert "/api/v1/videos/i/clip.mp4/full" in result[0].text


@pytest.mark.parametrize("url,allow,accepted", [
    ("http://10.0.0.5:9090", "", False),
    ("http://10.0.0.5:9090", "true", True),
    ("https://invoke.example", "", True),
    ("http://127.0.0.1:9090", "", True),
])
def test_password_is_not_sent_over_plain_http_without_opt_in(monkeypatch, url, allow, accepted):
    monkeypatch.setenv("INVOKEAI_BASE_URL", url)
    monkeypatch.setenv("INVOKEAI_EMAIL", "user@example.com")
    monkeypatch.setenv("INVOKEAI_PASSWORD", "secret")
    monkeypatch.setenv("INVOKEAI_ALLOW_INSECURE_AUTH", allow)
    mod = _module()
    if accepted:
        assert mod._credentials() is not None
    else:
        with pytest.raises(mod.ToolError, match="plain HTTP"):
            mod._credentials()
