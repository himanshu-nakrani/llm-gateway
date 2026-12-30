import pytest

from gateway.contracts import DataClass, effective_data_class
from gateway.security import AuthenticationError, bearer_token, constant_time_equal, hash_gateway_key


def test_client_hint_can_only_raise_data_class() -> None:
    assert effective_data_class(DataClass.CUSTOMER, DataClass.PUBLIC) == DataClass.CUSTOMER
    assert effective_data_class(DataClass.PUBLIC, DataClass.REGULATED) == DataClass.REGULATED
    assert effective_data_class(DataClass.REGULATED, None) == DataClass.REGULATED


def test_bearer_token_is_required() -> None:
    with pytest.raises(AuthenticationError):
        bearer_token(None)
    with pytest.raises(AuthenticationError):
        bearer_token("Basic abc")
    assert bearer_token("Bearer abc") == "abc"


def test_gateway_keys_are_hashed_and_compared_in_constant_time() -> None:
    key = "dev-generate-key-0123456789abcdef0123456789abcdef"
    digest = hash_gateway_key(key)
    assert digest != key
    assert len(digest) == 64
    assert constant_time_equal(digest, hash_gateway_key(key))
    assert not constant_time_equal(digest, "0" * 64)
    with pytest.raises(AuthenticationError):
        hash_gateway_key("short")
