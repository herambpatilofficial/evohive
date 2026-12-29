"""Lineage/provenance DAG construction for candidates."""

from __future__ import annotations

import json
import re
from typing import Any

from evohive.common.storage import Storage


def _json(value: Any, default: Any = None) -> Any:
    if value is None:
        return default
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except Exception:
        return default


def build_lineage(storage: Storage, candidate_id: str) -> dict[str, Any]:
    """Return the complete ancestry DAG for a candidate, enriched from ledger events."""
    root = storage.query_one("SELECT * FROM candidates WHERE id=?", (candidate_id,))
    if not root:
        raise KeyError(f"candidate {candidate_id} not found")
    run_id = root["run_id"]
    events = storage.ledger.read_events(run_id)
    events_by_kind: dict[str, list[dict[str, Any]]] = {}
    for ev in events:
        events_by_kind.setdefault(ev.get("kind", ""), []).append(ev)

    nodes: dict[str, dict[str, Any]] = {}
    edges: set[tuple[str, str]] = set()
    expanding: set[str] = set()
    missing: list[str] = []

    def build(cid: str) -> dict[str, Any] | None:
        row = storage.query_one("SELECT * FROM candidates WHERE id=?", (cid,))
        if not row:
            missing.append(cid)
            return None
        if cid in nodes:
            return nodes[cid]
        if cid in expanding:
            return {"candidate_id": cid, "cycle_detected": True}
        expanding.add(cid)
        parent_ids = _json(row["parent_ids"], []) or []
        model_call_ids = set(_json(row["model_call_ids"], []) or [])
        context_refs = _json(row["context_refs"], {}) or {}
        taint_sources = _json(row["taint_sources"], []) or []
        ev = storage.query_one("SELECT * FROM evaluations WHERE candidate_id=?", (cid,))
        evaluation = None
        if ev:
            evaluation = {
                "evaluation_id": ev["id"],
                "correct": bool(ev["correct"]),
                "fitness": ev["fitness"],
                "metrics": _json(ev["metrics_json"], {}),
                "error": ev["error"],
                "evaluator_sha256": ev["evaluator_sha256"],
                "seed": ev["seed"],
                "duration_ms": ev["duration_ms"],
                "eval_key": ev["eval_key"],
                "cache_hit": bool(ev["cache_hit"]),
                "eval_worker_id": ev["eval_worker_id"],
                "sandbox_logs_sha256": ev["sandbox_logs_sha256"],
                "sandbox_mode": ev["sandbox_mode"],
                "failure_class": ev["failure_class"],
            }
        ver = storage.query_one("SELECT * FROM verifications WHERE candidate_id=?", (cid,))
        verification = None
        if ver:
            verification = {
                "verification_id": ver["id"],
                "verdict": ver["verdict"],
                "verifier_worker_id": ver["verifier_worker_id"],
                "eval_worker_id": ver["eval_worker_id"],
                "self_verified": bool(ver["self_verified"]),
                "mismatch_reason": ver["mismatch_reason"],
                "reproduced": _json(ver["reproduced_json"], {}),
                "nonce": ver["nonce"],
                "eval_key": ver["eval_key"],
                "checklist_notes": ver["checklist_notes"],
            }
        archive = storage.query_one("SELECT * FROM archive WHERE candidate_id=?", (cid,))
        proposed_events = [
            e
            for e in events_by_kind.get("candidate.proposed", [])
            if (e.get("payload") or {}).get("candidate_id") == cid
        ]
        model_calls = [
            e for e in events_by_kind.get("model.call", []) if (e.get("payload") or {}).get("call_id") in model_call_ids
        ]
        selections = [
            e for e in events_by_kind.get("selection.made", []) if (e.get("payload") or {}).get("candidate_id") == cid
        ]
        policy_events = [
            e for e in events_by_kind.get("policy.decision", []) if (e.get("payload") or {}).get("candidate_id") == cid
        ]
        memory_events = [
            e for e in events_by_kind.get("memory.posted", []) if (e.get("payload") or {}).get("candidate_id") == cid
        ]

        knowledge_ids = list(context_refs.get("knowledge_ids") or [])
        memory_ids = list(context_refs.get("memory_ids") or [])
        elite_ids = list(context_refs.get("elite_ids") or [])
        knowledge = []
        for kid in knowledge_ids:
            k = storage.query_one(
                "SELECT id, kind, title, body, source, taint, author FROM knowledge WHERE id=?", (kid,)
            )
            if k:
                knowledge.append(k)
        memories = []
        for mid in memory_ids:
            m = storage.query_one(
                "SELECT id, candidate_id, kind, title, body, failure_class, taint, author FROM memory WHERE id=?",
                (mid,),
            )
            if m:
                memories.append(m)
        elite_refs = []
        for eid in elite_ids:
            c = storage.query_one("SELECT id, generation, program_sha256, status FROM candidates WHERE id=?", (eid,))
            if c:
                elite_refs.append(c)

        parents: list[dict[str, Any]] = []
        for pid in parent_ids:
            edges.add((pid, cid))
            p = build(pid)
            if p is not None:
                parents.append(p)
        expanding.discard(cid)
        node = {
            "candidate_id": cid,
            "run_id": row["run_id"],
            "generation": row["generation"],
            "status": row["status"],
            "is_seed": row["generation"] == 0 and row["author_worker"] == "task-pack",
            "program_sha256": row["program_sha256"],
            "normalized_ast_sha": row["normalized_ast_sha"],
            "author_worker": row["author_worker"],
            "role": row["role"],
            "model": row["model"],
            "prompt_sha256": row["prompt_sha256"],
            "mutation_note": row["mutation_note"],
            "tokens_spent": row["tokens_spent"],
            "model_call_ids": sorted(model_call_ids),
            "taint_sources": taint_sources,
            "prompt": {"sha256": row["prompt_sha256"]},
            "model_calls": model_calls,
            "context": {
                "knowledge_refs": knowledge_ids,
                "memory_refs": memory_ids,
                "elite_refs": elite_ids,
                "knowledge": knowledge,
                "memory": memories,
                "elites": elite_refs,
            },
            "evaluation": evaluation,
            "verification": verification,
            "selections": selections,
            "archive": archive,
            "policy_events": policy_events,
            "memory_events": memory_events,
            "proposed_event": proposed_events[0] if proposed_events else None,
            "parent_ids": parent_ids,
            "parents": parents,
        }
        nodes[cid] = node
        return node

    tree = build(candidate_id)
    graph_nodes = [
        {
            "id": n["candidate_id"],
            "generation": n["generation"],
            "status": n["status"],
            "author_worker": n["author_worker"],
            "model": n["model"],
            "fitness": (n.get("evaluation") or {}).get("fitness"),
            "is_seed": n["is_seed"],
        }
        for n in nodes.values()
    ]
    seeds = [n["candidate_id"] for n in nodes.values() if n["is_seed"]]
    root_node = tree or {}
    return {
        "candidate_id": candidate_id,
        "run_id": run_id,
        **(root_node if root_node else {}),
        "parents": root_node.get("parents", []),
        "graph": {"nodes": graph_nodes, "edges": [{"from": a, "to": b} for a, b in sorted(edges)]},
        "seed_ancestors": seeds,
        "lineage_complete": len(missing) == 0 and len(seeds) > 0,
        "missing_parents": missing,
        "verified": bool(root_node.get("verification") and root_node["verification"].get("verdict") == "pass"),
        "elite": bool(root_node.get("archive")),
    }


def lineage_tree(lineage: dict[str, Any]) -> str:
    lines: list[str] = []

    def walk(node: dict[str, Any], depth: int = 0) -> None:
        ev = node.get("evaluation") or {}
        ver = node.get("verification") or {}
        fit = ev.get("fitness")
        fit_s = f"{fit:.6g}" if isinstance(fit, (int, float)) else "n/a"
        prefix = "  " * depth + ("- " if depth else "")
        lines.append(
            f"{prefix}{node.get('candidate_id')} gen={node.get('generation')} status={node.get('status')} "
            f"fitness={fit_s} verified={ver.get('verdict', 'none')} author={node.get('author_worker')} model={node.get('model')}"
        )
        for p in node.get("parents") or []:
            walk(p, depth + 1)

    walk(lineage)
    graph = lineage.get("graph") or {}
    lines.append("")
    lines.append(
        f"nodes={len(graph.get('nodes', []))} edges={len(graph.get('edges', []))} lineage_complete={lineage.get('lineage_complete')}"
    )
    return "\n".join(lines)


def lineage_mermaid(lineage: dict[str, Any]) -> str:
    graph = lineage.get("graph") or {}
    nodes = graph.get("nodes") or []
    edges = graph.get("edges") or []

    def safe_id(x: str) -> str:
        return "c_" + re.sub(r"[^A-Za-z0-9_]", "_", x)

    lines = ["graph TD"]
    for n in nodes:
        label = f"{n['id']} gen={n['generation']} {n['status']}"
        if n.get("fitness") is not None:
            label += f" fit={float(n['fitness']):.4g}"
        lines.append(f'  {safe_id(n["id"])}["{label}"]')
    for e in edges:
        lines.append(f"  {safe_id(e['from'])} --> {safe_id(e['to'])}")
    return "\n".join(lines) + "\n"
