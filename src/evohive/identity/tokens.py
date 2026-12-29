"""Ed25519-signed capability tokens (JWT-like, compact serialization)."""

from __future__ import annotations

import base64
import fnmatch
import json
import time
import uuid
from typing import Any

from cryptography.exceptions import InvalidSignature

from evohive.common.storage import Storage
from evohive.common.util import write_private
from evohive.ledger.ledger import load_or_create_key

BOARD_SCOPES = [
    "board:state",
    "board:claim",
    "board:candidate:propose",
    "board:evaluation:post",
    "board:verdict:post",
    "board:select",
    "board:knowledge:read",
    "board:knowledge:write",
    "board:memory:read",
    "board:memory:write",
    "board:heartbeat",
]
MODEL_ROLES = ["mutator", "recombiner", "strategist", "summarizer"]
STATIC_SCOPES = set(
    BOARD_SCOPES
    + ["eval:run", "workspace:blob:read", "workspace:blob:write", "admin", "ledger:read"]
    + [f"model:call:{r}" for r in MODEL_ROLES]
)
WORKER_SCOPES = BOARD_SCOPES + ["eval:run", "workspace:blob:read", "workspace:blob:write"]


def worker_scopes(model_role: str) -> list[str]:
    return sorted(WORKER_SCOPES + [f"model:call:{model_role}"])


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


class AuthError(Exception):
    def __init__(self, status_code: int, reason: str, claims: dict[str, Any] | None = None):
        super().__init__(reason)
        self.status_code = status_code
        self.reason = reason
        self.claims = claims or {}


class TokenManager:
    def __init__(self, storage: Storage):
        self.storage = storage
        self.key_path = storage.keys_dir / "identity_ed25519.pem"
        self.key = load_or_create_key(self.key_path)
        self.public_key = self.key.public_key()

    # ------------------------------------------------------------------ issue
    def issue(
        self,
        run_id: str,
        worker_id: str | None,
        role: str,
        scopes: list[str],
        ttl_s: int | float = 900,
        token_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        for scope in scopes:
            if scope not in STATIC_SCOPES and not fnmatch.fnmatch(scope, "model:call:*"):
                raise ValueError(f"unknown scope: {scope}")
        iat = float(now if now is not None else time.time())
        exp = iat + float(ttl_s)
        jti = token_id or uuid.uuid4().hex
        header = {"alg": "EdDSA", "typ": "JWT"}
        payload = {
            "token_id": jti,
            "run_id": run_id,
            "worker_id": worker_id,
            "role": role,
            "scopes": list(dict.fromkeys(scopes)),
            "iat": iat,
            "exp": exp,
            "jti": jti,
        }
        signing_input = f"{_b64e(json.dumps(header, separators=(',', ':')).encode())}.{_b64e(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode())}"
        sig = self.key.sign(signing_input.encode("ascii"))
        token = f"{signing_input}.{_b64e(sig)}"
        return {"token": token, "token_id": jti, "expires_at": exp, "claims": payload}

    def issue_admin(self, ttl_s: float = 10 * 365 * 24 * 3600) -> dict[str, Any]:
        return self.issue(run_id="*", worker_id="admin", role="admin", scopes=["admin"], ttl_s=ttl_s)

    # ----------------------------------------------------------------- verify
    @staticmethod
    def decode_unverified(token: str) -> dict[str, Any]:
        try:
            parts = token.split(".")
            if len(parts) != 3:
                return {}
            payload = json.loads(_b64d(parts[1]))
            return payload if isinstance(payload, dict) else {}
        except Exception:
            return {}

    def verify(
        self,
        token: str,
        required_scope: str | None = None,
        run_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        if not token or not isinstance(token, str):
            raise AuthError(401, "missing_token")
        parts = token.split(".")
        if len(parts) != 3:
            raise AuthError(401, "malformed_token")
        signing_input = f"{parts[0]}.{parts[1]}"
        try:
            sig = _b64d(parts[2])
            self.public_key.verify(sig, signing_input.encode("ascii"))
            header = json.loads(_b64d(parts[0]))
            claims = json.loads(_b64d(parts[1]))
        except (InvalidSignature, ValueError, json.JSONDecodeError):
            raise AuthError(401, "bad_signature") from None
        if header.get("alg") != "EdDSA" or not isinstance(claims, dict):
            raise AuthError(401, "bad_header")
        required_fields = {"token_id", "run_id", "role", "scopes", "iat", "exp", "jti"}
        if not required_fields.issubset(claims):
            raise AuthError(401, "missing_claims", claims)
        current = float(now if now is not None else time.time())
        if current >= float(claims["exp"]):
            raise AuthError(401, "token_expired", claims)
        row = self.storage.query_one("SELECT jti FROM revoked_tokens WHERE jti=?", (claims["jti"],))
        if row:
            raise AuthError(401, "token_revoked", claims)
        scope = required_scope
        if scope is not None:
            token_scopes = set(claims.get("scopes", []))
            allowed = scope in token_scopes or "admin" in token_scopes
            if not allowed and isinstance(scope, str) and scope.endswith(":*"):
                prefix = scope[:-1]
                allowed = any(str(s).startswith(prefix) for s in claims.get("scopes", []))
            if not allowed:
                raise AuthError(403, "insufficient_scope", claims)
        if run_id is not None and claims.get("run_id") not in ("*", run_id):
            raise AuthError(403, "run_scope_mismatch", claims)
        return claims

    # --------------------------------------------------------------- revocation
    def revoke(self, jti: str, expires_at: float | None = None) -> None:
        exp = float(expires_at if expires_at is not None else time.time() + 86400)
        with self.storage.tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO revoked_tokens(jti, revoked_at, expires_at) VALUES (?,?,?)",
                (jti, time.time(), exp),
            )

    # ------------------------------------------------------------------ admin
    @property
    def admin_token_path(self):
        return self.storage.home / "admin.token"

    def ensure_admin_token(self) -> str:
        path = self.admin_token_path
        if path.is_file():
            token = path.read_text(encoding="utf-8").strip()
            try:
                claims = self.verify(token, required_scope="admin")
                if claims.get("run_id") == "*" and claims.get("role") == "admin":
                    return token
            except AuthError:
                pass
        issued = self.issue_admin()
        write_private(path, issued["token"].encode("utf-8"))
        return issued["token"]
