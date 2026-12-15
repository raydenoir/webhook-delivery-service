from datetime import timedelta

RETRY_DELAYS = (10, 30)


def next_delay(
    attempt: int, error_kind: str | None, http_status: int | None = None
) -> timedelta | None:
    """Attempts start at one. None means this result is final."""
    if not 1 <= attempt <= len(RETRY_DELAYS):
        return None
    transient = error_kind in {"timeout", "network_error", "lease_expired"}
    if error_kind == "http_error" and http_status is not None:
        transient = http_status in (408, 429) or 500 <= http_status < 600
    return timedelta(seconds=RETRY_DELAYS[attempt - 1]) if transient else None
