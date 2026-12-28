# Whoosh'd

![Whoosh’d inference manifold: a sapphire glass intake routes controlled flows into independent runtime lanes](docs/assets/whooshd-inference-manifold.png)

**Local-first, capacity-aware inference broker for Apple Silicon and self-hosted AI workflows.**

Make better use of the hardware you already own.

Whoosh'd gives applications a single API in front of local inference runtimes. It resolves models to their engines, manages competing requests within operator-defined capacity limits, applies model-specific context policy, and makes runtime behavior observable.

It is a control plane, not a replacement for MLX, MLX-VLM, or llama.cpp. Those engines perform inference; Whoosh'd coordinates access to them. Use it standalone or as the local provider boundary for [Codexify](docs/codexify-integration.md).

## Release status

- **Latest published release:** [v0.1.0](https://github.com/Resonant-Jones/whooshd/releases/tag/v0.1.0), the first general-availability release.
- **Development branch:** `main` carries unreleased v0.1.1 work, including lane-aware admission, queue ownership and capacity reservation fixes, per-model context budgets, and runtime calibration.

This README describes the development branch. Not every capability described here is present in the tagged v0.1.0 release. See the [changelog](CHANGELOG.md) and [v0.1.0 release notes](docs/releases/v0.1.0.md) for the distinction.

Real-model deployment qualification is target-specific. A passing automated test suite, model inventory entry, or published release does not establish that a given model, backend version, or host configuration is ready for production.

## Why Whoosh'd?

If you only need a single model in a local application, a direct inference server may be sufficient. Whoosh'd is useful when local inference needs to behave like shared infrastructure:

- **One integration surface:** route text, vision-language, and GGUF workloads through an OpenAI-compatible chat API.
- **Operator-owned routing:** an optional authoritative registry constrains which models may execute and where.
- **Capacity-aware execution:** account for both the broker's active-request budget and the selected runtime's own concurrency ceiling.
- **Model-specific context policy:** reject requests estimated to exceed calibrated limits instead of silently truncating them or relying on upstream failures.
- **Predictable overload:** reject excess requests or deliberately enable bounded chat queueing.
- **Observable operation:** separate liveness from readiness, correlate requests, inspect lifecycle state, and calibrate on real hardware.
- **Backend-aware optimization:** observe prefix-reuse opportunities without claiming that metadata analysis is native KV caching.

## Measured results

Whoosh'd includes tools for measuring the behavior of a real deployment rather than assuming that a larger context window, more concurrent requests, or a cache flag will improve it.

### Gemma 4 12B on Apple M4 / 32 GB

Recorded in November 2026 on a Mac mini (Mac16,10), using `mlx-community/gemma-4-12B-it-qat-4bit` and the MLX-VLM server.

**CWC-013 — lane concurrency experiment.** Four attested short-burst runs compared concurrency 1 with concurrency 2 on isolated brokers, with the lane and global ceiling both explicitly set to 2. The existing broker on port 8000 was not modified.

| Run | Aggregate tok/s at x1 | Aggregate tok/s at x2 | Gain | Per-request latency change | Warm-band swap-out / verdict |
|---|---:|---:|---:|---:|---|
| A | 8.218 | 13.661 | +66% | +15.2% | 0 pages / PASS |
| B | 7.383 | 14.920 | +102% | −1.4% | 0 pages / PASS |
| C | 7.351 | 12.457 | +69.5% | +18.8% | 30,016 pages at x2 / FAILED |
| D | 8.209 | 15.679 | +91.0% | +5.4% | 0 pages / PASS |

Each x2 band completed both requests (8/8 across the four runs), observed two active broker jobs with zero queued jobs, and verified lifecycle cleanup at rest. Aggregate throughput increased by 66–102%, while the recorded per-request latency change ranged from −1.4% to +18.8%.

One run failed its paging/thrash criterion after a cold warm-up faulted model weights back into memory. That association is not proof of causation. The experiment does **not** establish sustained throughput, a safe concurrency above 2, or a paging-free production setting. The MLX-VLM lane still defaults to concurrency 1.

Read the [experiment and corrected-harness amendments (§§8–9)](docs/validation/2026-11-03-cwc013-lane-concurrency-experiment.md).

**CWC-012 — runtime baseline.** The earlier v0.1.0 deployment measurement recorded:

| Metric | Observed |
|---|---:|
| Warm time to first visible token (TTFT) | ~497 ms |
| Warm total turn latency | ~10.4 s |
| Upstream prefill latency | ~275 ms |
| Per-request generation rate | ~7 tok/s |
| Upstream cached prompt-token fraction | 698/730 (95.6%) |

The deployment had an effective lane concurrency of 1. Each attempted band had only one successful request out of two attempts, so the warm TTFT and turn latency are single observations, not reliable latency percentiles. The historical calibration harness had band-throttling defects subsequently corrected on `main`; this is a baseline deployment observation, not validated multi-concurrency calibration.

The cache value is the upstream engine's reported cached-token fraction for one repeated synthetic prompt, **not a workload-wide hit rate or a ThreadWake KV reuse result**. Prefill was approximately 2.7% of the measured warm turn, suggesting decode and concurrency were more consequential optimization targets for that configuration.

Read the [runtime calibration packet](docs/validation/2026-11-02-cwc012-runtime-calibration.md) and [changelog](CHANGELOG.md). Neither experiment is an engine-to-engine benchmark or a general speedup guarantee.

## Quick start

Python 3.11 or later. The default stub runtime requires no models, MLX, or Apple Silicon.

```bash
git clone https://github.com/Resonant-Jones/whooshd.git
cd whooshd
# Optional: check out v0.1.0 for the published release.
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
WHOOSHD_ADAPTER=stub whoosh -d
```

The default listener is `127.0.0.1:8000`.

```bash
curl -fsS http://127.0.0.1:8000/health
curl -fsS http://127.0.0.1:8000/ready
curl -fsS http://127.0.0.1:8000/v1/models
curl -fsS http://127.0.0.1:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"stub-model","messages":[{"role":"user","content":"Hello"}]}'
```

For SSE streaming, set `"stream":true` and use `curl -N`. A normal successful stream terminates with `data: [DONE]`.

The stub checks API plumbing; it does not run a language model.

```bash
whoosh status
whoosh logs
whoosh down
```

Equivalent daemon commands: `whooshd up`, `whooshd down`, `whooshd-up`, and `whooshd-down`. The CLI tracks one daemon through `~/.whooshd/whooshd.pid` and `~/.whooshd/whooshd.log`; changing the port does not create independent process state.

For foreground development instead of the daemon:

```bash
python -m uvicorn whooshd.app:app --host 127.0.0.1 --port 8000
```

Run the automated suite with `python -m pytest -v`, or run the compatibility probe against a running broker:

```bash
python -m whooshd.compat.probe_server --base-url http://127.0.0.1:8000
```

See the [operator guide](docs/operator-guide.md) for smoke checks and troubleshooting.

## Architecture

```text
Client / Codexify / OpenAI-compatible application
                     |
             Whoosh'd HTTP API
                     |
          Model resolution / registry
                     |
           Admission + context policy
          global budget AND lane budget
                     |
          Backend request boundary
                     |
       bounded chat queue (when enabled)
                     |
              Runtime dispatch
       +-- MLX-LM Server (text)
       +-- MLX-VLM (vision-language)
       +-- llama.cpp (GGUF)
       +-- MLX in-process (legacy)
       +-- stub (test)
```

The diagram is conceptual: the chat backend request is filtered before it is enqueued; generate has no waiting-queue path and filters at dispatch. The resolved route is retained for execution. Only canonical inference fields and declared adapter extensions reach the backend; Whoosh'd orchestration metadata and ThreadWake controls do not.

See [architecture](docs/architecture.md), [request and backend boundary](docs/request-contract.md), and [model registry](docs/model-registry.md).

## Runtime support

| Runtime | Integration | Activation / qualification |
|---|---|---|
| Stub | Deterministic baseline | Always registered; no model required |
| MLX-LM Server | Apple Silicon text inference | `WHOOSHD_MLX_ENABLED=true`; configured upstream |
| MLX-VLM | Vision-language inference | `WHOOSHD_MLX_VLM_ENABLED=true`; configured upstream and model |
| llama.cpp | GGUF inference | Configured external server or explicitly managed runtime |
| MLX in-process | Legacy text adapter | `WHOOSHD_ADAPTER=mlx`; optional MLX dependencies |

The MLX server lanes require separately installed compatible runtime packages; installing Whoosh'd alone does not install every engine. Each real runtime must be validated on the target host with the intended model.

### MLX-LM Server

In the Whoosh'd environment on a compatible Apple Silicon Mac:

```bash
pip install -e ".[dev,mlx]"
```

```bash
# Terminal 1: start the text runtime
export WHOOSHD_MLX_MODEL=mlx-community/Llama-3.2-3B-Instruct-4bit
export WHOOSHD_MLX_HOST=127.0.0.1
export WHOOSHD_MLX_PORT=8081
bash scripts/start_mlx_lm_runtime.sh
```

```bash
# Terminal 2: start the broker (same activated environment)
WHOOSHD_MLX_ENABLED=true \
WHOOSHD_MLX_MODEL=mlx-community/Llama-3.2-3B-Instruct-4bit \
WHOOSHD_MLX_HOST=127.0.0.1 \
WHOOSHD_MLX_PORT=8081 \
python -m uvicorn whooshd.app:app --host 127.0.0.1 --port 8000
```

The startup helper uses `python -m mlx_lm server`; use a compatible upstream version. The model ID in the example may trigger a download unless the checkpoint is already local. For offline operation, provision the runtime dependencies and model weights in advance.

### MLX-VLM and GGUF

For a separately running MLX-VLM server on loopback, enable `WHOOSHD_MLX_VLM_ENABLED`, set `WHOOSHD_MLX_VLM_MODEL` to the configured model, and point `WHOOSHD_MLX_VLM_HOST` / `WHOOSHD_MLX_VLM_PORT` at the upstream (defaults `127.0.0.1` / `8082`). See the [paired launchd runtime guide](docs/ops/whooshd-launchd-local-runtime.md) for the machine-specific operator installation and live proof requirements.

For an already running llama.cpp server:

```bash
WHOOSHD_ADAPTER=llama_cpp \
WHOOSHD_LLAMA_CPP_SERVER_URL=http://127.0.0.1:8080 \
WHOOSHD_LLAMA_CPP_MODEL_PATH=/path/to/model.gguf \
python -m uvicorn whooshd.app:app --host 127.0.0.1 --port 8000
```

See [MLX environment setup](docs/mlx-environment.md), [model management](docs/model-management.md), and [manual runtime validation](docs/manual-runtime-validation.md).

## Routing and resource management

### Authoritative model registry

Set `WHOOSHD_MODEL_REGISTRY_PATH` to an explicit registry YAML to make it the operator's routing boundary. Enabled entries resolve to their declared adapters; unknown or disabled IDs are rejected without heuristic fallback. An unavailable configured registry fails closed. With no explicit registry, compatibility fallback behavior remains available.

The [guest registry example](configs/models.friends-family-guest.yaml) is machine-specific, not a portable default.

### Admission and lane-aware scheduling (unreleased v0.1.1)

The controller answers whether work can execute now. The global and per-lane ceilings use separate counters:

- Global active jobs must be below the effective broker limit.
- For adapters declaring a ceiling, active jobs in the selected runtime lane must be below that lane's limit.
- A queued chat request is checked against its own lane again before release. The grant reserves capacity immediately and wakes the owning waiter, rather than allowing another arrival to consume its slot. Expired queue entries do not receive execution grants.

A saturated vision lane therefore does not automatically block an independent text lane when the broker still has available global capacity. The limits are concurrency controls, not hard allocations of physical memory.

Both `/v1/chat/completions` and `/v1/generate` resolve the route before admission. Chat can wait in a bounded queue; generate rejects overload with 429 rather than entering that queue.

Default overload behavior is reject-only. To enable bounded chat waiting, restart the broker with:

```bash
export WHOOSHD_ENABLE_QUEUE=true
export WHOOSHD_MAX_QUEUE_DEPTH=8
export WHOOSHD_QUEUE_TIMEOUT_SECONDS=10  # explicit override; default is 120
```

The default scheduler is FIFO among eligible candidates. The optional `cache_aware_fifo` policy uses bounded bypasses to prefer cache-affine candidates; this is not proof of a KV hit, continuous batching, or higher throughput. Queueing trades overload errors for potentially greater waiting latency.

### Capacity profiles and context budgets

`fixed` (default) uses the operator's global ceiling. `adaptive` can only lower that global limit using an eligible `CapacityProfile`; it never raises it above the operator ceiling. The profile must match the configured model, runtime, machine class, and recorded host memory when present. A missing, invalid, or mismatched profile falls back to the global operator ceiling; lane constraints still apply.

On `main`, a loaded profile can also supply context budgets independently of fixed/adaptive concurrency mode. Budget lookup uses the resolved model identity and checks host/runtime eligibility; an unmatched or uncalibrated model does not inherit another model's budget.

| Profile field | Policy |
|---|---|
| `hard_max_tokens` | Reject an estimated combined request cost above the ceiling |
| `recommended_max_tokens` | Advisory operating target, not a hard rejection |
| `interactive_max_tokens` | Latency-sensitive target |
| `max_input_tokens` | Separate limit for whole input, including estimated media cost |
| `max_output_tokens` | Separate limit for requested output |
| `multimodal_token_estimate` | Optional estimate per media unit |

The request cost includes text and prompt-affecting structured fields, reserved output, and estimated multimodal content. When both `max_tokens` and `max_completion_tokens` are present, the larger output limit is reserved. Known budget breaches return `context_overflow`; the broker does not silently clamp requested output.

Cost precision is identified as `exact`, `estimated`, or `unknown` in context evaluation. In particular, unavailable media costing is not proof of zero cost. These are best-effort admission checks, not a guarantee that an upstream tokenizer/template will fit the actual context or that the host cannot run out of memory. The context budget is not a change to a model's native context window.

See [capacity controller](docs/capacity-controller.md), [operator context policy](docs/operator-guide.md#per-model-context-policy), [queue and admission](docs/queue-and-admission.md), and [scheduler](docs/scheduler.md).

### Configuration defaults

Selected defaults checked against the development branch's configuration and CLI:

| Variable | Default |
|---|---|
| `WHOOSHD_ADAPTER` | `stub` |
| `WHOOSHD_MODEL_REGISTRY_PATH` | unset |
| `WHOOSHD_MAX_ACTIVE_REQUESTS` | `2` |
| `WHOOSHD_ENABLE_QUEUE` | `false` |
| `WHOOSHD_MAX_QUEUE_DEPTH` | `8` |
| `WHOOSHD_QUEUE_TIMEOUT_SECONDS` | `120` |
| `WHOOSHD_QUEUE_POLL_INTERVAL_MS` | `25` |
| `WHOOSHD_SCHEDULER_POLICY` | `fifo` |
| `WHOOSHD_SCHEDULER_MAX_BYPASS` | `1` |
| `WHOOSHD_CAPACITY_MODE` | `fixed` |
| `WHOOSHD_CAPACITY_PROFILE_PATH` | unset |
| `WHOOSHD_CAPACITY_MODEL_ID` | unset |
| `WHOOSHD_CAPACITY_RUNTIME` | unset |
| `WHOOSHD_CAPACITY_MACHINE_CLASS` | unset |
| `WHOOSHD_CAPACITY_MEMORY_PRESSURE_DENY` | `true` (pressure-dependent policy; not an OOM guarantee) |
| `WHOOSHD_MLX_MAX_CONCURRENT_REQUESTS` | `2` |
| `WHOOSHD_MLX_VLM_MAX_CONCURRENT_REQUESTS` | `1` |
| `WHOOSHD_LLAMA_CPP_MAX_CONCURRENT_REQUESTS` | `2` |
| `WHOOSHD_RUNTIME_ACQUIRE_TIMEOUT_SECONDS` | `5.0` |
| `WHOOSHD_DEFAULT_MAX_TOKENS` | `256` |
| `WHOOSHD_MAX_REQUEST_MAX_TOKENS` | `32768` (request limit, not model context size) |
| `WHOOSHD_MLX_ENABLED` / `WHOOSHD_MLX_VLM_ENABLED` | `false` / `false` |
| `WHOOSHD_LLAMA_CPP_AUTO_START` | `false` |
| `WHOOSHD_THREADWAKE_ENABLED` / `WHOOSHD_THREADWAKE_MODE` | `false` / `off` |
| `WHOOSHD_BATCH_EXECUTION_ENABLED` / `WHOOSHD_MLX_BATCH_EXECUTION_ENABLED` | `false` / `false` |

See [configuration source](whooshd/config.py), [operator guide](docs/operator-guide.md), and [capacity profile schema](whooshd/capacity_profile.py) for the complete settings and identity requirements.

## API and client integration

| Method | Path | Purpose |
|---|---|---|
| POST | `/v1/chat/completions` | OpenAI-compatible chat, including SSE |
| POST | `/v1/generate` | Codexify-style text generation |
| GET | `/v1/models`, `/api/tags` | OpenAI- and Ollama-shaped model inventory |
| GET | `/models` | Native model inventory |
| GET | `/health`, `/ready`, `/health/runtime` | Liveness, readiness (200/503), runtime health |
| GET | `/runtime`, `/runtime/model` | Runtime and model lifecycle snapshots |
| POST | `/runtime/model/warmup`, `/runtime/model/unload` | Model lifecycle controls |
| GET | `/runtime/requests` | Request lifecycle records |
| POST | `/runtime/requests/{id}/cancel` | Request cancellation |
| GET | `/runtime/admission`, `/runtime/capacity` | Admission counters and global capacity decision |
| GET | `/health/threadwake`, `/runtime/threadwake/analysis` | ThreadWake status and aggregate analysis |
| POST | `/runtime/threadwake/flush` | Flush ThreadWake entries |

Interactive API docs are available at `http://127.0.0.1:8000/docs`. The capacity snapshot is not a complete per-lane certificate or an upstream readiness guarantee.

Clients opting into the versioned control contract send `X-Whooshd-Contract-Version: whooshd.control.v1`. Whoosh'd supplies stable error codes and bounded retry metadata; unsupported versions receive HTTP 400, and omitting the header retains the legacy-compatible path. A streaming failure after visible output uses a canonical SSE error event, not a fabricated successful `[DONE]`.

Bounded upstream `X-Request-ID` and local `X-Whoosh-Request-ID` are distinct; cancellation uses the local ID. Runtime provenance (`whooshd.runtime.v1`) identifies the execution path through inventory and successful responses, with a header for streaming. Target-scoped qualification attestations are additive; provenance alone does not prove a runtime is ready.

See the [API reference](docs/api-reference.md), [control-plane v1 contract](docs/control-plane-v1.md), and [request contract](docs/request-contract.md).

### Codexify

For an installation using an OpenAI-style base URL, the repository's [example environment](examples/env.codexify) uses:

```bash
LLM_PROVIDER=local
LOCAL_BASE_URL=http://127.0.0.1:8000/v1
LOCAL_CHAT_MODEL=stub-model
LOCAL_API_KEY=local
```

For a real model use its exact advertised ID. Match the base URL convention to the installed Codexify client: older integration documentation uses the server root, whereas the example and live rehearsal use the `/v1` base. A client in a container or another process namespace needs a reachable broker address; loopback is not automatically shared across containers.

See [Codexify integration](docs/codexify-integration.md) and [live rehearsal](docs/codexify-live-rehearsal.md). The stub/provider compatibility tests and historical live rehearsals are scoped evidence, not a guarantee for every deployment.

## ThreadWake

ThreadWake is a **runtime optimization and observation system, not AI memory**.

It analyzes stable prompt prefixes, scores reuse candidates, enforces scope policy, and exposes bounded metadata for observation. Its snapshot policy and materialization interfaces are infrastructure for evaluating future backend capabilities.

Enable observation deliberately:

```bash
export WHOOSHD_THREADWAKE_ENABLED=true
export WHOOSHD_THREADWAKE_MODE=observe
```

After restarting the broker, inspect `/health/threadwake` and `/runtime/threadwake/analysis`. Candidate telemetry and metadata hits are not evidence of reused KV tensors. Production KV reuse is not enabled; durable KV snapshots and production restore are deferred. A backend's own native prefix reuse can operate independently of ThreadWake, as observed in CWC-012.

See [ThreadWake documentation](docs/threadwake/README.md) and [configuration](docs/threadwake/configuration.md).

## Benchmark and validate your own deployment

The HTTP benchmark and calibration harnesses measure latency, TTFT, completion/overload counts, aggregate and per-request throughput, terminal streaming integrity, host paging, and lifecycle cleanup. Upstream prefill and cached-token measurements require a compatible upstream probe. Queue latency is unavailable when the broker lacks the necessary running-transition timestamp. Missing measurements are reported as unavailable, not zero.

Start with the [benchmarking guide](docs/benchmarking.md) and [benchmark profiles](docs/benchmark-profiles.md).

On `main`, an example calibration against a running broker is:

```bash
python -m whooshd.bench.runtime_calibration \
  --base-url http://127.0.0.1:8000 \
  --model YOUR_ADVERTISED_MODEL_ID --bands 1 2 --requests 8 \
  --output runtime-calibration.json --markdown runtime-calibration.md
```

Use a deliberately isolated or approved target and choose bands within its operating envelope. This sends inference traffic; it does not change the lane limits. To collect upstream counters, configure the optional upstream URL and model arguments. The [calibration runbook](docs/ops/whooshd-runtime-calibration.md) covers on-host and launchd operation.

Use `python -m whooshd.bench.capacity_bench --help` for the separate profile-generation tool. Bind capacity evidence to the actual model, runtime, machine class, and physical memory when measured. Record the checkpoint, hardware, runtime and commands, warm/cold state, concurrency, and failure criteria.

See the [throughput control plane report](docs/reports/throughput-control-plane.md) and [validation index](docs/validation-index.md); dated packets and later amendments govern their specific claims.

## Limitations and deployment boundaries

| Area | Current boundary |
|---|---|
| Continuous / token-step batching | Research and guarded experiments; no production MLX shared-decode claim |
| Guarded adapter batching | Experimental, explicitly gated, off by default |
| Production ThreadWake KV reuse / durable snapshots | Not enabled / deferred |
| Embeddings | No implemented endpoint |
| Tool / function calling | Some request fields can pass through; no general tool-calling or tool-execution capability claim |
| Multi-node routing | Not implemented; demand-conditional |
| Production authentication and authorization | Not implemented; local-first deployment posture |

Keep the broker and upstreams on loopback by default. Do not expose inference or lifecycle control endpoints to an untrusted network or treat a placeholder client API key as server authentication. The logging safety contract covers Whoosh'd-owned records, not historical logs, platform logs, or external collectors.

A registered launchd service is not sufficient proof of listener containment, readiness, generation success, or restart stability. Follow the [local runtime guide](docs/ops/whooshd-launchd-local-runtime.md) and [logging safety contract](docs/security/whooshd-logging-safety.md).

## Documentation

- [Documentation index](docs/README.md)
- [Operator guide](docs/operator-guide.md) · [Developer guide](docs/developer-guide.md)
- [Architecture](docs/architecture.md) · [API reference](docs/api-reference.md)
- [Model registry](docs/model-registry.md) · [Runtime validation](docs/manual-runtime-validation.md)
- [Capacity controller](docs/capacity-controller.md) · [Runtime calibration](docs/ops/whooshd-runtime-calibration.md)
- [ThreadWake](docs/threadwake/README.md) · [Cave Thunder batching decision](docs/token-step-cave-thunder-decision.md)
- [Validation index](docs/validation-index.md) · [Claim ledger](docs/release-notes/whooshd-queue-batching-docs-claim-ledger.md)
- [Changelog](CHANGELOG.md) · [Published releases](https://github.com/Resonant-Jones/whooshd/releases)

Whoosh'd is designed around a simple principle: own the inference boundary, measure what the hardware can actually do, and keep the application independent of the engine performing the work.
