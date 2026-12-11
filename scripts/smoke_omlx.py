"""Exercise the dedicated local oMLX lane through Whoosh'd."""

from __future__ import annotations

import argparse
import json
import time
from urllib.parse import urlsplit

import httpx


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--broker", default="http://127.0.0.1:8000")
    parser.add_argument("--model", required=True)
    parser.add_argument("--exercise-lifecycle", action="store_true",
                        help="Warm and unload a dedicated instance; do not use on a shared server.")
    args = parser.parse_args()
    url = urlsplit(args.broker)
    if (url.scheme != "http" or url.hostname not in {"127.0.0.1", "::1", "localhost"}
            or url.username or url.password or url.path not in {"", "/"}
            or url.query or url.fragment):
        parser.error("broker must be a loopback HTTP origin")
    broker = args.broker.rstrip("/")
    model = args.model
    receipts = {}

    with httpx.Client(timeout=180, trust_env=False) as client:
        def get(path):
            response = client.get(broker + path)
            response.raise_for_status()
            return response.json()

        def post(path, payload=None):
            response = client.post(broker + path, json=payload)
            response.raise_for_status()
            return response.json()

        inventory = get("/v1/models")
        assert model in [m["id"] for m in inventory["data"]], "Model missing from registry"
        receipts["discovered"] = True
        health = get("/health/runtime")["runtimes"]["omlx"]
        assert health["state"] in {"runtime_available", "ready"}, health
        if args.exercise_lifecycle:
            warmup = post("/runtime/model/warmup")
            assert warmup["adapter_results"]["omlx"] == "ready", warmup["adapter_results"]
            assert get("/health/runtime")["runtimes"]["omlx"]["state"] == "ready"
            receipts["warmup"] = "ready"

        payload = {
            "model": model,
            "messages": [{"role": "user", "content": "Reply with exactly the single word ready."}],
            "max_tokens": 24,
            "temperature": 0,
            "stream": False,
        }
        response = post("/v1/chat/completions", payload)
        assert response["model"] == model
        assert response["runtime_provenance"]["runtime_kind"] == "omlx"
        assert response["choices"][0]["message"]["content"].strip()
        receipts["chat"] = response["choices"][0]["message"]["content"]

        frames, done, ttft = [], False, None
        start = time.monotonic()
        with client.stream("POST", broker + "/v1/chat/completions",
                           json=dict(payload, stream=True)) as stream:
            stream.raise_for_status()
            provenance = json.loads(stream.headers["X-Whooshd-Runtime-Provenance"])
            assert provenance["runtime_kind"] == "omlx"
            assert provenance["resolved_model_id"] == model
            for line in stream.iter_lines():
                if line == "data: [DONE]":
                    done = True
                elif line.startswith("data: "):
                    frame = json.loads(line[6:])
                    assert "error" not in frame, frame
                    frames.append(frame)
                    if ttft is None and any(choice.get("delta", {}).get("content")
                                            for choice in frame.get("choices", [])):
                        ttft = round((time.monotonic() - start) * 1000, 1)
        text = "".join(choice.get("delta", {}).get("content") or ""
                       for frame in frames for choice in frame.get("choices", []))
        assert text.strip() and done
        receipts["stream"] = {"text": text, "frames": len(frames), "done": done, "ttft_ms": ttft}

        generated = post("/v1/generate", {
            "model_id": model, "prompt": "Reply with the word ready.",
            "max_tokens": 24, "temperature": 0,
        })
        assert generated["text"].strip()
        assert generated["model_id"] == model
        assert generated["runtime"]["adapter"] == "omlx"
        receipts["generate"] = generated["text"]
        bad = client.post(broker + "/v1/chat/completions",
                          json=dict(payload, model="whooshd-unknown-omlx-smoke-target"))
        assert bad.status_code == 404, bad.status_code
        receipts["unknown_model_status"] = bad.status_code

        if args.exercise_lifecycle:
            post("/runtime/model/unload")
            assert get("/health/runtime")["runtimes"]["omlx"]["state"] == "runtime_available"
            receipts["unload"] = "confirmed"

    print(json.dumps({"result": "PASS", "model": model, **receipts}, indent=2))


if __name__ == "__main__":
    main()
