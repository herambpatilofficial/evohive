"""Model proxy core: role routing, conservative token reservation, retries and model.call logging."""

from __future__ import annotations

import json
import math
import os
import time
import uuid
from typing import Any

import httpx

from evohive.common.config import RunConfig, run_config_from_snapshot
from evohive.common.http_auth import log_denial
from evohive.common.storage import Storage
from evohive.common.util import canonical_json, sha256_json, sha256_text

from .mock import MockProvider


class ProxyError(Exception):
    def __init__(self, status_code: int, error_type: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type
        self.message = message


class ProxyService:
    def __init__(self, storage: Storage):
        self.storage = storage
        self.mock = MockProvider()

    # ------------------------------------------------------------------ helpers
    def _run(self, run_id: str) -> dict[str, Any]:
        run = self.storage.query_one("SELECT * FROM runs WHERE run_id=?", (run_id,))
        if not run:
            raise ProxyError(404, "run_not_found", f"run {run_id} not found")
        return run

    def _actor(self, claims: dict[str, Any]) -> dict[str, Any]:
        return {"worker_id": claims.get("worker_id"), "token_id": claims.get("token_id"), "role": claims.get("role")}

    def _append_model_call(self, run_id: str, actor: dict[str, Any], payload: dict[str, Any]) -> None:
        try:
            # Flush pending board events first so the ledger reflects causal order.
            self.storage.flush_outbox()
            self.storage.ledger.append(run_id, "model.call", payload, actor=actor, task_id="proxy")
        except Exception:
            pass

    def _reserve(self, run_id: str, call_id: str, reservation: int, cfg: RunConfig, actor: dict[str, Any]) -> None:
        denied = False
        run_status = None
        with self.storage.tx() as conn:
            run = dict(conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone())
            run_status = run["status"]
            budget = cfg.budget.tokens
            if run["status"] != "running":
                denied = False
            elif (
                run["tokens_exhausted"] or int(run["tokens_used"]) + int(run["tokens_reserved"]) + reservation > budget
            ):
                if not run["tokens_exhausted"]:
                    conn.execute("UPDATE runs SET tokens_exhausted=1 WHERE run_id=?", (run_id,))
                    self.storage.enqueue_event(
                        conn,
                        run_id,
                        "budget.exhausted",
                        {
                            "resource": "tokens",
                            "limit": budget,
                            "tokens_used": run["tokens_used"],
                            "tokens_reserved": run["tokens_reserved"],
                            "requested_reservation": reservation,
                            "remaining_budget": max(0, budget - int(run["tokens_used"]) - int(run["tokens_reserved"])),
                            "reason": "proxy_hard_stop_before_call",
                            "call_id": call_id,
                        },
                        actor=actor,
                    )
                denied = True
            else:
                new_reserved = int(run["tokens_reserved"]) + reservation
                conn.execute(
                    "INSERT INTO model_reservations(call_id, run_id, reserved, created_at) VALUES (?,?,?,?)",
                    (call_id, run_id, reservation, time.time()),
                )
                conn.execute("UPDATE runs SET tokens_reserved=? WHERE run_id=?", (new_reserved, run_id))
        if denied:
            self.storage.flush_outbox()
            raise ProxyError(
                429, "budget_exhausted", "token budget exhausted; request rejected before any upstream call"
            )
        if run_status != "running":
            raise ProxyError(409, "run_not_running", f"run status is {run_status}")

    def _reconcile(
        self, run_id: str, call_id: str, reservation: int, actual_total: int, actor: dict[str, Any]
    ) -> dict[str, Any]:
        overshoot = actual_total > reservation
        with self.storage.tx() as conn:
            run = dict(conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone())
            cfg = json.loads(run["config_json"])
            budget = int(cfg["budget"]["tokens"])
            res_row = conn.execute("SELECT reserved FROM model_reservations WHERE call_id=?", (call_id,)).fetchone()
            # If the stale-reservation reaper already released this call's reservation, do not subtract
            # it again (that would eat into other in-flight calls' reservations).
            reserved_now = int(res_row["reserved"]) if res_row else 0
            conn.execute("DELETE FROM model_reservations WHERE call_id=?", (call_id,))
            new_reserved = max(0, int(run["tokens_reserved"]) - reserved_now)
            new_used = int(run["tokens_used"]) + max(0, int(actual_total))
            conn.execute(
                "UPDATE runs SET tokens_reserved=?, tokens_used=? WHERE run_id=?", (new_reserved, new_used, run_id)
            )
            remaining = budget - new_used - new_reserved
            if overshoot:
                self.storage.enqueue_event(
                    conn,
                    run_id,
                    "budget.updated",
                    {
                        "resource": "tokens",
                        "tokens_used": new_used,
                        "tokens_reserved": new_reserved,
                        "remaining_budget": remaining,
                        "call_id": call_id,
                        "overshoot": True,
                        "reservation": reservation,
                        "actual_tokens": actual_total,
                        "failure_class": "budget_overshoot" if new_used > budget else None,
                        "reason": "upstream_usage_exceeded_reservation",
                    },
                    actor=actor,
                )
            else:
                self.storage.enqueue_event(
                    conn,
                    run_id,
                    "budget.updated",
                    {
                        "resource": "tokens",
                        "tokens_used": new_used,
                        "tokens_reserved": new_reserved,
                        "remaining_budget": remaining,
                        "call_id": call_id,
                        "reservation": reservation,
                        "actual_tokens": actual_total,
                        "reason": "model_call_reconciled",
                    },
                    actor=actor,
                )
        self.storage.flush_outbox()
        return {"remaining_budget": remaining, "tokens_used": new_used, "overshoot": overshoot}

    # --------------------------------------------------------------------- chat
    def chat(self, claims: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        run_id = str(claims.get("run_id") or "")
        if run_id == "*" or not run_id:
            raise ProxyError(400, "run_context_required", "model calls must be made with a run-scoped worker token")
        run = self._run(run_id)
        if run["status"] != "running":
            raise ProxyError(409, "run_not_running", f"run status is {run['status']}")
        cfg: RunConfig = run_config_from_snapshot(json.loads(run["config_json"]))
        role = str(body.get("role") or body.get("model") or "").strip()
        if role not in cfg.models.roles:
            log_denial(self.storage, run_id, claims, "model.call", f"model:call:{role or '?'}", "unknown_role", 400)
            raise ProxyError(
                400, "unknown_role", f"role {role!r} is not configured; known roles: {sorted(cfg.models.roles)}"
            )
        scope = f"model:call:{role}"
        if scope not in claims.get("scopes", []) and "admin" not in claims.get("scopes", []):
            log_denial(self.storage, run_id, claims, "model.call", scope, "insufficient_scope", 403)
            raise ProxyError(403, "insufficient_scope", f"token lacks scope {scope}")
        role_cfg = cfg.models.roles[role]
        endpoint = cfg.models.endpoints.get(role_cfg.endpoint)
        if not endpoint:
            raise ProxyError(500, "endpoint_not_configured", f"endpoint {role_cfg.endpoint!r} missing for role {role}")
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            raise ProxyError(422, "invalid_messages", "messages must be a non-empty list")
        upstream_model = role_cfg.model or endpoint.model
        try:
            requested_max = int(body.get("max_tokens") or role_cfg.max_tokens)
        except (TypeError, ValueError):
            requested_max = role_cfg.max_tokens
        max_tokens = max(1, min(requested_max, int(role_cfg.max_tokens)))
        try:
            temperature = float(body.get("temperature", role_cfg.temperature))
        except (TypeError, ValueError):
            temperature = role_cfg.temperature
        temperature = max(0.0, min(2.0, temperature))
        evohive_meta = body.get("evohive") if isinstance(body.get("evohive"), dict) else {}
        task = str(evohive_meta.get("task") or run["task"])
        variation = evohive_meta.get("variation")
        call_id = f"mc-{uuid.uuid4().hex[:12]}"
        prompt_bytes = len(canonical_json(messages).encode("utf-8"))
        # Conservative reservation: byte-level prompt upper bound (every byte-level BPE token spans
        # at least one UTF-8 byte) + completion cap + framing margin.
        reservation = prompt_bytes + max_tokens + 64
        actor = self._actor(claims)
        self._reserve(run_id, call_id, reservation, cfg, actor)
        request_sha = sha256_json(
            {"messages": messages, "model": upstream_model, "temperature": temperature, "max_tokens": max_tokens}
        )
        start = time.perf_counter()
        response: dict[str, Any] | None = None
        usage_source = "upstream"
        success_attempt = 1
        attempts = 3
        try:
            if endpoint.type == "mock" or os.environ.get("EVOHIVE_MOCK_MODEL") == "1":
                mock_resp = self.mock.complete(task, role, messages, variation=variation, model=upstream_model)
                response = mock_resp
                usage_source = "mock"
            else:
                response, usage_source, success_attempt = self._call_upstream_with_retries(
                    run_id,
                    call_id,
                    role,
                    role_cfg,
                    endpoint,
                    upstream_model,
                    messages,
                    temperature,
                    max_tokens,
                    body,
                    reservation,
                    request_sha,
                    actor,
                    attempts,
                )
        except ProxyError:
            self._reconcile(run_id, call_id, reservation, 0, actor)
            raise
        except Exception as exc:
            self._reconcile(run_id, call_id, reservation, 0, actor)
            self._append_model_call(
                run_id,
                actor,
                {
                    "call_id": call_id,
                    "role": role,
                    "endpoint": role_cfg.endpoint,
                    "model": upstream_model,
                    "attempt": attempts,
                    "success": False,
                    "latency_ms": None,
                    "request_sha256": request_sha,
                    "response_sha256": None,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                    "reservation": reservation,
                    "failure_class": "model_error",
                    "error_class": type(exc).__name__,
                    "error": str(exc)[:500],
                },
            )
            raise ProxyError(502, "model_error", f"upstream model call failed: {type(exc).__name__}") from None
        assert response is not None
        usage = response.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        total_tokens = int(usage.get("total_tokens") or (prompt_tokens + completion_tokens))
        if total_tokens <= 0:
            content = self._content_of(response)
            prompt_tokens = max(1, math.ceil(prompt_bytes / 4))
            completion_tokens = max(1, math.ceil(len(content.encode("utf-8")) / 4))
            total_tokens = prompt_tokens + completion_tokens
            usage_source = "estimate"
        rec = self._reconcile(run_id, call_id, reservation, total_tokens, actor)
        is_mock = bool(
            endpoint.type == "mock" or os.environ.get("EVOHIVE_MOCK_MODEL") == "1" or response.get("evohive_mock")
        )
        # Log the successful call once, after reconciliation, with final usage and remaining budget.
        self._append_model_call(
            run_id,
            actor,
            {
                "call_id": call_id,
                "role": role,
                "endpoint": role_cfg.endpoint,
                "model": upstream_model,
                "attempt": success_attempt,
                "success": True,
                "latency_ms": round((time.perf_counter() - start) * 1000.0, 3),
                "request_sha256": request_sha,
                "response_sha256": sha256_json(response),
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
                "reservation": reservation,
                "usage_source": "mock" if is_mock else usage_source,
                "mock": is_mock,
                "remaining_budget": rec["remaining_budget"],
                "overshoot": rec["overshoot"],
                "failure_class": None,
            },
        )
        return {
            "id": response.get("id") or f"chatcmpl-{call_id}",
            "object": "chat.completion",
            "created": response.get("created") or int(time.time()),
            "model": response.get("model") or upstream_model,
            "choices": response.get("choices")
            or [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": self._content_of(response)},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
            },
            "evohive": {
                "call_id": call_id,
                "role": role,
                "endpoint": role_cfg.endpoint,
                "model": upstream_model,
                "mock": bool(
                    endpoint.type == "mock"
                    or os.environ.get("EVOHIVE_MOCK_MODEL") == "1"
                    or response.get("evohive_mock")
                ),
                "latency_ms": round((time.perf_counter() - start) * 1000.0, 3),
                "remaining_budget": rec["remaining_budget"],
                "usage_source": usage_source,
            },
        }

    def _content_of(self, response: dict[str, Any]) -> str:
        try:
            choices = response.get("choices") or []
            content = choices[0]["message"].get("content")
            if isinstance(content, list):
                return "".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
            return str(content or "")
        except Exception:
            return ""

    def _call_upstream_with_retries(
        self,
        run_id: str,
        call_id: str,
        role: str,
        role_cfg: Any,
        endpoint: Any,
        upstream_model: str,
        messages: list[dict[str, Any]],
        temperature: float,
        max_tokens: int,
        body: dict[str, Any],
        reservation: int,
        request_sha: str,
        actor: dict[str, Any],
        attempts: int,
    ) -> tuple[dict[str, Any], str, int]:
        url = endpoint.base_url.rstrip("/") + "/chat/completions"
        headers = {"Content-Type": "application/json"}
        if endpoint.api_key_env:
            key = os.environ.get(endpoint.api_key_env)
            if key:
                headers["Authorization"] = f"Bearer {key}"
        payload: dict[str, Any] = {
            "model": upstream_model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        if body.get("response_format") is not None:
            payload["response_format"] = body["response_format"]
        last_error = "unknown"
        for attempt in range(1, attempts + 1):
            t0 = time.perf_counter()
            status_code: int | None = None
            resp_text = ""
            try:
                with httpx.Client(timeout=httpx.Timeout(120.0, connect=10.0)) as client:
                    resp = client.post(url, json=payload, headers=headers)
                status_code = resp.status_code
                resp_text = resp.text
                if 200 <= resp.status_code < 300:
                    data = resp.json()
                    if not isinstance(data, dict) or not data.get("choices"):
                        raise ValueError("upstream response has no choices")
                    return data, "upstream", attempt
                last_error = f"http_{resp.status_code}"
                if 400 <= resp.status_code < 500:
                    self._append_model_call(
                        run_id,
                        actor,
                        {
                            "call_id": call_id,
                            "role": role,
                            "endpoint": role_cfg.endpoint,
                            "model": upstream_model,
                            "attempt": attempt,
                            "success": False,
                            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                            "request_sha256": request_sha,
                            "response_sha256": sha256_text(resp_text[:4000]),
                            "prompt_tokens": 0,
                            "completion_tokens": 0,
                            "total_tokens": 0,
                            "reservation": reservation,
                            "upstream_status": status_code,
                            "failure_class": "model_error",
                            "error_class": f"upstream_http_{resp.status_code}",
                            "will_retry": False,
                        },
                    )
                    raise ProxyError(
                        502, "model_error", f"upstream returned HTTP {resp.status_code}: {resp_text[:200]}"
                    )
            except ProxyError:
                raise
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {str(exc)[:120]}"
            will_retry = attempt < attempts
            self._append_model_call(
                run_id,
                actor,
                {
                    "call_id": call_id,
                    "role": role,
                    "endpoint": role_cfg.endpoint,
                    "model": upstream_model,
                    "attempt": attempt,
                    "success": False,
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                    "request_sha256": request_sha,
                    "response_sha256": sha256_text(resp_text[:4000]) if resp_text else None,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                    "reservation": reservation,
                    "upstream_status": status_code,
                    "failure_class": "model_error",
                    "error_class": last_error,
                    "will_retry": will_retry,
                },
            )
            if will_retry:
                time.sleep(0.25 * attempt)
        raise ProxyError(502, "model_error", f"upstream model call failed after {attempts} attempts: {last_error}")

    def models(self, claims: dict[str, Any]) -> dict[str, Any]:
        run_id = str(claims.get("run_id") or "")
        run = self._run(run_id) if run_id and run_id != "*" else None
        data = []
        if run:
            cfg = run_config_from_snapshot(json.loads(run["config_json"]))
            for role, rc in cfg.models.roles.items():
                data.append(
                    {
                        "id": role,
                        "object": "model",
                        "created": int(run["created_at"]),
                        "owned_by": rc.endpoint,
                        "upstream_model": rc.model,
                    }
                )
        return {"object": "list", "data": data}
