"""Identity proofs and token hashing. Shared by the hub and the shim."""

import hashlib
import hmac
import re
import secrets

_PROOF_RE = re.compile(r"[0-9a-f]{64}")
MIN_SECRET_CHARS = 32


def compute_proof(secret: str, group: str, name: str) -> str:
    """hex(HMAC_SHA256(key=BUS_SECRET, msg=f"{group}\\n{name}"))."""
    return hmac.new(secret.encode(), f"{group}\n{name}".encode(), hashlib.sha256).hexdigest()


def is_well_formed_proof(proof: str) -> bool:
    return _PROOF_RE.fullmatch(proof) is not None


def sha256_hex(value: str) -> str:
    """How the hub stores proofs and session tokens: never the value itself."""
    return hashlib.sha256(value.encode()).hexdigest()


def new_session_token() -> str:
    return secrets.token_urlsafe(32)


def new_secret() -> str:
    return secrets.token_urlsafe(32)
