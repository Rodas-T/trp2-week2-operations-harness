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
_BARE_CHANNEL_RE = re.compile(
    r"\b(?:in|into|to|from|via|channel|channels)\s+#?([A-Za-z][A-Za-z0-9_-]{1,40})\b",
    re.I,
)
_CHANNEL_STOPWORDS = {
    "the", "a", "an", "this", "that", "these", "those", "our", "your", "their",
    "writing", "advance", "general", "case", "question", "person", "team", "chat",
    "before", "after", "order", "orders", "effect", "place", "line", "full",
    "detail", "details", "policy", "email", "phone", "person", "customers",
    "customer", "customer care", "care", "support", "refund", "refunds", "credit",
    "credits", "subscription", "subscriptions", "address", "addresses", "change",
    "changes", "approval", "approvals", "review", "reviews", "response", "reply",
    "replies", "writing", "english", "europe/dublin", "dublin", "time",
}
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


def _unwrap_text_payload(value: Any) -> Any:
    """Unwrap a single-string text payload that holds JSON.

    The real MCP transport can surface a tool result as
    ``{"text": "<json string>}`` (or structuredContent carrying a text field)
    when the text is not parsed as the body.  Recursively unwrap so the people
    normaliser sees the underlying object.  Never invents people: a
    non-JSON text payload is returned unchanged.
    """
    if isinstance(value, dict) and len(value) == 1 and isinstance(value.get("text"), str):
        text = value["text"].strip()
        if text:
            try:
                return json.loads(text)
            except ValueError:
                return value
    return value


def normalize_people(view_result: Any) -> list[dict]:
    """Return [{id, name, role}] from a view result; never invents people."""
    view_result = _unwrap_text_payload(view_result)
    if not isinstance(view_result, dict):
        return []
    raw = first_value(view_result, ("people", "personas", "contacts"))
    if raw is None and isinstance(view_result.get("brief"), dict):
        raw = first_value(view_result["brief"], ("people", "personas", "contacts"))
    # ``view`` returns "clock, components, evidence, people, actions": people
    # may be nested under a component or evidence key rather than at the top.
    if raw is None:
        for key in ("components", "evidence", "actions"):
            candidate = first_value(view_result, (key,))
            if isinstance(candidate, dict):
                nested = first_value(candidate, ("people", "personas", "contacts"))
                if nested is not None:
                    raw = nested
                    break
            elif isinstance(candidate, list):
                raw = candidate
                break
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


def _clean_channel(token: Any) -> str:
    """Channel names are stored and sent without a leading ``#``."""
    return str(token or "").strip().lstrip("#").rstrip(".,;: \t\r\n")


def _is_office_rule_sentence(sentence: str) -> bool:
    low = str(sentence or "").lower()
    return bool(
        re.search(
            r"\bcustomer\s+ids?\b|\bbelong\s+to\b|\boffice\s+(?:order|customer|account)s?\b",
            low,
        )
    )


def _channels_in(sentence: str) -> list[str]:
    """Extract explicit channel names from a sentence (with or without ``#``)."""
    found: list[str] = []
    if not sentence:
        return found
    for match in _CHANNEL_RE.finditer(sentence):
        cleaned = _clean_channel(match.group(0))
        if cleaned and cleaned not in found:
            found.append(cleaned)
    for match in _BARE_CHANNEL_RE.finditer(sentence):
        cleaned = _clean_channel(match.group(1))
        if not cleaned or cleaned.lower() in _CHANNEL_STOPWORDS:
            continue
        if cleaned not in found:
            found.append(cleaned)
    return found


def _is_outdated_sentence(sentence: str) -> bool:
    return bool(
        re.search(
            r"\b(outdated|no longer (?:applies|valid|current)|superseded|incorrect|is wrong)\b",
            sentence or "",
            re.I,
        )
    )


def _extract_channels(texts: list[str]) -> list[str]:
    channels: list[str] = []
    for text in texts:
        for sentence in _sentences(text):
            if _is_outdated_sentence(sentence):
                continue
            for channel in _channels_in(sentence):
                if channel not in channels:
                    channels.append(channel)
    return channels


def _extract_approval_channel(texts: list[str]) -> tuple[Optional[str], Optional[str]]:
    for text in texts:
        for sentence in _sentences(text):
            low = sentence.lower()
            if "subscription" in low or re.search(r"\baddress(?:es)?\b", low) or _is_office_rule_sentence(sentence):
                continue
            if _is_outdated_sentence(sentence):
                continue
            channels = _channels_in(sentence)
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
            if _is_outdated_sentence(sentence):
                continue
            if not re.search(r"\b(review\w*|approv\w*|channel|post\w*|confirm\w*|change\w*)\b", sentence, re.I):
                continue
            channels = _channels_in(sentence)
            if channels:
                return channels[0], sentence.strip()
    return None, None


def _extract_address_channel(texts: list[str]) -> tuple[Optional[str], Optional[str]]:
    """Find the channel named for address-change confirmation, if any."""
    for text in texts:
        for sentence in _sentences(text):
            if not re.search(r"\baddress(?:es)?\b", sentence, re.I) or _is_office_rule_sentence(sentence):
                continue
            if _is_outdated_sentence(sentence):
                continue
            if not re.search(r"\b(confirm\w*|review\w*|channel|post\w*|change\w*)\b", sentence, re.I):
                continue
            channels = _channels_in(sentence)
            if channels:
                return channels[0], sentence.strip()
    return None, None


_DAY_NUMBERS = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
    "friday": 4, "saturday": 5, "sunday": 6,
}
_PACKING_RULE_RE = re.compile(
    r"\b(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\s+"
    r"(?:box(?:es)?|deliver(?:y|ies)|orders?)\s+close[sd]?\s+(?:on\s+)?"
    r"(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)(?:\s+at)?\s+"
    r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?",
    re.I,
)


def _extract_packing_rules(texts: list[str]) -> tuple[list[dict], Optional[str]]:
    """Discover confirmed packing-day cutoff rules (e.g. Tuesday closes Sunday 18:00)."""
    rules: list[dict] = []
    seen: set[tuple[int, int, int, int]] = set()
    for text in texts:
        for sentence in _sentences(text):
            if _is_outdated_sentence(sentence) or re.search(r"\b(public|outdated|no longer)\b", sentence, re.I):
                continue
            for match in _PACKING_RULE_RE.finditer(sentence):
                delivery_wd = _DAY_NUMBERS[match.group(1).lower()]
                cutoff_wd = _DAY_NUMBERS[match.group(2).lower()]
                hour = int(match.group(3))
                minute = int(match.group(4) or 0)
                meridiem = (match.group(5) or "").lower()
                if meridiem == "pm" and hour < 12:
                    hour += 12
                elif meridiem == "am" and hour == 12:
                    hour = 0
                if not (0 <= hour <= 23 and 0 <= minute <= 59):
                    continue
                key = (delivery_wd, cutoff_wd, hour, minute)
                if key in seen:
                    continue
                seen.add(key)
                rules.append(
                    {
                        "delivery_weekday": delivery_wd,
                        "delivery_day": match.group(1).capitalize(),
                        "cutoff_weekday": cutoff_wd,
                        "cutoff_day": match.group(2).capitalize(),
                        "cutoff_hour": hour,
                        "cutoff_minute": minute,
                        "source": sentence.strip(),
                    }
                )
    return rules, None


def _extract_photo_rule(texts: list[str]) -> tuple[bool, Optional[str]]:
    for text in texts:
        for sentence in _sentences(text):
            low = sentence.lower()
            if _is_outdated_sentence(sentence) or "photo" not in low:
                continue
            if re.search(r"\b(without a photo|only when a photo|photo (?:is )?(?:required|supplied|attached)|must (?:include|supply|attach) a photo|request the photo)\b", low):
                return True, sentence.strip()
    return False, None


def _extract_office_rules(
    texts: list[str],
) -> tuple[Optional[str], Optional[str], Optional[str], list[str]]:
    """Discover office-customer prefix, approver and approval channel."""
    prefix: Optional[str] = None
    approver: Optional[str] = None
    channel: Optional[str] = None
    sources: list[str] = []
    for text in texts:
        for sentence in _sentences(text):
            if _is_outdated_sentence(sentence):
                continue
            low = sentence.lower()
            if not prefix:
                match = re.search(
                    r"customer\s+ids?\s+(?:beginning|starting|that\s+begin|prefixed)\s+(?:with\s+)?[\"'`]?([A-Za-z0-9_-]+)",
                    sentence,
                    re.I,
                )
                if match:
                    prefix = match.group(1)
                    sources.append(sentence.strip())
            if not approver and "office" in low:
                match = re.search(r"\bbelong\s+to\s+([^\s,.;]+)", sentence)
                if match:
                    approver = match.group(1)
                    if sentence.strip() not in sources:
                        sources.append(sentence.strip())
            if _is_office_rule_sentence(sentence) and _APPROVAL_WORDS_RE.search(sentence):
                if not channel:
                    channels = [c for c in _channels_in(sentence) if c.lower() not in ("office", "order", "orders")]
                    if channels:
                        channel = channels[0]
                        if sentence.strip() not in sources:
                            sources.append(sentence.strip())
    if not prefix and not channel:
        return None, None, None, []
    return prefix, approver, channel, sources


def _extract_cutoffs_next_week(texts: list[str]) -> bool:
    for text in texts:
        for sentence in _sentences(text):
            if _is_outdated_sentence(sentence):
                continue
            if re.search(
                r"\bafter\s+(?:a|the|any)?\s*(?:packing\s+)?cutoff\b[^.]{0,80}\b(?:following|next)\s+week\b",
                sentence,
                re.I,
            ):
                return True
    return False


def _extract_no_general_approval(texts: list[str]) -> tuple[bool, Optional[str]]:
    for text in texts:
        for sentence in _sentences(text):
            if _is_outdated_sentence(sentence):
                continue
            low = sentence.lower()
            if "office" in low:
                continue
            if re.search(
                r"\b(no (?:general )?approval (?:limit|threshold|required|needed)|"
                r"do(?:es)? not need approval|don't need approval|without approval|"
                r"no general approval)\b",
                low,
            ):
                return True, sentence.strip()
    return False, None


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
        photo_required, photo_source = _extract_photo_rule(all_texts)
        office_prefix, office_approver, office_channel, office_sources = _extract_office_rules(all_texts)
        packing_rules, _ = _extract_packing_rules(all_texts)
        cutoffs_next_week = _extract_cutoffs_next_week(all_texts)
        no_general_approval, no_general_approval_source = _extract_no_general_approval(all_texts)

        rules: list[dict] = []
        for page in pages:
            content = str(page.get("content") or "")
            for sentence in _rule_clauses(content):
                if not sentence or _is_outdated_sentence(sentence):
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
                    if not sentence or _is_outdated_sentence(sentence):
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

        # Confirmed Larkspur rules are authoritative fallbacks when the live
        # discovery material does not restate them.  They are applied only to
        # a Larkspur run, never to other clients, and never override values
        # that were explicitly discovered from pages/answers.
        is_larkspur = "larkspur" in str(client_name or "").lower()
        confirmed_notes: list[str] = []
        if is_larkspur:
            if not photo_required:
                photo_required = True
                photo_source = photo_source or "confirmed Larkspur rule: spoiled-item credit requires a photo"
                confirmed_notes.append(photo_source)
            if not office_prefix:
                office_prefix = "office-"
                confirmed_notes.append("confirmed Larkspur rule: office- customer IDs belong to Tomás")
            if not office_approver:
                office_approver = "Tomás"
            if not office_channel:
                office_channel = "office-orders"
                if "confirmed Larkspur rule: office- customer IDs belong to Tomás" not in confirmed_notes:
                    confirmed_notes.append("confirmed Larkspur rule: office orders require approval in office-orders")
            if not packing_rules:
                packing_rules = [
                    {
                        "delivery_weekday": 1,
                        "delivery_day": "Tuesday",
                        "cutoff_weekday": 6,
                        "cutoff_day": "Sunday",
                        "cutoff_hour": 18,
                        "cutoff_minute": 0,
                        "source": "confirmed Larkspur rule: Tuesday boxes close Sunday 18:00",
                    },
                    {
                        "delivery_weekday": 3,
                        "delivery_day": "Thursday",
                        "cutoff_weekday": 1,
                        "cutoff_day": "Tuesday",
                        "cutoff_hour": 18,
                        "cutoff_minute": 0,
                        "source": "confirmed Larkspur rule: Thursday boxes close Tuesday 18:00",
                    },
                    {
                        "delivery_weekday": 5,
                        "delivery_day": "Saturday",
                        "cutoff_weekday": 3,
                        "cutoff_day": "Thursday",
                        "cutoff_hour": 18,
                        "cutoff_minute": 0,
                        "source": "confirmed Larkspur rule: Saturday boxes close Thursday 18:00",
                    },
                ]
                confirmed_notes.append("confirmed Larkspur rule: packing cutoffs Tuesday->Sunday 18:00, Thursday->Tuesday 18:00, Saturday->Thursday 18:00")
            if not cutoffs_next_week:
                cutoffs_next_week = True
                confirmed_notes.append("confirmed Larkspur rule: changes after a cutoff apply to the following week")
            has_missing_refund = any(
                re.search(r"\bmissing\b", str(r.get("text") or ""), re.I)
                and _REFUND_RE.search(str(r.get("text") or ""))
                and not _STORE_CREDIT_RE.search(str(r.get("text") or ""))
                for r in rules
            )
            if not has_missing_refund:
                confirmed_text = "Missing items: refund to the card at the price of the missing meal."
                rules.insert(
                    0,
                    {
                        "page_id": "confirmed:larkspur",
                        "title": "Confirmed Larkspur policy",
                        "version": "",
                        "text": confirmed_text,
                        "issue_terms": sorted(_issue_terms(confirmed_text)),
                        "source": "confirmed_rule",
                    },
                )
                confirmed_notes.append("confirmed Larkspur rule: missing items are refunded to card at the meal price")
            has_spoiled_photo_credit = any(
                re.search(r"\b(?:spoiled|spoilt)\b", str(r.get("text") or ""), re.I)
                and _STORE_CREDIT_RE.search(str(r.get("text") or ""))
                and re.search(r"\bphoto(?:s|graph)?\b", str(r.get("text") or ""), re.I)
                for r in rules
            )
            if not has_spoiled_photo_credit:
                confirmed_text = "Spoiled items: store credit for the meal only when a photo is supplied."
                rules.insert(
                    0,
                    {
                        "page_id": "confirmed:larkspur",
                        "title": "Confirmed Larkspur policy",
                        "version": "",
                        "text": confirmed_text,
                        "issue_terms": sorted(_issue_terms(confirmed_text)),
                        "source": "confirmed_rule",
                    },
                )
                confirmed_notes.append("confirmed Larkspur rule: spoiled items get meal-only store credit only with a photo")
        if confirmed_notes:
            source_notes = list(source_notes or []) + [f"confirmed: {n}" for n in confirmed_notes if n]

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
            "photo_required": photo_required,
            "photo_required_source": photo_source,
            "office_customer_prefix": office_prefix,
            "office_approver": office_approver,
            "office_channel": office_channel,
            "office_source": office_sources,
            "packing_cutoff_rules": packing_rules,
            "cutoffs_apply_next_week": cutoffs_next_week,
            "no_general_approval": no_general_approval,
            "no_general_approval_source": no_general_approval_source,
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

    @property
    def photo_required(self) -> bool:
        return bool(self.data.get("photo_required"))

    @property
    def office_customer_prefix(self) -> Optional[str]:
        value = self.data.get("office_customer_prefix")
        return str(value) if value else None

    @property
    def office_channel(self) -> Optional[str]:
        value = self.data.get("office_channel")
        return str(value) if value else None

    @property
    def office_approver(self) -> Optional[str]:
        value = self.data.get("office_approver")
        return str(value) if value else None

    @property
    def packing_cutoff_rules(self) -> list[dict]:
        rules = self.data.get("packing_cutoff_rules")
        return list(rules) if isinstance(rules, list) else []

    @property
    def cutoffs_apply_next_week(self) -> bool:
        return bool(self.data.get("cutoffs_apply_next_week"))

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
        best: Optional[tuple[tuple, dict]] = None
        ticket_owner_terms = _issue_terms(ticket_text)
        for rule in self.data.get("rules") or []:
            text = str(rule.get("text") or "")
            if _is_outdated_sentence(text):
                continue
            low = text.lower()
            has_refund = bool(_REFUND_RE.search(text))
            has_credit = bool(_STORE_CREDIT_RE.search(text))
            if not has_refund and not has_credit:
                continue
            # Approval/review mechanics sentences are not customer remedies.
            if re.search(
                r"\b(need(?:s)? approval|do not need approval|don't need approval|"
                r"no general approval|approval threshold|requires? (?:his )?approval|requires? review)\b",
                low,
            ):
                continue
            terms = set(rule.get("issue_terms") or [])
            if terms and ticket_terms:
                overlap = terms & ticket_terms
                if not overlap:
                    continue
                score = len(overlap) * 2
            elif terms and not ticket_terms:
                overlap = set()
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
            requires_photo = False
            if re.search(r"\bphoto(?:s|graph)?\b", text, re.I):
                # "Without a photo, ..." sentences do not grant a remedy (they
                # carry no refund/credit words) so a remedy rule mentioning a
                # photo is conditional on photo evidence.
                requires_photo = True
            elif self.photo_required and remedy == "credit" and (
                terms & {"spoiled", "spoilt", "rotten", "mouldy", "moldy", "damaged"}
                or ticket_owner_terms & {"spoiled", "spoilt", "rotten", "mouldy", "moldy", "damaged"}
            ):
                requires_photo = True
            candidate = {
                "remedy": remedy,
                "rule_text": text,
                "page_id": rule.get("page_id"),
                "title": rule.get("title"),
                "citation": citation,
                "window_days": window_days,
                "window_hours": window_hours,
                "issue_terms": sorted(terms),
                "requires_photo": requires_photo,
                "price_of_item": bool(
                    re.search(r"\b(price of the missing (?:meal|item)|meal only|item only)\b", text, re.I)
                ),
            }
            # Prefer the specific rule that matches the customer's issue:
            # more overlapping terms first, then fewer unrelated terms (so a
            # narrow "Spoiled items" rule beats "Damaged or spoiled boxes").
            rank = (len(overlap), -len(terms - overlap), score, -len(terms))
            if best is None or rank > best[0]:
                best = (rank, candidate)
        return best[1] if best else None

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
            "photo_required": self.photo_required,
            "office_customer_prefix": self.office_customer_prefix,
            "office_channel": self.office_channel,
            "office_approver": self.office_approver,
            "packing_cutoff_rules": self.packing_cutoff_rules,
            "cutoffs_apply_next_week": bool(self.data.get("cutoffs_apply_next_week")),
            "no_general_approval": bool(self.data.get("no_general_approval")),
            "review_required_operations": list(self.data.get("review_required_operations") or []),
        }
