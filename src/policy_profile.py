"""Per-run policy profiles discovered from policy pages and people answers.

Nothing in this module contains Larkspur-specific policy values.  A profile is
built only from material returned by the world's ``policy_list``,
``policy_read``, and ``ask_person`` tools.  Fields that cannot be verified are
left as ``None`` / empty and the workflow falls back to handing the request to
a person or asking the customer instead of guessing.
"""
from __future__ import annotations

import hashlib
import json
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Optional

CENT = Decimal("0.01")

_CHANNEL_RE = re.compile(r"(?<![\w#])#[A-Za-z][A-Za-z0-9_-]{1,40}")
_CURRENCY_CODE_RE = re.compile(r"\b(EUR|USD|GBP|CHF|CAD|AUD|JPY)\b", re.I)
_APPROVAL_WORDS_RE = re.compile(
    r"\b(approv\w*|authori[sz]\w*|review\w*|sign[- ]?off|escalat\w*|manager|finance)\b", re.I
)
_MONEY_AMOUNT_RE = re.compile(
    r"(?:€|EUR\b|\$|USD\b|£|GBP\b)\s*(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)"
    r"|(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)\s*(?:euro|eur\b|dollars?|usd\b|pounds?|gbp\b)",
    re.I,
)
_BARE_AMOUNT_RE = re.compile(
    r"(?:approval\s+(?:limit|threshold)|limit)\s*(?:is|of|at|:)?\s*(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)",
    re.I,
)
_DAYS_RE = re.compile(r"\b(?:within\s+)?(\d{1,3})\s*(?:calendar\s+)?days?\b", re.I)
_HOURS_RE = re.compile(r"\b(?:within\s+)?(\d{1,4})\s*hours?\b", re.I)
_SUBSCRIPTION_RE = re.compile(r"\bsubscription\b", re.I)
_NEGATION_RE = re.compile(
    r"\b(no refund|not eligible|not refundable|non[- ]?refundable|cannot be refunded|can't be refunded|"
    r"no cash refund|not entitled|does not qualify|no credit)\b",
    re.I,
)
_STORE_CREDIT_RE = re.compile(r"\b(store credit|credit only|account credit|credit note)\b", re.I)
_REFUND_RE = re.compile(r"\b(refund|money back|original payment)\b", re.I)
_CREDIT_ONLY_RE = re.compile(
    r"\b(store credit only|credit only|credit instead of a refund|instead of a refund|"
    r"not a cash refund|no cash refund|rather than a refund|only store credit|"
    r"store credit, not (?:a )?refund|issued as store credit)\b",
    re.I,
)
_OFFER_RE = re.compile(r"\b(offer|choose|choice|option|can have|may choose|either)\b", re.I)
_SIGNATURE_PREFIX = (
    r"\b(?:sign(?:ed|ature)?(?:\s+(?:replies|emails|messages|responses))?"
    r"\s*(?:as|with|off|:|-)\s*|signature\s*[:=-]\s*)"
)
_SIGNATURE_QUOTED_RE = re.compile(
    _SIGNATURE_PREFIX + r"[\"'“]([^\"'”\n]{2,60})[\"'”]",
    re.I,
)
_SIGNATURE_RE = re.compile(
    _SIGNATURE_PREFIX + r"([A-Za-z0-9][A-Za-z0-9 &.'-]{1,60}?)(?=[.,;\n]|$)",
    re.I,
)
_TIMEZONE_RE = re.compile(
    r"\b(Africa/[A-Za-z_]+|America/[A-Za-z_]+|Asia/[A-Za-z_]+|Atlantic/[A-Za-z_]+|"
    r"Australia/[A-Za-z_]+|Europe/[A-Za-z_]+|Pacific/[A-Za-z_]+|UTC)\b"
)
_CURRENCY_SYMBOL_MAP = {"€": "EUR", "$": "USD", "£": "GBP"}
_SUBSCRIPTION_OPS = (
    "subscription_skip",
    "subscription_swap",
    "subscription_pause",
    "subscription_cancel",
)

# Words that describe an issue/request in both customer messages and policy
# rules.  Generic commerce words (order, refund, credit, box, delivery) are
# excluded so an unrelated policy sentence is not matched on a single generic
# term.
ISSUE_KEYWORDS = {
    "missing": ("missing", "not included", "didn't arrive", "did not arrive", "absent"),
    "damaged": ("damaged", "damaged box", "crushed", "smashed", "broken", "leaked", "spilled", "torn", "bashed"),
    "spoiled": (
        "spoiled",
        "spoilt",
        "rotten",
        "mouldy",
        "moldy",
        "stale",
        "sour",
        "expired",
        "went off",
        "gone off",
        "smells off",
        "tastes off",
        "gone bad",
        "smells bad",
        "tastes bad",
        "unsafe",
        "contaminated",
        "arrived warm",
        "not cold",
    ),
    "wrong": ("wrong", "wrong item", "incorrect", "not what i ordered", "substituted"),
    "late": ("late", "delayed", "never arrived", "not arrived"),
    "allergen": ("allergen", "allergy", "allergic", "nuts", "peanut", "dairy", "gluten"),
    "quality": ("quality", "ingredient", "ingredients", "fresh", "freshness"),
    "cancel": ("cancel", "cancelled", "canceled", "terminate"),
    "pause": ("pause", "paused", "hold", "suspend"),
    "skip": ("skip", "skipped", "miss a week", "miss next"),
    "address": ("address", "postcode", "postal code", "eircode", "move house", "moved house", "moved"),
    "changed_mind": (
        "changed my mind",
        "changed mind",
        "change of mind",
        "don't want",
        "do not want",
        "no longer want",
        "unwanted",
        "too much",
    ),
}

_GENERIC_POLICY_WORDS_RE = re.compile(
    r"\b(refund|refunded|credit|store credit|eligible|not eligible|policy|order|orders|delivery|"
    r"deliveries|box|boxes|meal|meals|kit|company|we|our|customer|customers)\b",
    re.I,
)


# ---------------------------------------------------------------------------
# Normalisation helpers
# ---------------------------------------------------------------------------

def first_value(source: Any, keys: tuple[str, ...], default=None):
    if not isinstance(source, dict):
        return default
    lowered = {str(k).lower(): v for k, v in source.items() if v is not None}
    for key in keys:
        if key.lower() in lowered and lowered[key.lower()] is not None:
            return lowered[key.lower()]
    return default


def normalize_people(view_result: Any) -> list[dict]:
    """Return [{id, name, role}] from a view result; never invents people."""
    if not isinstance(view_result, dict):
        return []
    raw = first_value(view_result, ("people", "personas", "contacts"))
    if raw is None and isinstance(view_result.get("brief"), dict):
        raw = first_value(view_result["brief"], ("people", "personas", "contacts"))
    entries: list[Any]
    if isinstance(raw, list):
        entries = raw
    elif isinstance(raw, dict):
        entries = []
        for key, value in raw.items():
            if isinstance(value, dict):
                entry = dict(value)
                entry.setdefault("id", key)
                entries.append(entry)
            else:
                entries.append({"id": str(key), "name": str(key), "role": str(value or "")})
    else:
        return []
    people: list[dict] = []
    seen: set[str] = set()
    for entry in entries:
        if isinstance(entry, str):
            pid = entry.strip()
            if not pid:
                continue
            item = {"id": pid, "name": pid, "role": ""}
        elif isinstance(entry, dict):
            pid = first_value(entry, ("id", "persona_id", "person_id", "username", "name"))
            if isinstance(pid, (int, float)):
                pid = str(pid)
            if not isinstance(pid, str) or not pid.strip():
                continue
            pid = pid.strip()
            item = {
                "id": pid,
                "name": str(first_value(entry, ("name", "full_name", "display_name"), pid)),
                "role": str(first_value(entry, ("role", "title", "job_title", "description"), "")),
            }
        else:
            continue
        key = item["id"].lower()
        if key in seen:
            continue
        seen.add(key)
        people.append(item)
    return people


def brief_text(view_result: Any) -> str:
    if not isinstance(view_result, dict):
        return ""
    brief = view_result.get("brief")
    if isinstance(brief, str):
        return brief.strip()
    if isinstance(brief, dict):
        parts = []
        for key in ("request", "summary", "text", "description", "client", "title"):
            value = brief.get(key)
            if isinstance(value, str) and value.strip():
                parts.append(value.strip())
        if parts:
            return " ".join(parts)
        return json.dumps(brief, ensure_ascii=False)
    return ""


def normalize_page_list(raw: Any) -> list[dict]:
    if raw is None:
        return []
    if isinstance(raw, dict):
        for key in ("pages", "policies", "policy_pages", "items", "results"):
            value = raw.get(key)
            if isinstance(value, list):
                raw = value
                break
            if isinstance(value, dict):
                raw = value
                break
    entries: list[Any]
    if isinstance(raw, list):
        entries = raw
    elif isinstance(raw, dict):
        entries = []
        for key, value in raw.items():
            if isinstance(value, dict):
                item = dict(value)
                item.setdefault("page_id", key)
                entries.append(item)
            elif isinstance(value, str):
                entries.append({"page_id": str(key), "title": str(key), "content": value})
    else:
        return []
    pages: list[dict] = []
    seen: set[str] = set()
    for entry in entries:
        if isinstance(entry, str):
            page = {"page_id": entry, "title": entry, "content": "", "version": "", "updated_at": ""}
        elif isinstance(entry, dict):
            page_id = first_value(entry, ("page_id", "id", "slug", "key", "name"))
            if page_id is None:
                continue
            page = {
                "page_id": str(page_id),
                "title": str(first_value(entry, ("title", "name", "heading"), page_id)),
                "content": "",
                "version": str(first_value(entry, ("version", "etag", "revision"), "") or ""),
                "updated_at": str(first_value(entry, ("updated_at", "last_updated", "modified_at"), "") or ""),
            }
        else:
            continue
        if page["page_id"] in seen:
            continue
        seen.add(page["page_id"])
        pages.append(page)
    return pages


def normalize_page_content(raw: Any, page_id: str = "") -> dict:
    if isinstance(raw, str):
        raw = {"content": raw}
    if isinstance(raw, dict):
        for key in ("page", "policy", "data", "result"):
            nested = raw.get(key)
            if isinstance(nested, dict):
                merged = dict(raw)
                merged.update(nested)
                raw = merged
                break
    if not isinstance(raw, dict):
        raw = {}
    content = first_value(raw, ("content", "body", "text", "markdown", "details", "rule_text"), "")
    if isinstance(content, list):
        content = "\n".join(str(x) for x in content)
    title = first_value(raw, ("title", "name", "heading"), page_id)
    version = first_value(raw, ("version", "etag", "revision", "updated_at", "last_updated"), "")
    return {
        "page_id": str(first_value(raw, ("page_id", "id", "slug", "key"), page_id) or page_id),
        "title": str(title or page_id),
        "content": str(content or ""),
        "version": str(version or ""),
        "updated_at": str(first_value(raw, ("updated_at", "last_updated", "modified_at"), "") or ""),
        "raw_keys": sorted(raw.keys()) if isinstance(raw, dict) else [],
    }


def page_hash(pages: list[dict]) -> str:
    terminal = [
        {
            "page_id": p.get("page_id"),
            "title": p.get("title"),
            "version": p.get("version"),
            "updated_at": p.get("updated_at"),
            "content": p.get("content"),
        }
        for p in sorted(pages, key=lambda x: str(x.get("page_id")))
    ]
    return hashlib.sha256(json.dumps(terminal, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Extraction from discovered text
# ---------------------------------------------------------------------------

def _sentences(text: str) -> list[str]:
    parts: list[str] = []
    for line in re.split(r"[\r\n]+", text or ""):
        line = line.strip(" \t-*•")
        if not line:
            continue
        for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9#(])", line):
            sentence = sentence.strip()
            if sentence:
                parts.append(sentence)
    return parts


def _rule_clauses(text: str) -> list[str]:
    """Split policy/answer text into individually citable clauses.

    Newlines, semicolons and sentence boundaries each delimit a rule so that
    a combined answer such as "damaged gets a refund; missing items get store
    credit" does not blend two different remedies into one rule.
    """
    clauses: list[str] = []
    for line in re.split(r"[\r\n]+", text or ""):
        line = line.strip(" \t-*•")
        if not line:
            continue
        for piece in re.split(r";+", line):
            piece = piece.strip()
            if not piece:
                continue
            for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9#(])", piece):
                sentence = sentence.strip()
                if sentence:
                    clauses.append(sentence)
    return clauses


def _amount_to_minor(number_text: str) -> Optional[int]:
    try:
        cleaned = number_text.replace(",", "").strip()
        value = Decimal(cleaned)
        if value != value or value < 0:
            return None
        return int((value * Decimal(100)).quantize(CENT, rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError, ArithmeticError):
        return None


def _extract_approval_limit(texts: list[str]) -> tuple[Optional[int], Optional[str], Optional[str]]:
    """Return (minor_units, source_text, currency_code) when explicit."""
    for text in texts:
        for sentence in _sentences(text):
            if not _APPROVAL_WORDS_RE.search(sentence):
                continue
            if re.search(r"\b(no approval|approval (?:is )?not (?:needed|required)|without approval|no review)\b", sentence, re.I):
                continue
            currency = None
            currency_match = _CURRENCY_CODE_RE.search(sentence)
            if currency_match:
                currency = currency_match.group(1).upper()
            else:
                for symbol, code in _CURRENCY_SYMBOL_MAP.items():
                    if symbol in sentence:
                        currency = code
                        break
            money = _MONEY_AMOUNT_RE.search(sentence)
            if money:
                number = money.group(1) or money.group(2)
                # Reject durations and percentages that slipped through.
                tail = sentence[money.end(): money.end() + 12].lower()
                if re.match(r"\s*(minutes?|mins?|hours?|days?|weeks?|%|percent)", tail):
                    continue
                amount = _amount_to_minor(number)
                if amount is not None:
                    return amount, sentence.strip(), currency
            bare = _BARE_AMOUNT_RE.search(sentence)
            if bare:
                tail = sentence[bare.end(): bare.end() + 12].lower()
                if re.match(r"\s*(minutes?|mins?|hours?|days?|weeks?|%|percent)", tail):
                    continue
                amount = _amount_to_minor(bare.group(1))
                if amount is not None:
                    return amount, sentence.strip(), currency
    return None, None, None


def _extract_channels(texts: list[str]) -> list[str]:
    channels: list[str] = []
    for text in texts:
        for match in _CHANNEL_RE.finditer(text or ""):
            channel = match.group(0).rstrip(".,;:")
            if channel not in channels:
                channels.append(channel)
    return channels


def _extract_approval_channel(texts: list[str]) -> tuple[Optional[str], Optional[str]]:
    for text in texts:
        for sentence in _sentences(text):
            low = sentence.lower()
            if "subscription" in low or re.search(r"\baddress(?:es)?\b", low):
                continue
            channels = [m.group(0).rstrip(".,;:") for m in _CHANNEL_RE.finditer(sentence)]
            if not channels:
                continue
            if _APPROVAL_WORDS_RE.search(sentence):
                return channels[0], sentence.strip()
    return None, None


def _extract_subscription_review_channel(texts: list[str]) -> tuple[Optional[str], Optional[str]]:
    """Find the channel named for subscription reviews/changes, if any."""
    for text in texts:
        for sentence in _sentences(text):
            if not _SUBSCRIPTION_RE.search(sentence):
                continue
            if not re.search(r"\b(review\w*|approv\w*|channel|post\w*|confirm\w*|change\w*)\b", sentence, re.I):
                continue
            match = _CHANNEL_RE.search(sentence)
            if match:
                return match.group(0).rstrip(".,;:"), sentence.strip()
    return None, None


def _extract_address_channel(texts: list[str]) -> tuple[Optional[str], Optional[str]]:
    """Find the channel named for address-change confirmation, if any."""
    for text in texts:
        for sentence in _sentences(text):
            if not re.search(r"\baddress(?:es)?\b", sentence, re.I):
                continue
            if not re.search(r"\b(confirm\w*|review\w*|channel|post\w*|change\w*)\b", sentence, re.I):
                continue
            match = _CHANNEL_RE.search(sentence)
            if match:
                return match.group(0).rstrip(".,;:"), sentence.strip()
    return None, None


def _extract_signature(texts: list[str]) -> Optional[str]:
    for text in texts:
        source = text or ""
        for pattern in (_SIGNATURE_QUOTED_RE, _SIGNATURE_RE):
            match = pattern.search(source)
            if match:
                value = match.group(1).strip(" .,'\"")
                if value and len(value) <= 60:
                    return value
    return None


def _extract_timezone(texts: list[str]) -> Optional[str]:
    for text in texts:
        match = _TIMEZONE_RE.search(text or "")
        if match:
            return match.group(1)
    return None


def _extract_currency(texts: list[str]) -> Optional[str]:
    for text in texts:
        match = _CURRENCY_CODE_RE.search(text or "")
        if match:
            return match.group(1).upper()
    for text in texts:
        for symbol, code in _CURRENCY_SYMBOL_MAP.items():
            if symbol in (text or ""):
                return code
    return None


def _issue_terms(text: str) -> set[str]:
    low = (text or "").lower()
    found: set[str] = set()
    for key, variants in ISSUE_KEYWORDS.items():
        for variant in variants:
            if re.search(r"\b" + re.escape(variant) + r"\b", low):
                found.add(key)
                break
    return found


# ---------------------------------------------------------------------------
# Profile
# ---------------------------------------------------------------------------

class PolicyProfile:
    """Immutable per-run policy profile built from verified world content."""

    def __init__(self, data: dict):
        self.data = data

    # -- factory -----------------------------------------------------------
    @classmethod
    def build(
        cls,
        *,
        client_name: str,
        version: str,
        people: list[dict],
        answers: dict[str, list[dict]],
        pages: list[dict],
        source_notes: Optional[list[str]] = None,
    ) -> "PolicyProfile":
        page_texts = [f"{p.get('title', '')}\n{p.get('content', '')}" for p in pages]
        answer_texts = []
        for pid, entries in (answers or {}).items():
            for entry in entries:
                reply = entry.get("reply") if isinstance(entry, dict) else str(entry)
                if reply:
                    answer_texts.append(str(reply))
        all_texts = page_texts + answer_texts

        approval_limit, limit_source, limit_currency = _extract_approval_limit(all_texts)
        approval_channel, channel_source = _extract_approval_channel(all_texts)
        subscription_channel, subscription_channel_source = _extract_subscription_review_channel(all_texts)
        address_channel, address_channel_source = _extract_address_channel(all_texts)
        channels = _extract_channels(all_texts)
        signature = _extract_signature(all_texts)
        timezone_name = _extract_timezone(all_texts)
        currency = _extract_currency(all_texts) or limit_currency

        rules: list[dict] = []
        for page in pages:
            content = str(page.get("content") or "")
            for sentence in _rule_clauses(content):
                if not sentence:
                    continue
                rules.append(
                    {
                        "page_id": page.get("page_id"),
                        "title": page.get("title"),
                        "version": page.get("version"),
                        "text": sentence,
                        "issue_terms": sorted(_issue_terms(sentence)),
                    }
                )
        # People answers are also a policy source; keep them with a citation.
        for pid, entries in (answers or {}).items():
            for entry in entries:
                reply = entry.get("reply") if isinstance(entry, dict) else str(entry)
                if not reply:
                    continue
                for sentence in _rule_clauses(str(reply)):
                    if not sentence:
                        continue
                    rules.append(
                        {
                            "page_id": f"person:{pid}",
                            "title": f"{pid} response",
                            "version": "",
                            "text": sentence,
                            "issue_terms": sorted(_issue_terms(sentence)),
                            "source": "ask_person",
                        }
                    )

        review_ops = list(_SUBSCRIPTION_OPS)
        # A policy page may explicitly say a subscription change needs no
        # review; only then remove it.
        for text in all_texts:
            low = (text or "").lower()
            if "subscription" in low and re.search(r"\b(no review|without review|no approval|without approval)\b", low):
                for op in tuple(review_ops):
                    if op.split("_", 1)[1] in low:
                        review_ops.remove(op)

        data = {
            "schema": 1,
            "client_name": client_name,
            "version": str(version),
            "policy_hash": page_hash(pages),
            "people": people or [],
            "answers": answers or {},
            "pages": pages or [],
            "approval_limit_minor": approval_limit,
            "approval_limit_source": limit_source,
            "approval_channel": approval_channel,
            "approval_channel_source": channel_source,
            "subscription_review_channel": subscription_channel,
            "subscription_review_channel_source": subscription_channel_source,
            "address_channel": address_channel,
            "address_channel_source": address_channel_source,
            "channels": channels,
            "signature": signature,
            "timezone": timezone_name,
            "currency": currency,
            "review_required_operations": review_ops,
            "rules": rules,
            "source_notes": source_notes or [],
        }
        return cls(data)

    @classmethod
    def from_dict(cls, data: dict) -> "PolicyProfile":
        return cls(data or {})

    def to_dict(self) -> dict:
        return dict(self.data)

    # -- accessors ---------------------------------------------------------
    @property
    def version(self) -> str:
        return str(self.data.get("version") or "1.0.0")

    @property
    def client_name(self) -> str:
        return str(self.data.get("client_name") or "")

    @property
    def approval_limit_minor(self) -> Optional[int]:
        value = self.data.get("approval_limit_minor")
        return int(value) if value is not None else None

    @property
    def approval_channel(self) -> Optional[str]:
        value = self.data.get("approval_channel")
        return str(value) if value else None

    @property
    def subscription_review_channel(self) -> Optional[str]:
        value = self.data.get("subscription_review_channel")
        return str(value) if value else None

    @property
    def address_channel(self) -> Optional[str]:
        value = self.data.get("address_channel")
        return str(value) if value else None

    def channel_for(self, operation: str) -> Optional[str]:
        """Return the discovered channel for an operation; never a Halden default."""
        if operation in _SUBSCRIPTION_OPS or operation.startswith("subscription_"):
            return self.subscription_review_channel
        if operation in ("address", "address_update"):
            return self.address_channel
        return self.approval_channel

    @property
    def signature(self) -> str:
        if self.data.get("signature"):
            return str(self.data["signature"])
        name = self.client_name or "Customer Support"
        return f"{name} Support"

    @property
    def currency(self) -> Optional[str]:
        value = self.data.get("currency")
        return str(value).upper() if value else None

    @property
    def timezone(self) -> str:
        return str(self.data.get("timezone") or "Europe/Dublin")

    def review_required(self, operation: str) -> bool:
        ops = self.data.get("review_required_operations")
        if ops is None:
            ops = _SUBSCRIPTION_OPS
        return operation in ops

    def format_minor(self, minor: int, currency: Optional[str] = None) -> str:
        value = Decimal(int(minor)) / Decimal(100)
        code = (currency or self.currency or "").upper()
        if len(code) == 3 and code.isalpha():
            return f"{code} {value:.2f}"
        return f"{value:.2f}"

    # -- policy guidance ---------------------------------------------------
    def find_guidance(self, ticket_text: str) -> Optional[dict]:
        """Find the best matching policy rule for a money-related request.

        Returns a dict with ``remedy`` (refund/credit/credit_offer/decline),
        ``rule``, ``window_days`` and ``citation`` only when the discovered
        material contains an explicit rule.  Otherwise returns ``None`` and the
        caller hands the request to a person.
        """
        ticket_terms = _issue_terms(ticket_text)
        wants_credit = bool(re.search(r"\b(store credit|credit|voucher)\b", ticket_text, re.I))
        best: Optional[tuple[int, int, dict]] = None
        for rule in self.data.get("rules") or []:
            text = str(rule.get("text") or "")
            low = text.lower()
            has_refund = bool(_REFUND_RE.search(text))
            has_credit = bool(_STORE_CREDIT_RE.search(text))
            if not has_refund and not has_credit:
                continue
            terms = set(rule.get("issue_terms") or [])
            if terms and ticket_terms:
                overlap = terms & ticket_terms
                if not overlap:
                    continue
                score = len(overlap) * 2
            elif terms and not ticket_terms:
                # Policy sentence is conditional on an issue the customer did
                # not mention; not safe to apply.
                continue
            else:
                # A rule with no recognizable issue terms is too generic to
                # apply automatically (for example "Store credit is not cash").
                # Fail safe: hand the ticket to a person instead of guessing.
                continue
            # Meta sentences about approval/channel mechanics are not remedies.
            if re.search(r"\b(require|requires|needs?)\s+approval\b|\bapproval\s+(?:is\s+)?required\b", low) and "above" in low:
                continue
            # Prefer explicit rule sentences over conversational asides.
            if _NEGATION_RE.search(text):
                remedy = "decline"
                score += 1
            elif _STORE_CREDIT_RE.search(text) and (_CREDIT_ONLY_RE.search(text) or (has_credit and not has_refund)):
                remedy = "credit_offer" if _OFFER_RE.search(text) else "credit"
                score += 1
            elif has_credit and has_refund and _CREDIT_ONLY_RE.search(text):
                remedy = "credit_offer" if _OFFER_RE.search(text) else "credit"
                score += 1
            elif has_refund and not has_credit:
                remedy = "refund"
                score += 1
            elif has_credit and has_refund and wants_credit and not _NEGATION_RE.search(text):
                remedy = "credit"
                score += 1
            else:
                continue
            window_days = None
            days_match = _DAYS_RE.search(text)
            if days_match:
                try:
                    window_days = int(days_match.group(1))
                except ValueError:
                    window_days = None
            window_hours = None
            hours_match = _HOURS_RE.search(text)
            if hours_match:
                try:
                    window_hours = int(hours_match.group(1))
                except ValueError:
                    window_hours = None
            citation = self._citation(rule)
            candidate = {
                "remedy": remedy,
                "rule_text": text,
                "page_id": rule.get("page_id"),
                "title": rule.get("title"),
                "citation": citation,
                "window_days": window_days,
                "window_hours": window_hours,
                "issue_terms": sorted(terms),
            }
            rank = (score, len(terms))
            if best is None or rank > best[0:2]:
                best = (score, len(terms), candidate)
        return best[2] if best else None

    @staticmethod
    def _citation(rule: dict) -> str:
        page_id = rule.get("page_id") or "policy"
        title = rule.get("title") or ""
        if str(page_id).startswith("person:"):
            pid = str(page_id).split(":", 1)[1]
            return f"answer from {pid}"
        if title and title != page_id:
            return f'policy page "{title}" ({page_id})'
        return f"policy page {page_id}"

    def public_summary(self) -> dict:
        """Small, safe summary for status notes (no raw personal content)."""
        return {
            "client_name": self.client_name,
            "version": self.version,
            "policy_hash": self.data.get("policy_hash"),
            "page_ids": [p.get("page_id") for p in self.data.get("pages") or []],
            "people": [p.get("id") for p in self.data.get("people") or []],
            "approval_limit_minor": self.data.get("approval_limit_minor"),
            "approval_channel": self.data.get("approval_channel"),
            "subscription_review_channel": self.data.get("subscription_review_channel"),
            "address_channel": self.data.get("address_channel"),
            "channels": list(self.data.get("channels") or []),
            "timezone": self.timezone,
            "currency": self.data.get("currency"),
            "review_required_operations": list(self.data.get("review_required_operations") or []),
        }
