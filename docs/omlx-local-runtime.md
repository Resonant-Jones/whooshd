# oMLX local runtime (experimental)

Whoosh'd can route a pinned MLX text model through an independently installed
oMLX server. This is an optional external runtime, not a replacement for the
existing MLX-LM, MLX-VLM or llama.cpp lanes. Whoosh'd owns admission and request
routing; oMLX owns GPU execution, batching, model residency and its cache.

The initial integration targets the oMLX 0.8.5 HTTP interface. It binds one
exact model ID to one local server, does not launch or kill oMLX, and does not
claim qualification of tools, multimodal requests, structured output,
reasoning controls, cross-user cache isolation or adaptive concurrency.

## Prepare while online

1. Install a verified Apple Silicon release of
   [oMLX](https://github.com/jundot/omlx/releases). The bundled command-line
   launcher is used below; adjust its path to your installed application.
2. Download the entire MLX checkpoint and tokenizer into a local model
   directory. Do not rely on a partially downloaded Hugging Face cache.
   Start with a small model that fits alongside your normal applications.
   A larger model requires separate memory and inference qualification.
3. Install this Whoosh'd branch and dependencies before disconnecting:

   ```sh
   python3 -m venv .venv
   .venv/bin/python -m pip install -e '.[omlx]'
   ```

## Run a dedicated local instance

In the first terminal, start oMLX using a local model directory. In this example
the model directory contains a subdirectory named
`gemma-4-e2b-it-4bit`. Keep the server on loopback, concurrency at one, and
persistent KV caching disabled for the initial trial:

```sh
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
"$HOME/Applications/oMLX.app/Contents/MacOS/omlx-cli" serve \
  --model-dir "$HOME/.omlx/models" \
  --base-path "$HOME/.omlx/whooshd-local" \
  --host 127.0.0.1 --port 8083 \
  --memory-guard balanced --max-concurrent-requests 1 \
  --no-cache --sse-keepalive-mode comment --log-level warning --headless
```

Confirm the exact model ID using
`curl http://127.0.0.1:8083/v1/models/status`.
Do not enable remote model fallback. Verify the model's provenance before
enabling any custom model code. Local model paths and registry IDs must be
adjusted for the checkpoint actually installed.

Create `omlx-local.yaml` outside the tracked repository, for example:

```yaml
models:
  gemma-4-e2b-it-4bit:
    display_name: Gemma 4 E2B local
    engine: omlx
    format: mlx
    path: /absolute/path/to/gemma-4-e2b-it-4bit
    modalities: [text]
    context_window: 8192
```

The path is descriptive for the broker; oMLX discovers and loads the weights.
The registry context window is not proof of an adequate memory budget.

In the second terminal, from the installed Whoosh'd checkout:

```sh
export WHOOSHD_OMLX_ENABLED=1
export WHOOSHD_OMLX_SERVER_URL=http://127.0.0.1:8083
export WHOOSHD_OMLX_MODEL=gemma-4-e2b-it-4bit
export WHOOSHD_MODEL_REGISTRY_PATH=/absolute/path/to/omlx-local.yaml
export WHOOSHD_MAX_ACTIVE_REQUESTS=1
export WHOOSHD_OMLX_MAX_CONCURRENT_REQUESTS=1
export WHOOSHD_THREADWAKE_ENABLED=0
export WHOOSHD_OMLX_ALLOW_LIFECYCLE=1
.venv/bin/python -m uvicorn whooshd.app:app --host 127.0.0.1 --port 8000
```

Use the explicit registry to prevent the legacy stub fallback from answering
unknown model IDs. `WHOOSHD_OMLX_ALLOW_LIFECYCLE` defaults to off; enable it
only for a dedicated instance whose model residency Whoosh'd may control.
Do not share that instance with other active clients when exercising unload.
If the server requires authentication, supply
`WHOOSHD_OMLX_API_KEY` locally; never commit the key. The adapter bypasses
environment HTTP proxies and rejects non-loopback server URLs.

## Verify before relying on offline operation

```sh
.venv/bin/python scripts/smoke_omlx.py \
  --broker http://127.0.0.1:8000 \
  --model gemma-4-e2b-it-4bit --exercise-lifecycle
```

The smoke script exercises the configured target, plain chat, SSE streaming,
generate, model provenance, unknown-model rejection, and (with the explicit
flag) warmup/unload. Run it again with Wi-Fi disabled after staging all
dependencies and model files. The offline environment variables prevent
normal Hugging Face downloads; they do not enforce an OS network sandbox.

For a 24 GB development laptop, begin with a small model and a single request.
Qwen 4 35B variants, SSD-backed embedding offload, quantized KV caches, MTP,
and larger contexts require their own measurements on that machine. The
broker does not configure those engine features in this pilot. GitHub carries
the adapter code, not the oMLX application or model weights.

An offline chat lane does not by itself make Codex, cloud authentication,
hosted Codexify services or remote tools work without connectivity. A complete
offline coding workflow needs a local client/agent that can use this endpoint,
local project files, tools and dependencies; those are separate qualification
surfaces.
