import argparse
import hashlib
import hmac
import json
import logging
from dataclasses import dataclass, field
from datetime import timedelta
from uuid import UUID, uuid4

import httpx2 as httpx
from billiard.exceptions import SoftTimeLimitExceeded
from pydantic import HttpUrl
from sqlalchemy import func, select, update

from app.database import SessionLocal
from app.models import Attempt, Delivery, Event, Subscription
from app.retry import next_delay
from app.urls import validate_webhook_url

LEASE_SECONDS = 60
logger = logging.getLogger(__name__)


def prepare_request(
    body: dict, delivery_id: UUID, signing_secret: str | None
) -> tuple[bytes, dict[str, str]]:
    # подписываем те же байты, которые отправляем получателю
    content = json.dumps(
        body, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    headers = {
        "X-Webhook-Id": str(delivery_id),
        "Content-Type": "application/json",
    }
    if signing_secret is not None:
        signature = hmac.new(
            signing_secret.encode("utf-8"), content, hashlib.sha256
        ).hexdigest()
        headers["X-Webhook-Signature"] = "sha256=" + signature
    return content, headers


def post_webhook(
    client: httpx.Client,
    url: str,
    body: dict,
    delivery_id: UUID,
    signing_secret: str | None,
) -> tuple[int | None, str | None]:
    """готовим запрос и возвращаем результат одной HTTP-попытки"""
    http_status = None
    error_kind = None
    try:
        validate_webhook_url(HttpUrl(url))
        content, headers = prepare_request(body, delivery_id, signing_secret)
        with client.stream(
            "POST",
            url,
            content=content,
            headers=headers,
            follow_redirects=False,
        ) as response:
            http_status = response.status_code
            if not 200 <= http_status < 300:
                error_kind = "http_error"
    except (httpx.TimeoutException, SoftTimeLimitExceeded):
        error_kind = "timeout"
    except httpx.RequestError:
        error_kind = "network_error"
    except ValueError:
        error_kind = "configuration_error"

    return http_status, error_kind


@dataclass(frozen=True)
class PendingAttempt:
    delivery_id: UUID
    attempt_id: UUID
    number: int
    url: str = field(repr=False)
    body: dict = field(repr=False)
    signing_secret: str | None = field(repr=False)


def _claim(delivery_id: UUID) -> PendingAttempt | None:
    attempt_id = uuid4()
    with SessionLocal() as db:
        # забираем доставку только один раз и только для активной подписки
        delivery = db.scalar(
            update(Delivery)
            .where(
                Delivery.id == delivery_id,
                Delivery.status == "queued",
                Delivery.next_attempt_at <= func.clock_timestamp(),
                Delivery.subscription_id.in_(
                    select(Subscription.id).where(Subscription.enabled)
                ),
            )
            .values(
                status="processing",
                lease_token=attempt_id,
                lease_until=func.now() + timedelta(seconds=LEASE_SECONDS),
                attempt_count=Delivery.attempt_count + 1,
                next_attempt_at=None,
            )
            .returning(Delivery)
        )
        if delivery is None:
            return None

        event = db.get(Event, delivery.event_id)
        body = {"id": str(event.id), "type": event.type, "data": event.data}
        subscription = db.get(Subscription, delivery.subscription_id)
        attempt = PendingAttempt(
            delivery_id,
            attempt_id,
            delivery.attempt_count,
            delivery.url,
            body,
            subscription.signing_secret,
        )
        db.add(Attempt(id=attempt_id, delivery_id=delivery_id))
        db.commit()
        return attempt


def _finish(
    attempt: PendingAttempt, http_status: int | None, error_kind: str | None
) -> str:
    delivery_id, attempt_id = attempt.delivery_id, attempt.attempt_id
    delay = next_delay(attempt.number, error_kind, http_status)
    status = "succeeded" if error_kind is None else "failed"
    next_attempt_at = None
    if delay is not None:
        status = "queued"
        next_attempt_at = func.clock_timestamp() + delay
    with SessionLocal() as db:
        # сохраняем результат только пока доставка принадлежит нашей попытке
        saved_id = db.scalar(
            update(Delivery)
            .where(
                Delivery.id == delivery_id,
                Delivery.status == "processing",
                Delivery.lease_token == attempt_id,
            )
            .values(
                status=status,
                lease_token=None,
                lease_until=None,
                next_attempt_at=next_attempt_at,
                publish_after=func.clock_timestamp(),
            )
            .returning(Delivery.id)
        )
        if saved_id is None:
            logger.info(
                "delivery_id=%s result=ignored reason=ownership_lost", delivery_id
            )
            return "skipped"
        db.execute(
            update(Attempt)
            .where(Attempt.id == attempt_id)
            .values(
                http_status=http_status,
                error_kind=error_kind,
                finished_at=func.now(),
            )
        )
        db.commit()
    logger.info(
        "delivery_id=%s status=%s http_status=%s error_kind=%s",
        delivery_id,
        status,
        http_status,
        error_kind,
    )
    return status


def send_delivery(delivery_id: UUID, client: httpx.Client) -> str:
    """Keep the HTTP request outside both database transactions."""
    attempt = _claim(delivery_id)
    if attempt is None:
        return "skipped"
    http_status, error_kind = post_webhook(
        client, attempt.url, attempt.body, delivery_id, attempt.signing_secret
    )
    return _finish(attempt, http_status, error_kind)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description="Send one queued webhook delivery")
    parser.add_argument("delivery_id", type=UUID, help="Delivery UUID")
    args = parser.parse_args()
    with httpx.Client(
        timeout=httpx.Timeout(10.0, connect=3.0),
        follow_redirects=False,
        trust_env=False,
    ) as client:
        status = send_delivery(args.delivery_id, client)
    print(status)
    raise SystemExit(1 if status == "failed" else 0)


if __name__ == "__main__":
    main()
