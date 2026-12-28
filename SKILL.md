---
name: invokeai-image-generation
description: Generate, transform and upscale images through a local InvokeAI instance using the mcp-server-invokeai MCP server. Use when a user asks to create an image from a prompt, restyle an existing image (img2img), upscale an image, or check available models and the InvokeAI queue.
---

# InvokeAI Image Generation

Uses the tools of `mcp-server-invokeai` (InvokeAI REST API, default `http://127.0.0.1:9090`).

## Workflow

1. `list_models` (`model_type`: main, vae, lora, controlnet, embedding, spandrel_image_to_image) to find a `model_key` when the user wants a specific model; omit it to use the default.
2. `generate_image` for text-to-image; `img2img` to transform an existing image; `upscale_image` to enlarge one.
3. Results return an `image_name` that can be passed as `image_path` to `img2img`/`upscale_image` to chain steps.
- `generate_video` animates a start image; it only queues the job (many minutes), so collect it later with `get_generation_result` and never queue it twice.
- `upload_image` sends a small image from the client (base64, with `sha256`) and returns its `image_name`; use it when the file is not on the server's disk.
4. If a generation answers that it is still running, call `get_generation_result` with the returned `batch_id` (repeat while pending); do not start a new generation. A finished video shows a preview; do not ask for `include_media="inline"` unless the whole file is needed, and read the `invokeai://` resource to get the file.
5. `get_queue_status` if a job seems stuck.

## Notes

- Generation can take minutes; start with small sizes/steps (512px, 20-30 steps) when iterating.
- Local file paths must be inside `$HOME`, the temp dir or `INVOKEAI_UPLOAD_ROOT`, and be png/jpg/webp.
- With `INVOKEAI_READ_ONLY=true` only `list_models`, `get_queue_status` and `get_generation_result` exist.
- Image tools are CREATE operations: each call enqueues a job and saves a new image,
  without replacing the original. Listing/status tools are READ_ONLY.
- Use `mcp-server-invokeai` or `python -m mcp_server_invokeai` over stdio.
- If output is truncated, narrow the request. Do not retry generation blindly:
  a timeout or missing output can still leave a job/image in InvokeAI.
  Slow GPU: long jobs are reported as pending and fetched with `get_generation_result`; one call waits at most `INVOKEAI_MAX_WAIT_SECONDS` (25 s), so repeat `get_generation_result`. Pass an `idempotency_key` to make a retry safe (refused if InvokeAI lacks the receipt API; then call without it and do not repeat blindly).
