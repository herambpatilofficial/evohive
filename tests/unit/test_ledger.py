"""Ledger hash-chain, Merkle checkpoint and tamper detection tests."""

from __future__ import annotations

import json
import shutil
import threading

from evohive.common.storage import Storage
from evohive.common.util import canonical_json, sha256_text
from evohive.ledger.ledger import ZERO_HASH, Ledger, merkle_root


def _build_ledger(tmp_path, events: int = 11):
    storage = Storage(tmp_path / "home")
    ledger = Ledger(storage, checkpoint_every=5)
    run_id = "r-test0001"
    for i in range(1, events + 1):
        ledger.append(
            run_id,
            "candidate.proposed",
            {"n": i, "candidate_id": f"c-{i}"},
            actor={"worker_id": "w0", "role": "mutator"},
        )
    ledger.append(run_id, "run.ended", {"status": "completed", "stop_reason": "evals_budget"})
    return storage, ledger, run_id


def _copy(storage: Storage, tmp_path, name: str) -> Storage:
    root = tmp_path / name
    shutil.copytree(storage.home, root)
    return Storage(root)


def test_chain_and_checkpoints_verify(tmp_path):
    storage, ledger, run_id = _build_ledger(tmp_path)
    events = ledger.read_events(run_id)
    assert len(events) == 12
    assert [e["seq"] for e in events] == list(range(1, 13))
    assert events[0]["prev_hash"] == ZERO_HASH
    first = events[0]
    body = {k: v for k, v in first.items() if k != "hash"}
    assert first["hash"] == sha256_text(first["prev_hash"] + canonical_json(body))
    assert events[1]["prev_hash"] == first["hash"]
    for a, b in zip(events, events[1:], strict=False):
        assert b["prev_hash"] == a["hash"]
    assert all(e["payload_sha256"] == sha256_text(canonical_json(e["payload"])) for e in events)
    cps = ledger.read_checkpoints(run_id)
    assert [(c["from_seq"], c["to_seq"]) for c in cps] == [(1, 5), (6, 10), (11, 12)]
    assert cps[0]["prev_checkpoint_hash"] == ZERO_HASH
    assert cps[1]["prev_checkpoint_hash"] == sha256_text(
        canonical_json({k: v for k, v in cps[0].items() if k != "signature"})
    )
    assert cps[0]["merkle_root"] == merkle_root([e["hash"] for e in events[:5]])
    result = ledger.verify(run_id)
    assert result["ok"] is True
    assert result["events"] == 12 and result["checkpoints"] == 3
    assert result["covered_events"] == 12
    assert result["final_merkle_root"] == merkle_root([e["hash"] for e in events])
    assert result["first_divergence"] is None


def test_post_run_events_are_checkpointed(tmp_path):
    storage, ledger, run_id = _build_ledger(tmp_path)
    ledger.append(run_id, "worker.retired", {"worker_id": "w0"})
    ledger.append(run_id, "knowledge.posted", {"id": "k-late", "taint": "trusted"})
    result = ledger.verify(run_id)
    assert result["ok"] is True, result
    cps = ledger.read_checkpoints(run_id)
    assert cps[-1]["to_seq"] == len(ledger.read_events(run_id)) == 14


def test_edit_one_byte_fails_at_first_bad_seq(tmp_path):
    storage, ledger, run_id = _build_ledger(tmp_path)
    clone = _copy(storage, tmp_path, "tampered-edit")
    path = clone.ledger_dir / f"{run_id}.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines()
    lines[2] = lines[2].replace('"n":3', '"n":9')  # same length edit in seq 3
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    result = Ledger(clone).verify(run_id)
    assert result["ok"] is False
    assert result["first_divergence"]["seq"] == 3
    assert "payload_sha256" in result["first_divergence"]["reason"]


def test_delete_event_fails_with_sequence_gap(tmp_path):
    storage, ledger, run_id = _build_ledger(tmp_path)
    clone = _copy(storage, tmp_path, "tampered-delete")
    path = clone.ledger_dir / f"{run_id}.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines()
    del lines[4]  # seq 5
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    result = Ledger(clone).verify(run_id)
    assert result["ok"] is False
    assert result["first_divergence"]["seq"] == 5


def test_reorder_events_detected(tmp_path):
    storage, ledger, run_id = _build_ledger(tmp_path)
    clone = _copy(storage, tmp_path, "tampered-reorder")
    path = clone.ledger_dir / f"{run_id}.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines()
    lines[1], lines[2] = lines[2], lines[1]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    result = Ledger(clone).verify(run_id)
    assert result["ok"] is False
    assert result["first_divergence"]["seq"] == 2


def test_truncate_last_lines_detected(tmp_path):
    storage, ledger, run_id = _build_ledger(tmp_path)
    clone = _copy(storage, tmp_path, "tampered-truncate")
    path = clone.ledger_dir / f"{run_id}.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines()
    path.write_text("\n".join(lines[:-2]) + "\n", encoding="utf-8")
    result = Ledger(clone).verify(run_id)
    assert result["ok"] is False
    assert (
        "checkpoint covers" in result["first_divergence"]["reason"]
        or "truncated" in result["first_divergence"]["reason"]
    )


def test_edit_checkpoint_merkle_root_or_signature_detected(tmp_path):
    storage, ledger, run_id = _build_ledger(tmp_path)
    for name in ("merkle", "signature"):
        clone = _copy(storage, tmp_path, f"tampered-cp-{name}")
        cp_path = clone.checkpoint_path
        cps = [json.loads(line) for line in cp_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        mine = [c for c in cps if c["run_id"] == run_id]
        target = mine[0]
        if name == "merkle":
            target["merkle_root"] = ("0" if target["merkle_root"][0] != "0" else "1") + target["merkle_root"][1:]
        else:
            target["signature"] = ("0" if target["signature"][0] != "0" else "1") + target["signature"][1:]
        cp_path.write_text("\n".join(json.dumps(c, sort_keys=True) for c in cps) + "\n", encoding="utf-8")
        result = Ledger(clone).verify(run_id)
        assert result["ok"] is False
        assert result["first_divergence"] is not None
        assert result["checkpoints"] == 0 or "signature" in result["first_divergence"]["reason"]


def test_delete_final_checkpoint_detected(tmp_path):
    storage, ledger, run_id = _build_ledger(tmp_path)
    clone = _copy(storage, tmp_path, "tampered-cp-delete")
    cp_path = clone.checkpoint_path
    cps = [json.loads(line) for line in cp_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    mine_idx = [i for i, c in enumerate(cps) if c["run_id"] == run_id]
    del cps[mine_idx[-1]]
    cp_path.write_text("\n".join(json.dumps(c, sort_keys=True) for c in cps) + "\n", encoding="utf-8")
    result = Ledger(clone).verify(run_id)
    assert result["ok"] is False
    assert "final checkpoint" in result["first_divergence"]["reason"]


def test_restore_makes_verification_pass_again(tmp_path):
    storage, ledger, run_id = _build_ledger(tmp_path)
    path = storage.ledger_dir / f"{run_id}.jsonl"
    original = path.read_bytes()
    path.write_bytes(original.replace(b'"n":6', b'"n":7'))
    assert ledger.verify(run_id)["ok"] is False
    path.write_bytes(original)
    assert ledger.verify(run_id)["ok"] is True


def test_concurrent_appends_keep_sequence_and_chain(tmp_path):
    storage = Storage(tmp_path / "home")
    ledger = Ledger(storage, checkpoint_every=1000)
    run_id = "r-concurrent"
    errors: list[Exception] = []

    def worker(idx: int):
        try:
            for j in range(4):
                ledger.append(run_id, "work.claimed", {"worker": idx, "j": j})
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    events = ledger.read_events(run_id)
    assert [e["seq"] for e in events] == list(range(1, 21))
    assert len({e["hash"] for e in events}) == 20
    assert ledger.verify(run_id)["ok"] is True


def test_merkle_root_known_and_empty():
    assert merkle_root([]) == ZERO_HASH
    a, b, c = sha256_text("a"), sha256_text("b"), sha256_text("c")
    assert merkle_root([a]) == a
    assert merkle_root([a, b]) == sha256_text(a + b)
    assert merkle_root([a, b, c]) == sha256_text(sha256_text(a + b) + sha256_text(c + c))
