from datetime import timedelta

import pytest

from app.retry import next_delay


@pytest.mark.parametrize(
    "error,status",
    [
        ("timeout", None),
        ("network_error", None),
        ("lease_expired", None),
        ("http_error", 408),
        ("http_error", 429),
        ("http_error", 500),
        ("http_error", 599),
    ],
)
def test_retry_schedule_is_bounded(error, status):
    assert [next_delay(n, error, status) for n in range(4)] == [
        None,
        timedelta(seconds=10),
        timedelta(seconds=30),
        None,
    ]


@pytest.mark.parametrize(
    "error,status",
    [
        (None, 204),
        ("configuration_error", None),
        ("http_error", 400),
        ("http_error", 403),
        ("http_error", 600),
    ],
)
def test_terminal_outcomes_have_no_delay(error, status):
    assert next_delay(1, error, status) is None
