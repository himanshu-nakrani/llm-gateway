"""Authentication primitives and server-resolved request identity."""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from typing import Protocol

from gateway.contracts import DataClass


class AuthenticationError(Exception):
    pass


class AuthorizationError(Exception):
    pass


@dataclass(frozen=True)
class AuthContext:
    tenant_id: str
    key_id: str
    scopes: frozenset[str]
    access_scope: str = "default"
    data_class: DataClass = DataClass.CUSTOMER
    quota_per_minute: int = 60
    logging_enabled: bool = False

    def require(self, scope: str) -> None:
        if scope not in self.scopes:
            raise AuthorizationError(f"{scope} scope required")


class Authenticator(Protocol):
    async def authenticate(self, authorization: str | None) -> AuthContext: ...


def bearer_token(authorization: str | None) -> str:
    if not authorization:
        raise AuthenticationError("missing bearer token")
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        raise AuthenticationError("invalid authorization header")
    return value.strip()


def hash_gateway_key(key: str) -> str:
    """Hash high-entropy gateway keys for at-rest lookup.

    Gateway keys are generated with at least 256 bits of entropy; this is not
    intended for human passwords.  Deployments can rotate keys by inserting a
    new hash and retiring the old row.
    """

    if len(key) < 32:
        raise AuthenticationError("gateway key must contain at least 32 characters")
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def constant_time_equal(left: str, right: str) -> bool:
    return hmac.compare_digest(left, right)
