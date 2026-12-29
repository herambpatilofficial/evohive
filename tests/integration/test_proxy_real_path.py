"""Proxy upstream path tests with a local fake OpenAI-compatible server (no real model required)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from evohive.common.config import build_run_config
from evohive.ledger.ledger import Ledger
from evohive.runtime import LocalStack


class _FakeOpenAI(BaseHTTPRequestHandler):
    calls: list[dict] = []
    fail_first: int = 1

    def log_message(self, *args):  # noqa: D401 - silence test server
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        type(self).calls.append({"path": self.path, "body": body, "auth": self.headers.get("Authorization")})
        if len(type(self).calls) <= type(self).fail_first:
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":"temporary overload"}')
            return
        content = '```python\n"""Fake model candidate."""\n\n\ndef evaluate_instance(instance, seed):\n    return float(sum(instance[\'values\']))\n```\n\nMUTATION_NOTE: fake upstream response\n'
        payload = {
            "id": "chatcmpl-fake-1",
            "object": "chat.completion",
            "created": 123,
            "model": body.get("model"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 80, "total_tokens": 130},
        }
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture
def fake_openai():
    _FakeOpenAI.calls = []
    _FakeOpenAI.fail_first = 1
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeOpenAI)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/v1", _FakeOpenAI
    server.shutdown()
    server.server_close()


def _real_like_config(endpoint_url: str):
    overrides = {
        "run": {"task": "tiny", "team": 2},
        "budget": {"tokens": 50000, "evals": 4, "time_seconds": 60},
        "models": {
            "endpoints": {"fake": {"base_url": endpoint_url, "model": "fake-model", "type": "openai"}},
            "roles": {
                "mutator": {"endpoint": "fake", "model": "fake-model", "temperature": 0.5, "max_tokens": 300},
                "recombiner": {"endpoint": "fake", "model": "fake-model", "temperature": 0.5, "max_tokens": 300},
                "strategist": {"endpoint": "fake", "model": "fake-model", "temperature": 0.2, "max_tokens": 200},
                "summarizer": {"endpoint": "fake", "model": "fake-model", "temperature": 0.2, "max_tokens": 200},
            },
        },
    }
    return build_run_config(None, None, overrides=overrides)


def test_proxy_retries_5xx_logs_each_attempt_and_meters_usage(tmp_path: Path, tasks_dir: Path, fake_openai):
    url, handler = fake_openai
    cfg = _real_like_config(url)
    with LocalStack(tmp_path / "home", tasks_dir, sandbox_mode="local") as stack:
        run_id = stack.create_run(cfg)["run_id"]
        token = stack.issue_worker_token(run_id, "w-real-path", "mutator", "mutator")["token"]
        resp = httpx.post(
            stack.urls["proxy"] + "/v1/chat/completions",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "role": "mutator",
                "model": "mutator",
                "messages": [{"role": "user", "content": "propose a candidate"}],
            },
            timeout=30.0,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["evohive"]["mock"] is False and data["evohive"]["call_id"].startswith("mc-")
        assert "fake upstream response" in data["choices"][0]["message"]["content"]
        assert data["usage"] == {"prompt_tokens": 50, "completion_tokens": 80, "total_tokens": 130}
        # The fake upstream saw the 5xx attempt and then the successful retry with the same upstream payload.
        assert len(handler.calls) == 2 and handler.fail_first == 1
        assert handler.calls[0]["path"] == "/v1/chat/completions"
        assert "role" not in handler.calls[1]["body"] and handler.calls[1]["body"]["model"] == "fake-model"
        assert handler.calls[1]["body"]["max_tokens"] == 300
        # Usage metered once; reservation fully released.
        run = stack.storage.query_one("SELECT tokens_used, tokens_reserved FROM runs WHERE run_id=?", (run_id,))
        assert run["tokens_used"] == 130 and run["tokens_reserved"] == 0
        events = stack.storage.ledger.read_events(run_id)
        calls = [e["payload"] for e in events if e["kind"] == "model.call"]
        assert len(calls) == 2
        failed, ok = calls
        assert (
            failed["success"] is False
            and failed["attempt"] == 1
            and failed["failure_class"] == "model_error"
            and failed["will_retry"] is True
        )
        assert failed["upstream_status"] == 503 and failed["total_tokens"] == 0 and failed["call_id"] == ok["call_id"]
        assert (
            ok["success"] is True
            and ok["attempt"] == 2
            and ok["total_tokens"] == 130
            and ok["prompt_tokens"] == 50
            and ok["completion_tokens"] == 80
        )
        assert (
            ok["role"] == "mutator" and ok["endpoint"] == "fake" and ok["model"] == "fake-model" and ok["mock"] is False
        )
        assert ok["remaining_budget"] == 50000 - 130
        assert len(ok["request_sha256"]) == 64 and len(ok["response_sha256"]) == 64
        assert Ledger(stack.storage).verify(run_id)["ok"] is True
        _ = handler


def test_proxy_upstream_failure_retries_twice_and_releases_reservation(tmp_path: Path, tasks_dir: Path, fake_openai):
    _url, _handler = fake_openai
    cfg = _real_like_config(_url)
    # Point at an unroutable local port to exercise the transport-failure path deterministically.
    cfg.models.endpoints["fake"].base_url = "http://127.0.0.1:9/v1"
    with LocalStack(tmp_path / "home2", tasks_dir, sandbox_mode="local") as stack:
        run_id = stack.create_run(cfg)["run_id"]
        token = stack.issue_worker_token(run_id, "w-real-fail", "mutator", "mutator")["token"]
        resp = httpx.post(
            stack.urls["proxy"] + "/v1/chat/completions",
            headers={"Authorization": f"Bearer {token}"},
            json={"role": "mutator", "model": "mutator", "messages": [{"role": "user", "content": "x"}]},
            timeout=30.0,
        )
        assert resp.status_code == 502
        assert resp.json()["error"]["type"] == "model_error"
        run = stack.storage.query_one("SELECT tokens_used, tokens_reserved FROM runs WHERE run_id=?", (run_id,))
        assert run["tokens_used"] == 0 and run["tokens_reserved"] == 0
        calls = [e["payload"] for e in stack.storage.ledger.read_events(run_id) if e["kind"] == "model.call"]
        assert len(calls) == 3  # initial + 2 retries, each logged
        assert [c["attempt"] for c in calls] == [1, 2, 3]
        assert all(c["success"] is False and c["failure_class"] == "model_error" for c in calls)
        assert calls[0]["will_retry"] is True and calls[1]["will_retry"] is True and calls[2]["will_retry"] is False
        assert Ledger(stack.storage).verify(run_id)["ok"] is True
