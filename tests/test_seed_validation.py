from typing import Any

import pytest

from gateway.models import GatewayKey
from gateway.security import AuthenticationError, hash_gateway_key
from gateway.services import seed as seed_module


VALID_GENERATE_KEY = "test-generate-key-0123456789abcdef0123456789abcdef"
VALID_ADMIN_KEY = "test-admin-key-0123456789abcdef0123456789abcdef"


class RecordingSession:
    def __init__(self) -> None:
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> None:
        self.statements.append(statement)


class RecordingSessionFactory:
    def __init__(self) -> None:
        self.session = RecordingSession()
        self.entered = False
        self.exited = False

    def begin(self) -> "RecordingSessionFactory":
        return self

    async def __aenter__(self) -> RecordingSession:
        self.entered = True
        return self.session

    async def __aexit__(self, *args: Any) -> None:
        self.exited = True


def reject_session_factory(bind: Any) -> Any:
    raise AssertionError("session factory must not be opened for invalid credentials")


@pytest.mark.parametrize("variable", ["GATEWAY_GENERATE_KEY", "GATEWAY_ADMIN_KEY"])
@pytest.mark.parametrize("value", ["", "short", "x" * 31])
async def test_invalid_seed_credentials_are_rejected_before_opening_a_transaction(
    monkeypatch: pytest.MonkeyPatch, variable: str, value: str
) -> None:
    credentials = {
        "GATEWAY_GENERATE_KEY": VALID_GENERATE_KEY,
        "GATEWAY_ADMIN_KEY": VALID_ADMIN_KEY,
        variable: value,
    }
    for name, credential in credentials.items():
        monkeypatch.setenv(name, credential)
    monkeypatch.setattr(seed_module, "session_factory_for", reject_session_factory)

    with pytest.raises(AuthenticationError, match=variable):
        await seed_module.seed_database(object())  # type: ignore[arg-type]


async def test_equal_seed_credentials_are_rejected_before_opening_a_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GATEWAY_GENERATE_KEY", VALID_GENERATE_KEY)
    monkeypatch.setenv("GATEWAY_ADMIN_KEY", VALID_GENERATE_KEY)
    monkeypatch.setattr(seed_module, "session_factory_for", reject_session_factory)

    with pytest.raises(ValueError, match="must be distinct"):
        await seed_module.seed_database(object())  # type: ignore[arg-type]


async def test_valid_seed_credentials_persist_authentication_hashes_not_plaintext(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GATEWAY_GENERATE_KEY", VALID_GENERATE_KEY)
    monkeypatch.setenv("GATEWAY_ADMIN_KEY", VALID_ADMIN_KEY)
    sessions = RecordingSessionFactory()

    await seed_module.seed_database(sessions)  # type: ignore[arg-type]

    assert sessions.entered and sessions.exited
    key_statements = [
        statement
        for statement in sessions.session.statements
        if statement.table.name == GatewayKey.__tablename__
    ]
    assert len(key_statements) == 2
    rows = {
        (params := statement.compile().params)["id"]: params
        for statement in key_statements
    }
    for key_id, plaintext in (
        (seed_module.GENERATE_KEY_ID, VALID_GENERATE_KEY),
        (seed_module.ADMIN_KEY_ID, VALID_ADMIN_KEY),
    ):
        persisted_hash = rows[key_id]["key_hash"]
        assert persisted_hash == hash_gateway_key(plaintext)
        assert persisted_hash != plaintext
        assert plaintext not in repr(rows[key_id])
