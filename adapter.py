#!/usr/bin/env python3
"""
OpenGateway → OpenAI-compatible API adapter.

Gitlawb Opengateway (https://gitlawb.com/opengateway) is *almost* OpenAI-compatible
but has several quirks that break standard OpenAI SDK clients:

  1. Uses `max_completion_tokens` instead of `max_tokens`
  2. Rejects requests containing `store` or `stream_options` fields
  3. Requires `Accept-Encoding: identity` (no gzip)
  4. `/v1/models` returns 404 — no model listing endpoint
  5. Auth via `Authorization: Bearer ogw_live_...`

This proxy sits between any standard OpenAI SDK client and Opengateway,
translating requests on the fly so the client sees a vanilla OpenAI API.

Usage:
  pip install aiohttp
  export OPENGATEWAY_API_KEY=ogw_live_...
  python adapter.py

  # Point your OpenAI client at it:
  #   base_url = http://localhost:8787/v1
  #   api_key  = anything (proxy uses OPENGATEWAY_API_KEY env var)
"""

import os
import json
import asyncio
import logging
from aiohttp import web, ClientSession, ClientTimeout

# ── Config ──────────────────────────────────────────────────────────────────

OPENGATEWAY_BASE_URL = os.environ.get(
    "OPENGATEWAY_BASE_URL", "https://opengateway.gitlawb.com/v1"
)
OPENGATEWAY_API_KEY = os.environ.get("OPENGATEWAY_API_KEY", "")
LISTEN_HOST = os.environ.get("ADAPTER_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("ADAPTER_PORT", "8787"))
DEBUG = os.environ.get("ADAPTER_DEBUG", "").lower() in ("1", "true", "yes")

# Static model catalog — Opengateway has no /v1/models endpoint.
# Source: openclaude/src/integrations/gateways/gitlawb-opengateway.ts
MODEL_CATALOG = [
    {"id": "auto",                              "object": "model", "owned_by": "opengateway"},
    {"id": "mimo-v2.5-pro",                     "object": "model", "owned_by": "opengateway"},
    {"id": "mimo-v2.5",                         "object": "model", "owned_by": "opengateway"},
    {"id": "mimo-v2-flash",                     "object": "model", "owned_by": "opengateway"},
    {"id": "google/gemini-3.1-flash-lite",      "object": "model", "owned_by": "opengateway"},
    {"id": "minimax/minimax-m3",                "object": "model", "owned_by": "opengateway"},
    {"id": "qwen/qwen3.7-max",                 "object": "model", "owned_by": "opengateway"},
    {"id": "z-ai/glm-5.2",                      "object": "model", "owned_by": "opengateway"},
    {"id": "nvidia/nemotron-3-ultra-550b-a55b:free", "object": "model", "owned_by": "opengateway"},
]

# Fields Opengateway rejects — must be stripped from request body.
STRIP_BODY_FIELDS = {"store", "stream_options"}

# Opengateway uses max_completion_tokens, not max_tokens.
RENAME_FIELDS = {"max_tokens": "max_completion_tokens"}

# Headers to add to upstream request.
UPSTREAM_HEADERS = {
    "Accept-Encoding": "identity",
    "Content-Type": "application/json",
}

logging.basicConfig(
    level=logging.DEBUG if DEBUG else logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("opengateway-adapter")

# ── Request translation ──────────────────────────────────────────────────────


def translate_request_body(body: dict) -> dict:
    """
    Transform a standard OpenAI chat-completions request body into
    Opengateway's expected format.
    """
    # Deep copy so we don't mutate caller's dict
    translated = dict(body)

    # Strip fields Opengateway rejects
    for field in STRIP_BODY_FIELDS:
        translated.pop(field, None)

    # Rename max_tokens → max_completion_tokens.
    # If both present, max_completion_tokens wins and max_tokens is dropped.
    if "max_tokens" in translated:
        if "max_completion_tokens" not in translated:
            translated["max_completion_tokens"] = translated["max_tokens"]
        translated.pop("max_tokens")

    return translated


def build_upstream_headers(original_headers: dict) -> dict:
    """Build headers for the upstream Opengateway request."""
    headers = dict(UPSTREAM_HEADERS)
    # Auth: Bearer token from env var
    if OPENGATEWAY_API_KEY:
        headers["Authorization"] = f"Bearer {OPENGATEWAY_API_KEY}"
    else:
        # Fall back to client-provided auth header if env var not set
        auth = original_headers.get("Authorization") or original_headers.get(
            "authorization"
        )
        if auth:
            headers["Authorization"] = auth
    return headers


# ── HTTP handlers ────────────────────────────────────────────────────────────


async def handle_models(request: web.Request) -> web.Response:
    """GET /v1/models — return static catalog (Opengateway has no /models)."""
    return web.json_response({"object": "list", "data": MODEL_CATALOG})


async def handle_chat_completions(request: web.Request) -> web.StreamResponse:
    """
    POST /v1/chat/completions — proxy to Opengateway with field translation.
    Handles both streaming (SSE) and non-streaming responses.
    """
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return web.json_response(
            {"error": {"message": "Invalid JSON body", "type": "invalid_request_error"}},
            status=400,
        )

    is_stream = body.get("stream", False)
    translated = translate_request_body(body)
    upstream_url = f"{OPENGATEWAY_BASE_URL}/chat/completions"
    headers = build_upstream_headers(request.headers)

    log.debug("→ %s stream=%s model=%s", upstream_url, is_stream, translated.get("model"))
    log.debug("  body: %s", json.dumps(translated)[:500])

    if is_stream:
        return await _proxy_stream(request, upstream_url, headers, translated)
    else:
        return await _proxy_request(upstream_url, headers, translated)


async def _proxy_request(url: str, headers: dict, body: dict) -> web.Response:
    """Non-streaming proxy: single request → single response."""
    timeout = ClientTimeout(total=120)
    async with ClientSession(timeout=timeout) as session:
        async with session.post(url, headers=headers, json=body) as resp:
            resp_body = await resp.text()
            # Pass through status and body as-is (already OpenAI format)
            return web.Response(
                status=resp.status,
                body=resp_body,
                content_type="application/json",
            )


async def _proxy_stream(
    request: web.Request, url: str, headers: dict, body: dict
) -> web.StreamResponse:
    """Streaming proxy: relay SSE chunks from Opengateway to client."""
    timeout = ClientTimeout(total=300)
    resp = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )
    await resp.prepare(request)

    try:
        async with ClientSession(timeout=timeout) as session:
            async with session.post(url, headers=headers, json=body) as upstream:
                if upstream.status != 200:
                    # Non-200 upstream — relay as error event then close
                    error_body = await upstream.text()
                    log.error("upstream error %d: %s", upstream.status, error_body[:300])
                    await resp.write(
                        f"data: {json.dumps({'error': json.loads(error_body)})}\n\n".encode()
                    )
                    await resp.write(b"data: [DONE]\n\n")
                    await resp.write_eof()
                    return resp

                # Relay SSE chunks as they arrive
                async for chunk in upstream.content:
                    await resp.write(chunk)
                    # Flush each chunk immediately
                    await resp.drain()

                await resp.write_eof()
    except asyncio.CancelledError:
        log.debug("client disconnected mid-stream")
        raise
    except Exception as e:
        log.error("stream proxy error: %s", e)
        try:
            await resp.write(
                f"data: {json.dumps({'error': {'message': str(e), 'type': 'proxy_error'}})}\n\n".encode()
            )
            await resp.write(b"data: [DONE]\n\n")
            await resp.write_eof()
        except Exception:
            pass

    return resp


async def handle_health(request: web.Request) -> web.Response:
    """GET /health — simple health check."""
    return web.json_response({"status": "ok", "upstream": OPENGATEWAY_BASE_URL})


# ── App ──────────────────────────────────────────────────────────────────────


def create_app() -> web.Application:
    app = web.Application(client_max_size=10 * 1024 * 1024)  # 10MB

    # Standard OpenAI-compatible routes
    app.router.add_get("/v1/models", handle_models)
    app.router.add_post("/v1/chat/completions", handle_chat_completions)
    # Some clients use /chat/completions without /v1 prefix
    app.router.add_post("/chat/completions", handle_chat_completions)
    app.router.add_get("/models", handle_models)

    # Health check
    app.router.add_get("/health", handle_health)
    app.router.add_get("/", handle_health)

    return app


def main():
    if not OPENGATEWAY_API_KEY:
        log.warning(
            "OPENGATEWAY_API_KEY not set — proxy will fall back to client-provided auth header"
        )

    log.info("Opengateway adapter starting on %s:%d", LISTEN_HOST, LISTEN_PORT)
    log.info("  Upstream: %s", OPENGATEWAY_BASE_URL)
    log.info("  Models:   %d static entries", len(MODEL_CATALOG))
    log.info("  Point OpenAI client base_url → http://localhost:%d/v1", LISTEN_PORT)

    app = create_app()
    web.run_app(app, host=LISTEN_HOST, port=LISTEN_PORT, access_log=DEBUG)


if __name__ == "__main__":
    main()
