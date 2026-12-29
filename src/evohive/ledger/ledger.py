"""Append-only hash-chained JSONL ledger with signed Merkle checkpoints."""

from __future__ import annotations

import base64
import json
import os
import re
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from evohive.common.storage import Storage
from evohive.common.util import (
    canonical_json,
    file_lock,
    sha256_bytes,
    sha256_json,
    sha256_text,
    utcnow_iso,
    write_private,
)

ZERO_HASH = "0" * 64
_SAFE_RUN = re.compile(r"^[A-Za-z0-9_.-]+$")


class LedgerError(RuntimeError):
    pass


def merkle_root(hashes: list[str]) -> str:
    """Binary Merkle root over hex event hashes (odd node promoted by duplication)."""
    if not hashes:
        return ZERO_HASH
    level = list(hashes)
    while len(level) > 1:
        if len(level) % 2 == 1:
            level.append(level[-1])
        level = [sha256_text(level[i] + level[i + 1]) for i in range(0, len(level), 2)]
    return level[0]


def load_or_create_key(path: Path, create: bool = True) -> Ed25519PrivateKey:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        data = path.read_bytes()
        try:
            key = serialization.load_pem_private_key(data, password=None)
            if isinstance(key, Ed25519PrivateKey):
                return key
        except ValueError:
            # Raw 32-byte seed convenience for tests.
            if len(data.strip()) in (32, 44, 64):
                raw = data.strip()
                if len(raw) == 44:
                    raw = base64.b64decode(raw)
                if len(raw) == 32:
                    return Ed25519PrivateKey.from_private_bytes(raw)
            raise
        raise LedgerError(f"{path} is not an Ed25519 private key")
    if not create:
        raise LedgerError(f"missing key {path}")
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    write_private(path, pem)
    return key


def public_key_b64(key: Ed25519PrivateKey) -> str:
    raw = key.public_key().public_bytes(encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw)
    return base64.b64encode(raw).decode("ascii")


def key_id(key: Ed25519PrivateKey) -> str:
    raw = key.public_key().public_bytes(encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw)
    return sha256_bytes(raw)[:16]


class Ledger:
    def __init__(self, storage: Storage, checkpoint_every: int = 500):
        self.storage = storage
        self.checkpoint_every = checkpoint_every
        self.key_path = storage.keys_dir / "ledger_ed25519.pem"
        self.key = load_or_create_key(self.key_path)
        self.key_id = key_id(self.key)

    # ------------------------------------------------------------------ paths
    def events_path(self, run_id: str) -> Path:
        if not _SAFE_RUN.match(run_id or ""):
            raise LedgerError(f"invalid run id for ledger: {run_id!r}")
        return self.storage.ledger_dir / f"{run_id}.jsonl"

    def _checkpoints_raw(self) -> list[str]:
        if not self.storage.checkpoint_path.is_file():
            return []
        return [ln for ln in self.storage.checkpoint_path.read_text(encoding="utf-8").splitlines() if ln.strip()]

    # ---------------------------------------------------------------- writing
    def append(
        self,
        run_id: str,
        kind: str,
        payload: dict[str, Any],
        actor: dict[str, Any] | None = None,
        task_id: str | None = None,
        checkpoint_every: int | None = None,
    ) -> dict[str, Any]:
        payload_json = canonical_json(payload)
        return self.append_raw(
            run_id=run_id,
            kind=kind,
            payload_json=payload_json,
            actor_json=canonical_json(
                {
                    "worker_id": (actor or {}).get("worker_id"),
                    "token_id": (actor or {}).get("token_id"),
                    "role": (actor or {}).get("role"),
                }
            ),
            task_id=task_id,
            payload_sha256=sha256_text(payload_json),
            checkpoint_every=checkpoint_every,
        )

    def append_raw(
        self,
        run_id: str,
        kind: str,
        payload_json: str,
        actor_json: str,
        task_id: str | None = None,
        payload_sha256: str | None = None,
        checkpoint_every: int | None = None,
    ) -> dict[str, Any]:
        path = self.events_path(run_id)
        with file_lock(path):
            lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
            last: dict[str, Any] | None = None
            ended_before = False
            for line in reversed(lines):
                if line.strip():
                    try:
                        parsed_line = json.loads(line)
                    except json.JSONDecodeError as exc:
                        raise LedgerError(f"refusing to append to corrupt ledger {path}: {exc}") from exc
                    if last is None:
                        last = parsed_line
                    if parsed_line.get("kind") == "run.ended":
                        ended_before = True
                        break
            seq = int(last["seq"]) + 1 if last else 1
            prev_hash = last["hash"] if last else ZERO_HASH
            payload = json.loads(payload_json)
            payload_canon = canonical_json(payload)
            payload_sha = sha256_text(payload_canon)
            if payload_sha256 and payload_sha256 != payload_sha:
                raise LedgerError("payload_sha256 mismatch while appending event")
            actor = json.loads(actor_json) if actor_json else {}
            ts = utcnow_iso()
            body = {
                "seq": seq,
                "run_id": run_id,
                "kind": kind,
                "ts": ts,
                "actor": actor,
                "task_id": task_id,
                "payload": payload,
                "payload_sha256": payload_sha,
                "prev_hash": prev_hash,
            }
            event_hash = sha256_text(prev_hash + canonical_json(body))
            envelope = dict(body)
            envelope["hash"] = event_hash
            raw = canonical_json(envelope)
            with open(path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(raw + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            self._index_event(envelope, raw)
            every = checkpoint_every if checkpoint_every is not None else self.checkpoint_every
            # run.ended and post-run worker lifecycle events always get a checkpoint so
            # the final signed root covers the last line of the ledger.
            if (
                kind in ("run.ended", "run.stopped", "worker.retired", "worker.failed")
                or ended_before
                or (every and seq % every == 0)
            ):
                self._write_checkpoint_locked(run_id)
            return envelope

    def _index_event(self, envelope: dict[str, Any], raw: str) -> None:
        try:
            with self.storage.tx() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO events(run_id, seq, kind, ts, actor_json, payload_json, prev_hash, hash, raw_json) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        envelope["run_id"],
                        envelope["seq"],
                        envelope["kind"],
                        envelope["ts"],
                        canonical_json(envelope.get("actor") or {}),
                        canonical_json(envelope.get("payload") or {}),
                        envelope["prev_hash"],
                        envelope["hash"],
                        raw,
                    ),
                )
        except Exception:
            # The JSONL file is the source of truth; the index can be rebuilt.
            pass

    # ------------------------------------------------------------ checkpoints
    def checkpoint(self, run_id: str, force: bool = False) -> dict[str, Any] | None:
        path = self.events_path(run_id)
        with file_lock(path):
            return self._write_checkpoint_locked(run_id, force=force)

    def _write_checkpoint_locked(self, run_id: str, force: bool = False) -> dict[str, Any] | None:
        raw_lines = self._checkpoints_raw()
        parsed: list[dict[str, Any]] = []
        for line in raw_lines:
            try:
                cp = json.loads(line)
            except json.JSONDecodeError as exc:
                raise LedgerError("checkpoint file is corrupt; refusing to extend it") from exc
            parsed.append(cp)
        mine = [cp for cp in parsed if cp.get("run_id") == run_id]
        events = self.read_events(run_id)
        if not events:
            return None
        last_seq = int(events[-1]["seq"])
        if mine:
            prev = mine[-1]
            from_seq = int(prev["to_seq"]) + 1
            prev_hash = sha256_json({k: v for k, v in prev.items() if k != "signature"})
        else:
            from_seq = 1
            prev_hash = ZERO_HASH
        if from_seq > last_seq and not force:
            return None
        if from_seq > last_seq and force:
            # Nothing new to checkpoint; return the existing final checkpoint.
            return mine[-1] if mine else None
        hashes = [e["hash"] for e in events if from_seq <= int(e["seq"]) <= last_seq]
        body = {
            "run_id": run_id,
            "from_seq": from_seq,
            "to_seq": last_seq,
            "event_count": len(hashes),
            "merkle_root": merkle_root(hashes),
            "prev_checkpoint_hash": prev_hash,
            "key_id": self.key_id,
            "ts": utcnow_iso(),
        }
        sig = self.key.sign(canonical_json(body).encode("utf-8")).hex()
        cp = dict(body)
        cp["signature"] = sig
        line = canonical_json(cp)
        with open(self.storage.checkpoint_path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return cp

    # ---------------------------------------------------------------- reading
    def read_events(self, run_id: str, strict: bool = False) -> list[dict[str, Any]]:
        path = self.events_path(run_id)
        if not path.is_file():
            return []
        out: list[dict[str, Any]] = []
        for idx, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError as exc:
                if strict:
                    raise LedgerError(f"invalid JSON at line {idx}: {exc}") from exc
        return out

    def read_checkpoints(self, run_id: str | None = None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for idx, line in enumerate(self._checkpoints_raw(), start=1):
            try:
                cp = json.loads(line)
            except json.JSONDecodeError:
                cp = {"_corrupt": True, "_line": idx}
            if run_id is None or cp.get("run_id") == run_id:
                out.append(cp)
        return out

    def events_after(self, run_id: str, after_seq: int = 0, limit: int = 500) -> list[dict[str, Any]]:
        return [e for e in self.read_events(run_id) if int(e.get("seq", 0)) > after_seq][:limit]

    # ------------------------------------------------------------- verification
    def verify(self, run_id: str) -> dict[str, Any]:
        """Recompute the hash chain and every signed Merkle checkpoint."""
        path = self.events_path(run_id)
        result: dict[str, Any] = {
            "ok": False,
            "run_id": run_id,
            "events": 0,
            "checkpoints": 0,
            "first_divergence": None,
            "errors": [],
        }
        if not path.is_file():
            result["first_divergence"] = {"seq": 1, "reason": "ledger file missing"}
            result["errors"].append("ledger file missing")
            return result
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        events: list[dict[str, Any]] = []
        expected_seq = 1
        prev_hash = ZERO_HASH

        def divergence(seq: int, reason: str) -> dict[str, Any]:
            result["first_divergence"] = {"seq": seq, "reason": reason}
            result["errors"].append(f"seq {seq}: {reason}")
            result["events"] = len(events)
            return result

        for line_no, line in enumerate(lines, start=1):
            if not line.strip():
                return divergence(expected_seq, f"blank line at line {line_no}")
            try:
                ev = json.loads(line)
            except json.JSONDecodeError as exc:
                return divergence(expected_seq, f"invalid JSON at line {line_no}: {exc.msg}")
            if not isinstance(ev, dict):
                return divergence(expected_seq, f"line {line_no} is not an event object")
            seq = ev.get("seq")
            if seq != expected_seq:
                return divergence(expected_seq, f"sequence gap/reorder: expected seq {expected_seq}, got {seq!r}")
            if ev.get("run_id") != run_id:
                return divergence(seq, f"run_id mismatch: {ev.get('run_id')!r}")
            if ev.get("prev_hash") != prev_hash:
                return divergence(seq, "prev_hash does not match previous event hash")
            body = {k: v for k, v in ev.items() if k != "hash"}
            if "payload" not in body or "payload_sha256" not in body:
                return divergence(seq, "missing payload or payload_sha256")
            if sha256_text(canonical_json(body["payload"])) != body["payload_sha256"]:
                return divergence(seq, "payload_sha256 mismatch (payload was modified)")
            recomputed = sha256_text(prev_hash + canonical_json(body))
            if ev.get("hash") != recomputed:
                return divergence(seq, "event hash mismatch (event was modified)")
            events.append(ev)
            prev_hash = ev["hash"]
            expected_seq += 1

        result["events"] = len(events)
        if not events:
            return divergence(1, "ledger is empty")

        # Checkpoints for this run, in file order, verifying continuity, roots and signatures.
        try:
            raw_cps = self._checkpoints_raw()
        except OSError as exc:
            return divergence(len(events), f"cannot read checkpoints: {exc}")
        expected_from = 1
        prev_cp_hash = ZERO_HASH
        cp_count = 0
        covered_upto = 0
        for cp_idx, line in enumerate(raw_cps, start=1):
            try:
                cp = json.loads(line)
            except json.JSONDecodeError:
                result["first_divergence"] = {"seq": covered_upto + 1, "reason": f"corrupt checkpoint line {cp_idx}"}
                result["errors"].append(result["first_divergence"]["reason"])
                return result
            if cp.get("run_id") != run_id:
                continue
            cp_count += 1
            sig_hex = cp.get("signature")
            if not sig_hex:
                return divergence(covered_upto + 1, "checkpoint missing signature")
            body = {k: v for k, v in cp.items() if k != "signature"}
            try:
                self.key.public_key().verify(bytes.fromhex(sig_hex), canonical_json(body).encode("utf-8"))
            except (InvalidSignature, ValueError):
                return divergence(covered_upto + 1, "checkpoint signature invalid")
            if cp.get("prev_checkpoint_hash") != prev_cp_hash:
                return divergence(
                    covered_upto + 1, "checkpoint prev_checkpoint_hash mismatch (checkpoint deleted or reordered)"
                )
            if cp.get("key_id") not in (None, self.key_id):
                return divergence(covered_upto + 1, "checkpoint signed by unknown key")
            frm, to = cp.get("from_seq"), cp.get("to_seq")
            if not isinstance(frm, int) or not isinstance(to, int) or frm != expected_from or to < frm:
                return divergence(
                    covered_upto + 1, f"checkpoint range invalid or gap: from_seq={frm}, expected {expected_from}"
                )
            if to > len(events):
                return divergence(
                    len(events), f"checkpoint covers seq {to} but ledger only has {len(events)} events (truncated)"
                )
            hashes = [e["hash"] for e in events[frm - 1 : to]]
            if cp.get("event_count") is not None and cp.get("event_count") != len(hashes):
                return divergence(frm, "checkpoint event_count mismatch")
            root = merkle_root(hashes)
            if cp.get("merkle_root") != root:
                return divergence(frm, "checkpoint Merkle root mismatch")
            prev_cp_hash = sha256_json(body)
            expected_from = to + 1
            covered_upto = to
        result["checkpoints"] = cp_count

        ended = any(e.get("kind") == "run.ended" for e in events)
        if ended and covered_upto != len(events):
            if cp_count == 0:
                return divergence(len(events), "run has ended but no signed final checkpoint exists")
            return divergence(
                covered_upto + 1, "final checkpoint does not cover the final ledger events (checkpoint truncated)"
            )
        result["covered_events"] = covered_upto
        result["final_merkle_root"] = merkle_root([e["hash"] for e in events])
        result["last_event_hash"] = events[-1]["hash"]
        result["ok"] = True
        return result

    def checkpoint_root(self, run_id: str) -> str | None:
        cps = [c for c in self.read_checkpoints(run_id) if not c.get("_corrupt")]
        if not cps:
            return None
        return cps[-1].get("merkle_root")
