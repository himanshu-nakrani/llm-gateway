from datetime import datetime, timedelta, timezone

from gateway.services.privacy import expired, redact_text


def test_common_secret_shapes_are_redacted() -> None:
    assert redact_text("Bearer abcdef123456") == "Bearer [redacted]"
    assert redact_text("api_key=abcdef123456") == "api_key=[redacted]"
    assert redact_text("sk_abcdefgh123456") == "[redacted]"
    assert redact_text("ordinary answer") == "ordinary answer"


def test_expiration_handles_naive_and_aware_datetimes() -> None:
    now = datetime.now(timezone.utc)
    assert expired(now - timedelta(seconds=1), now)
    assert not expired(now + timedelta(seconds=1), now)
    assert expired((now - timedelta(seconds=1)).replace(tzinfo=None), now)
    assert not expired(None, now)
