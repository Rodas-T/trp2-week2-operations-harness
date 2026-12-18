"""Standard Webhooks signature helpers.

Sim Hours signs calls and webhooks with the Standard Webhooks scheme:
``webhook-id``, ``webhook-timestamp`` and ``webhook-signature: v1,<base64>``
where the MAC is HMAC-SHA256 over ``<id>.<timestamp>.<raw body>``.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import time
from typing import Mapping, Optional

DEFAULT_TOLERANCE_SECONDS = 300
HEADER_ID = "webhook-id"
HEADER_TIMESTAMP = "webhook-timestamp"
HEADER_SIGNATURE = "webhook-signature"


class WebhookVerificationError(ValueError):
    def __init__(self, code: str, message: Optional[str] = None):
        self.code = code
        super().__init__(message or code)


def _header(headers: Mapping[str, object], name: str) -> Optional[str]:
    target = name.lower()
    for key, value in headers.items():
        if str(key).lower() == target:
            if isinstance(value, (list, tuple)):
                return str(value[0]) if value else None
            return str(value) if value is not None else None
    return None


def _secret_bytes(secret: str) -> bytes:
    if not secret:
        raise WebhookVerificationError("missing_secret")
    if secret.startswith("whsec_"):
        encoded = secret[len("whsec_"):]
        try:
            return base64.b64decode(encoded, validate=False)
        except Exception:
            return encoded.encode("utf-8")
    return secret.encode("utf-8")


def _body_bytes(body: object) -> bytes:
    if isinstance(body, bytes):
        return body
    if isinstance(body, str):
        return body.encode("utf-8")
    raise WebhookVerificationError("invalid_body", "Webhook body must be bytes or text.")


def compute_signature(secret: str, webhook_id: str, timestamp: str | int, body: object) -> str:
    raw = _body_bytes(body)
    signed = f"{webhook_id}.{timestamp}.".encode("utf-8") + raw
    digest = hmac.new(_secret_bytes(secret), signed, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def sign_webhook(secret: str, webhook_id: str, timestamp: str | int, body: object) -> str:
    return f"v1,{compute_signature(secret, webhook_id, timestamp, body)}"


def verify_standard_webhook(
    headers: Mapping[str, object],
    body: object,
    secret: str,
    *,
    now: Optional[float] = None,
    tolerance: int = DEFAULT_TOLERANCE_SECONDS,
) -> dict:
    """Verify a Standard Webhooks signature.

    Returns ``{"webhook_id", "timestamp"}`` on success and raises
    :class:`WebhookVerificationError` otherwise.
    """
    webhook_id = _header(headers, HEADER_ID)
    timestamp_text = _header(headers, HEADER_TIMESTAMP)
    signature_header = _header(headers, HEADER_SIGNATURE)
    if not webhook_id:
        raise WebhookVerificationError("missing_webhook_id")
    if not timestamp_text:
        raise WebhookVerificationError("missing_timestamp")
    if not signature_header:
        raise WebhookVerificationError("missing_signature")

    try:
        timestamp = int(timestamp_text)
    except (TypeError, ValueError):
        raise WebhookVerificationError("invalid_timestamp") from None

    current = time.time() if now is None else now
    if abs(current - timestamp) > tolerance:
        raise WebhookVerificationError("timestamp_out_of_tolerance")

    raw = _body_bytes(body)
    signed = f"{webhook_id}.{timestamp}.".encode("utf-8") + raw
    expected = base64.b64encode(
        hmac.new(_secret_bytes(secret), signed, hashlib.sha256).digest()
    ).decode("ascii")

    for candidate in signature_header.split():
        version, sep, value = candidate.partition(",")
        if not sep or version != "v1":
            continue
        if hmac.compare_digest(value, expected):
            return {"webhook_id": webhook_id, "timestamp": timestamp}

    raise WebhookVerificationError("invalid_signature")
