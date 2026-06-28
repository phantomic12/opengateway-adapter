# OpenGateway → OpenAI Adapter

Proxy that makes [Gitlawb Opengateway](https://gitlawb.com/opengateway) API
behave like a standard OpenAI API.

## Problem

Opengateway is *almost* OpenAI-compatible but breaks standard OpenAI SDK clients:

| Quirk | OpenAI standard | Opengateway |
|-------|-----------------|-------------|
| Max tokens field | `max_tokens` | `max_completion_tokens` |
| `store` field | Accepted | Rejected (400) |
| `stream_options` field | Accepted | Rejected (400) |
| `Accept-Encoding` | gzip OK | Must be `identity` |
| `/v1/models` | Returns model list | 404 — no endpoint |
| Auth header | `Authorization: Bearer sk-...` | `Authorization: Bearer ogw_live_...` |

## Solution

This proxy sits between your OpenAI client and Opengateway:

```
OpenAI SDK  →  Adapter (localhost:8787)  →  opengateway.gitlawb.com
                  ↳ translates fields
                  ↳ strips rejected fields
                  ↳ adds correct headers
                  ↳ serves static /v1/models
                  ↳ relays SSE streams
```

## Quick start

### Option A: Docker (recommended)

```bash
git clone <this-repo> && cd opengateway-adapter

# Create .env with your API key
echo "OPENGATEWAY_API_KEY=***   docker compose up -d
```

Adapter starts on `http://localhost:8787`.

### Option B: Direct Python

```bash
git clone <this-repo> && cd opengateway-adapter
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt

export OPENGATEWAY_API_KEY=***   python adapter.py
```
Adapter starts on `http://localhost:8787`.

## Usage

Point any OpenAI-compatible client at the adapter:

### Python (openai SDK)

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://localhost:8787/v1",
    api_key="anything",  # proxy uses OPENGATEWAY_API_KEY env var
)

# Works with standard max_tokens — adapter renames it
resp = client.chat.completions.create(
    model="auto",
    messages=[{"role": "user", "content": "Hello!"}],
    max_tokens=100,
)
print(resp.choices[0].message.content)
```

### curl

```bash
curl http://localhost:8787/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer dummy" \
  -d '{
    "model": "auto",
    "messages": [{"role": "user", "content": "Hello!"}],
    "max_tokens": 100
  }'
```

### Open WebUI / LibreChat / etc.

Set:
- Base URL: `http://localhost:8787/v1`
- API Key: any non-empty string
- Model: `auto` (smart routing) or specific model from catalog

## Available models

| Model ID | Description |
|----------|-------------|
| `auto` | Smart routing — gateway picks cheapest capable model |
| `mimo-v2.5-pro` | Xiaomi MiMo V2.5 Pro |
| `mimo-v2.5` | Xiaomi MiMo V2.5 |
| `mimo-v2-flash` | Xiaomi MiMo V2 Flash |
| `google/gemini-3.1-flash-lite` | Gemini 3.1 Flash Lite |
| `minimax/minimax-m3` | MiniMax M3 |
| `qwen/qwen3.7-max` | Qwen 3.7 Max |
| `z-ai/glm-5.2` | GLM 5.2 |
| `nvidia/nemotron-3-ultra-550b-a55b:free` | Nemotron 3 Ultra (free) |

## Config

| Env var | Default | Description |
|---------|---------|-------------|
| `OPENGATEWAY_API_KEY` | (none) | Your Opengateway API key |
| `OPENGATEWAY_BASE_URL` | `https://opengateway.gitlawb.com/v1` | Upstream URL |
| `ADAPTER_HOST` | `0.0.0.0` | Listen address |
| `ADAPTER_PORT` | `8787` | Listen port |
| `ADAPTER_DEBUG` | (none) | Set to `1` for verbose logging |

## How it works

1. **Request translation**: Incoming OpenAI-format requests have `max_tokens`
   renamed to `max_completion_tokens`, and `store`/`stream_options` stripped.

2. **Header injection**: `Accept-Encoding: identity` and `Authorization: Bearer
  ***

3. **Static model list**: `/v1/models` returns a static catalog since
   Opengateway has no model listing endpoint.

4. **Streaming relay**: SSE chunks from upstream are relayed to client
   unchanged — no buffering, no transformation.

5. **Passthrough**: Response bodies from Opengateway are already OpenAI-format,
   so no response translation needed.
