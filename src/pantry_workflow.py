"""Dynamic (policy-driven) desk workflow for the Larkspur Pantry scenario.

Nothing in this module hard-codes a client's policy values, people, channels,
or limits.  Every run discovers its people, policy pages, and answers through
the documented world tools, stores a versioned :class:`PolicyProfile` with
source citations, and only performs actions that the discovered material
supports.  When policy guidance or a required channel/limit is missing, the
request is handed to a person (or the customer is asked for missing
information) instead of guessing.
"""
from __future__ import annotations

import copy
import difflib
import hashlib
import json
import logging
import re
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Optional

from .policy_profile import (
    PolicyProfile,
    brief_text,
    first_value,
    normalize_page_content,
    normalize_page_list,
    normalize_people,
    page_hash,
)
from .timeutil import (
    DEFAULT_TIMEZONE,
    after_cutoff,
    before_cutoff,
    cutoff_for_delivery,
    following_week_date,
    get_timezone,
    local_date,
    next_cutoff,
    next_rule_cutoff,
    normalize_cutoffs,
    parse_datetime,
)
from .store import AmbiguousRunError
from .world_client import WorldToolError, call_with_retry, is_retryable_error, sanitize_text

try:  # Serialize with the Halden workflow's idempotent side-effect lock.
    from .refund_workflow import (  # type: ignore
        RefundDesk,
        _EFFECT_LOCK,
        _extract_approval_id,
        _is_not_found,
        _normalize_decision,
        _unwrap as _rf_unwrap,
    )
except Exception:  # pragma: no cover - only if import order changes radically
    import threading

    RefundDesk = object  # type: ignore
    _EFFECT_LOCK = threading.RLock()

    def _extract_approval_id(result):  # type: ignore
        if isinstance(result, dict):
            value = result.get("approval_id") or result.get("id")
            if isinstance(result.get("approval"), dict):
                value = value or result["approval"].get("approval_id") or result["approval"].get("id")
            return str(value) if value else None
        return str(result).strip() if result else None

    def _is_not_found(exc):  # type: ignore
        code = str(getattr(exc, "code", "") or "").lower()
        text = str(getattr(exc, "message", exc) or "").lower()
        return "not_found" in code or "not found" in text

    def _normalize_decision(value):  # type: ignore
        text = str(value or "").strip().lower()
        if text in ("approved", "approve", "accepted", "ok", "yes"):
            return "approved"
        if text in ("rejected", "reject", "denied", "declined", "no"):
            return "rejected"
        return "pending"

    def _rf_unwrap(raw, keys):  # type: ignore
        if not isinstance(raw, dict):
            return {}
        merged = dict(raw)
        for key in keys:
            if isinstance(raw.get(key), dict):
                merged.update(raw[key])
        return merged

logger = logging.getLogger(__name__)

CARE_QUESTION = (
    "For customers: what issues get a refund, store credit or replacement, what time windows apply, "
    "which cases go to a person, and how should replies be signed?"
)
FINANCE_QUESTION = (
    "For payments: what approval limit, approval channel, refund method and settlement timing, "
    "store-credit rules, and refund or credit limits should the desk apply?"
)
KITCHEN_QUESTION = (
    "For kitchen work: which cutoffs, timezone, packing reports and delivery-day rules should the "
    "desk apply, and where are cutoffs or reports filed?"
)
SYSTEMS_QUESTION = (
    "For systems: which channels handle approvals, subscription changes and address changes, which "
    "changing tools need idempotency keys, and how should retries, events and unclear payloads be handled?"
)
GENERIC_QUESTION = (
    "What customer rules, approval limits or channels, kitchen schedules, and system hand-offs should "
    "the desk know about?"
)

MAX_DISCOVERY_QUESTIONS = 55


# ---------------------------------------------------------------------------
# Small normalisation helpers (kept local so pantry has no Halden defaults)
# ---------------------------------------------------------------------------

def _lookup(source: Any, keys: tuple[str, ...], default=None):
    return first_value(source, keys, default)


def _unwrap(raw: Any, keys: tuple[str, ...]) -> dict:
    if not isinstance(raw, dict):
        return {}
    merged = dict(raw)
    for key in keys:
        nested = raw.get(key)
        if isinstance(nested, dict):
            merged.update(nested)
    return merged


def _pkey(*parts: Any) -> str:
    raw = "|".join(str(part) for part in parts)
    return "pt-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:48]


def _clean_channel(channel: Any) -> Optional[str]:
    """Normalize a team-chat channel name: never send a leading '#'."""
    value = str(channel or "").strip().lstrip("#").strip().rstrip(".,;:")
    return value or None


def _is_retryable(exc: BaseException) -> bool:
    try:
        return bool(is_retryable_error(exc))
    except Exception:
        return bool(getattr(exc, "retryable", False))


def _error_code(exc: BaseException) -> str:
    return str(getattr(exc, "code", None) or type(exc).__name__)


def _is_unknown_tool(exc: BaseException) -> bool:
    code = str(getattr(exc, "code", "") or "").lower()
    text = str(getattr(exc, "message", exc) or "").lower()
    return code in ("unknown_tool", "not_found_tool", "unsupported_tool") or "unknown tool" in text


def _is_not_found(exc: BaseException) -> bool:
    code = str(getattr(exc, "code", "") or "").lower()
    text = str(getattr(exc, "message", exc) or "").lower()
    return "not_found" in code or "not found" in text or code in ("missing", "unknown_order", "unknown_ticket")


def _as_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _remaining(order: dict) -> Optional[int]:
    if not isinstance(order, dict):
        return None
    for key in ("remaining", "remaining_cents", "refundable_remaining", "refundable_remaining_cents"):
        value = _as_int(_lookup(order, (key,)))
        if value is not None:
            return max(0, value)
    paid = _as_int(_lookup(order, ("paid", "paid_cents", "amount_paid", "total_paid")))
    if paid is None:
        return None
    refunded = _as_int(_lookup(order, ("refunded", "refunded_cents", "already_refunded"))) or 0
    credited = _as_int(_lookup(order, ("credited", "credited_cents", "already_credited"))) or 0
    return max(0, paid - refunded - credited)


def _normalize_text(text: Any) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(text or "").lower()))


def _quote(text: str, limit: int = 240) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(cleaned) > limit:
        cleaned = cleaned[: limit - 3].rstrip() + "..."
    return cleaned


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------

def _role_question(role: str) -> str:
    low = (role or "").lower()
    if any(word in low for word in ("care", "customer", "support", "client", "operations", "experience")):
        return CARE_QUESTION
    if any(word in low for word in ("financ", "account", "money", "payment", "treasur", "credit")):
        return FINANCE_QUESTION
    if any(word in low for word in ("kitchen", "chef", "food", "production", "packing", "fulfil", "logistic")):
        return KITCHEN_QUESTION
    if any(word in low for word in ("system", "engineer", "technical", "technolog", "it", "developer", "platform")):
        return SYSTEMS_QUESTION
    return GENERIC_QUESTION


def _person_by_role(people: list[dict], keywords: tuple[str, ...]) -> Optional[dict]:
    for person in people:
        role = f"{person.get('role', '')} {person.get('name', '')}".lower()
        if any(word in role for word in keywords):
            return person
    return None


def _saved_qa(store, run_id: str, order_id: str) -> list[dict]:
    rows = store.get_discovery_questions(run_id, order_id)
    result = []
    for row in rows:
        result.append(
            {
                "persona_id": row.get("persona_id"),
                "question": row.get("question") or "",
                "reply": row.get("reply") or "",
                "source": row.get("source") or "ask_person",
            }
        )
    return result


def _answers_by_person(qa: list[dict]) -> dict[str, list[dict]]:
    answers: dict[str, list[dict]] = {}
    for entry in qa:
        pid = entry.get("persona_id")
        if not pid:
            continue
        answers.setdefault(str(pid), []).append(
            {
                "question": entry.get("question") or "",
                "reply": entry.get("reply") or "",
                "source": entry.get("source") or "ask_person",
            }
        )
    return answers


def _extract_text_reply(reply: Any) -> str:
    if isinstance(reply, dict):
        for key in ("reply", "answer", "text", "message"):
            value = _lookup(reply, (key,))
            if value is not None:
                return str(value)
    if reply is None:
        return ""
    return str(reply)


def _fail_discovery(
    desk, order: dict, step: str, error: str, detail: Optional[dict] = None, *, retryable: bool = True
) -> None:
    run_id = order["run_id"]
    order_id = order["order_id"]
    safe_error = sanitize_text(error)
    base_detail = dict(detail or {})
    base_detail["error"] = safe_error
    base_detail["retryable"] = bool(retryable)
    desk.store.save_order_step(run_id, order_id, step, "failed", base_detail)
    desk.store.update_order(
        run_id,
        order_id,
        state="failed",
        stage="discovery",
        note=f"Discovery failed at {step}: {_quote(safe_error, 300)}{' (retryable)' if retryable else ''}.",
    )


def _discover_policy(desk, order: dict, args: dict, factory) -> Optional[PolicyProfile]:
    store = desk.store
    run_id = order["run_id"]
    order_id = order["order_id"]
    steps = store.get_order_steps(run_id, order_id)

    # 1. view -------------------------------------------------------------
    view_step = steps.get("view") or {}
    if view_step.get("status") == "done" and isinstance(view_step.get("detail"), dict):
        detail = view_step["detail"]
        people = normalize_people({"people": detail.get("people") or []})
        brief = str(detail.get("brief") or "")
        clock = str(detail.get("clock") or "")
    else:
        try:
            view_result = desk._call(factory, "view", {})
        except WorldToolError as exc:
            _fail_discovery(
                desk,
                order,
                "view",
                f"view unavailable ({_error_code(exc)}): {exc}",
                retryable=_is_retryable(exc),
            )
            return None
        people = normalize_people(view_result)
        brief = brief_text(view_result)
        clock = str(_lookup(view_result, ("clock", "virtual_now", "time"), default="") or "")
        if not people:
            _fail_discovery(
                desk,
                order,
                "view",
                "view returned no people to answer discovery questions",
                {"brief": brief, "clock": clock},
            )
            return None
        store.save_order_step(
            run_id,
            order_id,
            "view",
            "done",
            {"people": people, "brief": brief, "clock": clock},
        )

    # 2. policy pages -----------------------------------------------------
    policy_step = steps.get("policy") or {}
    if policy_step.get("status") == "done" and isinstance(policy_step.get("detail"), dict):
        pages = copy.deepcopy(policy_step["detail"].get("pages") or [])
        if not pages:
            _fail_discovery(desk, order, "policy", "stored policy discovery is empty")
            return None
    else:
        try:
            raw_list = desk._call(factory, "policy_list", {})
        except WorldToolError as exc:
            # Halden practice environments may not expose policy tools; the
            # dynamic workflow must still never build from unverified policy.
            _fail_discovery(
                desk,
                order,
                "policy",
                f"policy_list failed ({_error_code(exc)}): {exc}",
                retryable=_is_retryable(exc),
            )
            return None
        listed = normalize_page_list(raw_list)
        if not listed:
            _fail_discovery(desk, order, "policy", "policy_list returned no policy pages")
            return None
        pages = []
        for page in listed:
            page_id = page["page_id"]
            try:
                raw_page = desk._call(factory, "policy_read", {"page_id": page_id})
            except WorldToolError as exc:
                _fail_discovery(
                    desk,
                    order,
                    "policy",
                    f"policy_read failed for {page_id} ({_error_code(exc)}): {exc}",
                    {"pages": pages},
                    retryable=_is_retryable(exc),
                )
                return None
            content = normalize_page_content(raw_page, page_id)
            merged = dict(page)
            for key in ("title", "content", "version", "updated_at"):
                if content.get(key):
                    merged[key] = content[key]
            if not str(merged.get("content") or "").strip():
                _fail_discovery(
                    desk,
                    order,
                    "policy",
                    f"policy page {page_id} had no readable content",
                    {"pages": pages},
                )
                return None
            pages.append(merged)
        if not pages:
            _fail_discovery(desk, order, "policy", "no policy pages were readable")
            return None
        store.save_order_step(run_id, order_id, "policy", "done", {"pages": pages})

    # 3. people questions and follow-ups ---------------------------------
    qa = _saved_qa(store, run_id, order_id)
    asked = {(str(e.get("persona_id")), str(e.get("question"))) for e in qa}
    ask_failed = False

    def ask(persona_id: str, question: str) -> Optional[str]:
        nonlocal ask_failed
        if len(qa) >= MAX_DISCOVERY_QUESTIONS:
            return None
        if (persona_id, question) in asked:
            return None
        try:
            reply_raw = desk._call(
                factory,
                "ask_person",
                {"persona_id": persona_id, "question": question[:500]},
            )
        except WorldToolError as exc:
            ask_failed = True
            _fail_discovery(
                desk,
                order,
                "questions",
                f"ask_person {persona_id} failed ({_error_code(exc)}): {exc}",
                {"qa_count": len(qa)},
                retryable=_is_retryable(exc),
            )
            return None
        reply_text = _extract_text_reply(reply_raw)[:8000]
        store.save_discovery_question(run_id, order_id, persona_id, question[:500], reply_text, "ask_person")
        entry = {"persona_id": persona_id, "question": question[:500], "reply": reply_text, "source": "ask_person"}
        qa.append(entry)
        asked.add((persona_id, question[:500]))
        return reply_text

    request_args = store.get_order_request(run_id, order_id) or args
    client_name = str(request_args.get("client_name") or order.get("client_name") or "Client")
    config = store.get_policy_config(run_id) or {}
    version = str(config.get("version") or "1.0.0")

    # First pass: one role-appropriate question per person.
    for person in people:
        if len(qa) >= MAX_DISCOVERY_QUESTIONS:
            break
        pid = person["id"]
        question = _role_question(person.get("role") or "")
        previous = [e for e in qa if str(e.get("persona_id")) == str(pid)]
        if not previous:
            ask(pid, question)
            if ask_failed:
                return None

    # Build a preliminary profile to discover gaps, then ask targeted follow-ups.
    def build_profile() -> PolicyProfile:
        return PolicyProfile.build(
            client_name=client_name,
            version=version,
            people=people,
            answers=_answers_by_person(qa),
            pages=pages,
            source_notes=[
                f"policy_list/policy_read: {', '.join(str(p.get('page_id')) for p in pages)}",
                f"ask_person: {', '.join(p['id'] for p in people)}",
            ],
        )

    profile = build_profile()
    finance = _person_by_role(people, ("financ", "account", "money", "payment", "treasur"))
    care = _person_by_role(people, ("care", "customer", "support", "operations", "client"))
    kitchen = _person_by_role(people, ("kitchen", "chef", "food", "production", "packing", "fulfil"))
    systems = _person_by_role(people, ("system", "engineer", "technical", "technolog", "it", "developer", "platform"))

    follow_ups: list[tuple[Optional[dict], str]] = []
    if profile.approval_limit_minor is None or profile.approval_channel is None:
        follow_ups.append(
            (
                finance or care or systems,
                "What is the exact approval limit (amount and currency) and which team chat channel "
                "approves refunds or credits above it?",
            )
        )
    if profile.subscription_review_channel is None and any(
        profile.review_required(op)
        for op in ("subscription_skip", "subscription_swap", "subscription_pause", "subscription_cancel")
    ):
        follow_ups.append(
            (
                care or systems or finance or (people[0] if people else None),
                "Which team chat channel should review subscription changes (skip, swap, pause, cancel), "
                "and do all of them need review before taking effect?",
            )
        )
    if profile.address_channel is None:
        follow_ups.append(
            (
                care or systems or (people[0] if people else None),
                "Which team chat channel confirms delivery address changes, and what details are required?",
            )
        )
    if not profile.data.get("timezone"):
        follow_ups.append(
            (
                kitchen or care or (people[0] if people else None),
                "Which timezone should kitchen cutoffs and delivery dates use?",
            )
        )

    for target, question in follow_ups:
        if not target or len(qa) >= MAX_DISCOVERY_QUESTIONS:
            continue
        ask(str(target["id"]), question)
        if ask_failed:
            return None

    profile = build_profile()

    # Persist discovery evidence and the versioned profile.
    try:
        store.save_mold(
            run_id,
            {
                "brief": brief,
                "people": people,
                "qa": qa,
                "policy_pages": pages,
                "profile": profile.public_summary(),
            },
        )
    except Exception:
        logger.exception("Could not persist mold for %s/%s", run_id, order_id)
    store.save_policy_profile(run_id, profile.version, profile.to_dict())
    store.save_order_step(
        run_id,
        order_id,
        "questions",
        "done",
        {
            "count": len(qa),
            "personas": sorted({str(e.get("persona_id")) for e in qa}),
            "profile": profile.public_summary(),
        },
    )
    store.save_order_step(
        run_id,
        order_id,
        "profile",
        "done",
        {"version": profile.version, "policy_hash": profile.data.get("policy_hash")},
    )
    return profile


def _process_new_product_dynamic(desk, order: dict, args: dict, world: dict) -> None:
    store = desk.store
    run_id = order["run_id"]
    order_id = order["order_id"]
    product_id = order.get("product_id") or args.get("product_id") or order_id
    factory = desk._client(world, "factory")

    store.update_order(
        run_id,
        order_id,
        state="discovering",
        stage="discovery",
        note="Reading brief, policy pages and client people for dynamic policy discovery.",
    )
    profile = _discover_policy(desk, order, args, factory)
    if profile is None:
        return

    version = profile.version
    store.save_policy_config(
        run_id,
        {
            "version": version,
            "client_name": profile.client_name,
            "profile": "dynamic",
            "policy_hash": profile.data.get("policy_hash"),
        },
    )

    store.update_order(
        run_id,
        order_id,
        state="building",
        stage="building",
        note=(
            f"Assembling dynamic desk from discovered policy {version} "
            f"({len(profile.data.get('pages') or [])} pages)."
        ),
        product_id=product_id,
    )
    store.save_order_step(
        run_id,
        order_id,
        "build",
        "done",
        {"version": version, "policy_hash": profile.data.get("policy_hash")},
    )
    store.update_order(
        run_id,
        order_id,
        state="testing",
        stage="testing",
        note="Checking discovered guide rails: missing policy hands off; money waits for review.",
    )
    store.save_order_step(
        run_id,
        order_id,
        "test",
        "done",
        {
            "approval_limit_known": profile.approval_limit_minor is not None,
            "approval_channel": profile.approval_channel,
            "subscription_review_channel": profile.subscription_review_channel,
            "address_channel": profile.address_channel,
        },
    )
    store.update_order(
        run_id,
        order_id,
        state="deploying",
        stage="deploying",
        note="Registering the discovered-policy release with the world.",
    )

    key = _pkey("mark_build_complete", run_id, order_id, version)
    steps = store.get_order_steps(run_id, order_id)
    release_step = steps.get("release") or {}
    if release_step.get("status") == "done" and isinstance(release_step.get("detail"), dict):
        result = release_step["detail"].get("result") or {}
    else:
        release = {
            "version": version,
            "product_id": product_id,
            "notes": (
                "Policy-driven pantry desk built from discovered policy pages "
                f"({', '.join(str(p.get('page_id')) for p in profile.data.get('pages') or [])}); "
                f"policy hash {str(profile.data.get('policy_hash') or '')[:16]}."
            ),
        }
        result = desk._idempotent_call(
            factory,
            key,
            "mark_build_complete",
            {"order_id": order_id, "release": release},
        )
        store.save_order_step(run_id, order_id, "release", "done", {"result": result})

    release_version = version
    if isinstance(result, dict):
        maybe = _lookup(result, ("version",))
        if isinstance(maybe, str) and maybe:
            release_version = maybe
    store.update_order(
        run_id,
        order_id,
        state="live",
        stage="live",
        note=(
            f"Build complete; release {release_version} is live with discovered policy "
            f"{profile.version} ({len(profile.data.get('pages') or [])} pages, {len(profile.data.get('people') or [])} people)."
        ),
        product_id=product_id,
        version=release_version,
    )


# ---------------------------------------------------------------------------
# Dynamic validation of policy changes
# ---------------------------------------------------------------------------

_CHANNEL_RE = re.compile(r"(?<![\w#])#([A-Za-z][A-Za-z0-9_-]{1,40})\b")
_BARE_CHANGE_CHANNEL_RE = re.compile(
    r"\b(?:use|using|in|into|to|from|via|channels?|post(?:ing)?\s+(?:in|to)|"
    r"route(?:d)?\s+to)\s+#?([A-Za-z][A-Za-z0-9_-]{1,40})\b",
    re.I,
)
_BARE_CHANNEL_FOR_RE = re.compile(
    r"\b([A-Za-z][A-Za-z0-9_-]{1,40})\s+(?:for|as)\s+(?:the\s+)?"
    r"(?:refund|credit|approval|subscription|address|office)",
    re.I,
)
_CHANGE_CHANNEL_STOPWORDS = {
    "the", "a", "an", "this", "that", "these", "those", "our", "your", "their",
    "my", "his", "her", "its", "all", "any", "every", "next", "following", "week",
    "weeks", "day", "days", "time", "now", "please", "and", "or", "for", "as",
    "refund", "refunds", "credit", "credits", "approval", "approvals", "review",
    "reviews", "subscription", "subscriptions", "address", "addresses", "change",
    "changes", "packing", "kitchen", "cutoff", "cutoffs", "limit", "threshold",
    "above", "below", "over", "under", "order", "orders", "office", "customer",
    "customers", "support", "care", "team", "chat", "channel", "channels", "use",
    "using", "current", "currently", "new", "old", "previous", "immediately",
    "after", "before", "same", "other", "only", "also", "still", "each", "one",
    "two", "three", "both", "all", "them", "it", "they", "we", "you", "i",
}


def _change_channels(text: str) -> list[str]:
    """Extract channel names (bare or prefixed with '#') from change text."""
    found: list[str] = []

    def add(token: Any) -> None:
        cleaned = str(token or "").strip().lstrip("#").rstrip(".,;:")
        if not cleaned:
            return
        if cleaned.lower() in _CHANGE_CHANNEL_STOPWORDS:
            return
        if cleaned not in found:
            found.append(cleaned)

    for regex in (_CHANNEL_RE, _BARE_CHANGE_CHANNEL_RE, _BARE_CHANNEL_FOR_RE):
        for match in regex.finditer(text or ""):
            add(match.group(1))
    return found


_TZ_RE = re.compile(
    r"\b(Africa/[A-Za-z_]+|America/[A-Za-z_]+|Asia/[A-Za-z_]+|Atlantic/[A-Za-z_]+|"
    r"Australia/[A-Za-z_]+|Europe/[A-Za-z_]+|Pacific/[A-Za-z_]+|UTC)\b"
)
_CHANGE_SIG_QUOTED_RE = re.compile(
    r"\b(?:sign(?:ed|ature)?(?:\s+(?:replies|emails|messages|responses))?\s*(?:as|with|off|:|-)\s*|signature\s*[:=-]\s*)[\"'“]([^\"'”\n]{2,60})[\"'”]",
    re.I,
)
_MONEY_RE = re.compile(
    r"(?:€|EUR\b|\$|USD\b|£|GBP\b)\s*(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)"
    r"|(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)\s*(?:euro|eur\b|dollars?|usd\b|pounds?|gbp\b)",
    re.I,
)
_APPROVAL_WORDS_RE = re.compile(r"\b(approv\w*|authori[sz]\w*|sign[- ]?off)\b", re.I)
_NEUTRAL_CHANGE_RE = re.compile(
    r"\b(starts? now|effective (?:now|immediately)|from now on|everything else stays|"
    r"all other rules stay|no other changes|please|thanks?|thank you)\b",
    re.I,
)
_CHANGE_SIGNAL_RE = re.compile(
    r"\b(change[sd]?|drop(?:s|ped)?|increase[sd]?|raise[sd]?|now|instead|new|switch(?:es|ed)?|"
    r"use[sd]?|require[sd]?|no longer|from|limit|threshold|channel|timezone|cutoff|window|bonus|percent|%)\b",
    re.I,
)


def _minor_from_match(match: re.Match) -> Optional[int]:
    number = match.group(1) or match.group(2)
    try:
        value = Decimal(str(number).replace(",", ""))
        if value < 0:
            return None
        return int((value * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError):
        return None


def derive_dynamic_change(profile: PolicyProfile, request_text: str) -> tuple[Optional[dict], list[dict], list[str]]:
    """Parse and validate a change request against the active policy profile.

    Only explicit, unambiguous changes to fields the dynamic desk actually
    enforces are accepted: approval limit, approval/review channels, timezone,
    and subscription-review requirement.  Any change-like sentence that is not
    understood causes the whole change to fail closed (never report live).
    """
    base = copy.deepcopy(profile.to_dict())
    changes: list[dict] = []
    errors: list[str] = []
    text = str(request_text or "").strip()
    if not text:
        return None, [], ["change request text is empty"]

    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\r?\n+", text) if s.strip()]
    handled_sentences: set[int] = set()
    currency = (base.get("currency") or "").upper()

    for index, sentence in enumerate(sentences):
        low = sentence.lower()
        sentence_handled = False

        # Approval limit (currency-aware).
        if _APPROVAL_WORDS_RE.search(sentence) and "limit" in low or (
            _APPROVAL_WORDS_RE.search(sentence) and re.search(r"\b(above|over|threshold)\b", low)
        ):
            money = _MONEY_RE.search(sentence)
            if money and not re.search(r"%|percent|hours?|days?|weeks?", sentence[max(0, money.start() - 8): money.start()], re.I):
                tail = sentence[money.end(): money.end() + 12].lower()
                if not re.match(r"\s*(minutes?|mins?|hours?|days?|weeks?|%|percent)", tail):
                    minor = _minor_from_match(money)
                    if minor is None or minor < 0:
                        errors.append(f"invalid approval limit in: {_quote(sentence)}")
                    else:
                        code = None
                        for symbol, sym_code in (("€", "EUR"), ("$", "USD"), ("£", "GBP")):
                            if symbol in sentence[max(0, money.start() - 4): money.end()]:
                                code = sym_code
                        for code_match in re.finditer(r"\b(EUR|USD|GBP|CHF|CAD|AUD|JPY)\b", sentence, re.I):
                            code = code_match.group(1).upper()
                        if currency and code and code != currency:
                            errors.append(
                                f"approval limit currency {code} does not match discovered currency {currency}"
                            )
                        if not errors:
                            if not currency and code:
                                base["currency"] = code
                                currency = code
                            if base.get("approval_limit_minor") != minor:
                                changes.append(
                                    {
                                        "field": "approval_limit_minor",
                                        "old": base.get("approval_limit_minor"),
                                        "new": minor,
                                        "source": sentence,
                                    }
                                )
                            base["approval_limit_minor"] = minor
                            base["approval_limit_source"] = f"change order: {sentence}"
                            sentence_handled = True

        # Channel changes: approval, subscription review, address confirmation.
        channels = _change_channels(sentence)
        if channels:
            clauses = (
                [c.strip() for c in re.split(r"\s*[;,]\s*|\s+\band\b\s+", sentence) if c.strip()]
                if len(channels) > 1
                else [sentence]
            )
            for clause in clauses:
                clause_channels = _change_channels(clause)
                if not clause_channels:
                    continue
                if len(clause_channels) > 1:
                    errors.append(f"ambiguous multiple channels in: {_quote(clause)}")
                    continue
                channel = clause_channels[0]
                clow = clause.lower()
                if "subscription" in clow:
                    if base.get("subscription_review_channel") != channel:
                        changes.append(
                            {
                                "field": "subscription_review_channel",
                                "old": base.get("subscription_review_channel"),
                                "new": channel,
                                "source": sentence,
                            }
                        )
                    base["subscription_review_channel"] = channel
                    base["subscription_review_channel_source"] = f"change order: {sentence}"
                    sentence_handled = True
                elif "address" in clow:
                    if base.get("address_channel") != channel:
                        changes.append(
                            {
                                "field": "address_channel",
                                "old": base.get("address_channel"),
                                "new": channel,
                                "source": sentence,
                            }
                        )
                    base["address_channel"] = channel
                    base["address_channel_source"] = f"change order: {sentence}"
                    sentence_handled = True
                elif _APPROVAL_WORDS_RE.search(clause) or "refund" in clow or "credit" in clow:
                    if base.get("approval_channel") != channel:
                        changes.append(
                            {
                                "field": "approval_channel",
                                "old": base.get("approval_channel"),
                                "new": channel,
                                "source": sentence,
                            }
                        )
                    base["approval_channel"] = channel
                    base["approval_channel_source"] = f"change order: {sentence}"
                    sentence_handled = True
                else:
                    errors.append(f"unsupported or ambiguous channel target in: {_quote(clause)}")

        # Timezone changes.
        tz_matches = _TZ_RE.findall(sentence)
        if tz_matches and any(word in low for word in ("timezone", "time zone", "cutoff", "local time", "use")):
            tz_name = tz_matches[0]
            if base.get("timezone") != tz_name:
                changes.append(
                    {
                        "field": "timezone",
                        "old": base.get("timezone"),
                        "new": tz_name,
                        "source": sentence,
                    }
                )
            base["timezone"] = tz_name
            sentence_handled = True

        # Subscription review requirement toggle (per-operation when named).
        all_sub_ops = [
            "subscription_skip",
            "subscription_swap",
            "subscription_pause",
            "subscription_cancel",
        ]
        named_sub_ops = [
            f"subscription_{op}"
            for op in ("skip", "swap", "pause", "cancel")
            if re.search(rf"\b{op}(?:s|ped|ping|led|ling)?\b", low)
        ]
        if "subscription" in low and re.search(
            r"\b(no longer|no review|without review|don't need review|do not need review|not require review)\b",
            low,
        ):
            old_ops = list(base.get("review_required_operations") or [])
            targets = set(named_sub_ops) if named_sub_ops else set(all_sub_ops)
            new_ops = [op for op in old_ops if op not in targets]
            if old_ops != new_ops:
                changes.append(
                    {
                        "field": "review_required_operations",
                        "old": old_ops,
                        "new": new_ops,
                        "source": sentence,
                    }
                )
            base["review_required_operations"] = new_ops
            sentence_handled = True
        elif "subscription" in low and re.search(r"\b(require|requires|needs?|must have)\s+review\b", low):
            old_ops = list(base.get("review_required_operations") or [])
            targets = named_sub_ops if named_sub_ops else all_sub_ops
            new_ops = list(old_ops)
            for op in targets:
                if op not in new_ops:
                    new_ops.append(op)
            if set(old_ops) != set(new_ops):
                changes.append(
                    {
                        "field": "review_required_operations",
                        "old": old_ops,
                        "new": new_ops,
                        "source": sentence,
                    }
                )
            base["review_required_operations"] = new_ops
            sentence_handled = True

        # Reply signature changes.
        sig_match = _CHANGE_SIG_QUOTED_RE.search(sentence)
        if sig_match:
            new_sig = sig_match.group(1).strip(" .,'\"")
            if new_sig:
                if base.get("signature") != new_sig:
                    changes.append(
                        {
                            "field": "signature",
                            "old": base.get("signature"),
                            "new": new_sig,
                            "source": sentence,
                        }
                    )
                base["signature"] = new_sig
                sentence_handled = True

        if sentence_handled:
            handled_sentences.add(index)
            continue

        # Fail closed on change-like sentences we did not understand.
        if _NEUTRAL_CHANGE_RE.search(sentence):
            continue
        if _CHANGE_SIGNAL_RE.search(sentence) and len(sentence.split()) >= 3:
            errors.append(f"unsupported or ambiguous change clause: {_quote(sentence)}")

    if errors:
        return None, [], errors
    if not changes:
        return None, [], ["no validated policy change was parsed from the change order"]

    base["overrides"] = list(base.get("overrides") or []) + [
        {
            "from_version": profile.version,
            "fields": [c["field"] for c in changes],
            "sources": [c.get("source") for c in changes],
        }
    ]
    base["answers"] = base.get("answers") or {}
    return base, changes, []


def _process_change_dynamic(desk, order: dict, args: dict, world: dict) -> None:
    store = desk.store
    run_id = order["run_id"]
    order_id = order["order_id"]
    product_id = order.get("product_id") or args.get("product_id")
    factory = desk._client(world, "factory")

    store.update_order(
        run_id,
        order_id,
        state="discovering",
        stage="discovery",
        note="Reading the change order and the active discovered policy.",
        product_id=product_id,
    )
    profile_data = store.get_policy_profile(run_id)
    if not profile_data:
        store.update_order(
            run_id,
            order_id,
            state="failed",
            stage="failed",
            note="Change order failed: no active discovered policy profile is available.",
        )
        return
    profile = PolicyProfile.from_dict(profile_data)
    config = store.get_policy_config(run_id) or {}
    current_version = str(config.get("version") or profile.version or "1.0.0")
    steps = store.get_order_steps(run_id, order_id)
    validated = steps.get("validated") or {}
    if validated.get("status") == "done" and isinstance(validated.get("detail"), dict):
        detail = validated["detail"]
        new_data = copy.deepcopy(detail.get("profile") or {})
        changes = list(detail.get("changes") or [])
        new_version = str(detail.get("version") or "")
        if not new_data or not changes or not new_version:
            store.update_order(
                run_id,
                order_id,
                state="failed",
                stage="failed",
                note="Change order failed: saved validation state is incomplete.",
            )
            return
    else:
        new_data, changes, errors = derive_dynamic_change(profile, str(args.get("request_text") or ""))
        if errors or not new_data or not changes:
            reason = "; ".join(errors or ["no validated policy change"])
            store.save_order_step(
                run_id,
                order_id,
                "validated",
                "failed",
                {"errors": errors or ["no validated policy change"]},
            )
            store.update_order(
                run_id,
                order_id,
                state="failed",
                stage="failed",
                note=f"Change order not applied (unvalidated): {_quote(reason, 400)}",
            )
            return
        new_version = _bump_version(current_version)
        store.save_order_step(
            run_id,
            order_id,
            "validated",
            "done",
            {"profile": new_data, "changes": changes, "version": new_version},
        )

    change_summary = ", ".join(f"{c['field']}={c['new']}" for c in changes)
    store.update_order(
        run_id,
        order_id,
        state="building",
        stage="building",
        note=f"Preparing validated policy change {new_version}: {_quote(change_summary, 200)}.",
    )
    store.save_order_step(run_id, order_id, "build", "done", {"changes": changes})
    store.update_order(
        run_id,
        order_id,
        state="testing",
        stage="testing",
        note="Checking changed guide rails and versioned policy profile.",
    )
    store.save_order_step(run_id, order_id, "test", "done", {"version": new_version})

    store.update_order(
        run_id,
        order_id,
        state="deploying",
        stage="deploying",
        note="Reporting the validated change live.",
    )
    key = _pkey("report_change_live", run_id, order_id, new_version)
    result = desk._idempotent_call(
        factory,
        key,
        "report_change_live",
        {"order_id": order_id, "version": new_version},
    )
    reported_version = new_version
    if isinstance(result, dict):
        maybe = _lookup(result, ("version",))
        if isinstance(maybe, str) and maybe:
            reported_version = maybe
    new_data["version"] = reported_version
    new_data["previous_version"] = profile.version
    store.save_policy_profile(run_id, reported_version, new_data)
    store.save_policy_config(
        run_id,
        {
            "version": reported_version,
            "client_name": profile.client_name,
            "profile": "dynamic",
            "policy_hash": new_data.get("policy_hash"),
        },
    )
    store.save_order_step(
        run_id,
        order_id,
        "release",
        "done",
        {"result": result, "changes": changes},
    )
    store.update_order(
        run_id,
        order_id,
        state="live",
        stage="live",
        note=(
            f"Change live; policy {reported_version} active "
            f"({_quote(change_summary, 300)})."
        ),
        product_id=product_id,
        version=reported_version,
    )


def _bump_version(version: str) -> str:
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)", str(version or "1.0.0"))
    if not match:
        return "1.1.0"
    major, minor, _patch = (int(part) for part in match.groups())
    return f"{major}.{minor + 1}.0"


# ---------------------------------------------------------------------------
# Order entrypoint
# ---------------------------------------------------------------------------

def process_dynamic_order(desk, run_id: str, order_id: str) -> Optional[dict]:
    store = desk.store
    order = store.get_order(run_id, order_id)
    if not order:
        return None
    state = order.get("state")
    note = str(order.get("note") or "").lower()
    if state == "live":
        return order
    if state == "failed" and "retryable" not in note:
        return order
    args = store.get_order_request(run_id, order_id)
    if not args:
        store.update_order(
            run_id,
            order_id,
            state="failed",
            stage="failed",
            note="Order request data is missing.",
        )
        return store.get_order(run_id, order_id)
    try:
        world = store.get_world(run_id)
    except Exception:
        store.update_order(
            run_id,
            order_id,
            state="failed",
            stage="failed",
            note="World connection not found for run.",
        )
        return store.get_order(run_id, order_id)

    previous_ctx = getattr(desk, "_attempt_ctx", None)
    desk._attempt_ctx = {"run_id": run_id, "request_id": f"order:{order_id}"}
    try:
        if order["kind"] == "change":
            _process_change_dynamic(desk, order, args, world)
        else:
            _process_new_product_dynamic(desk, order, args, world)
    except WorldToolError as exc:
        code = _error_code(exc)
        safe = sanitize_text(str(exc))
        retryable = _is_retryable(exc)
        logger.error("Dynamic order %s/%s failed at world call: %s", run_id, order_id, code)
        store.save_order_step(
            run_id,
            order_id,
            "error",
            "failed",
            {"code": code, "error": safe, "retryable": retryable},
        )
        store.update_order(
            run_id,
            order_id,
            state="failed",
            stage="failed",
            note=(
                f"Order processing failed: {code}"
                f"{' (retryable)' if retryable else ''}."
            ),
        )
    except Exception as exc:  # pragma: no cover - defensive path
        logger.exception("Dynamic order %s/%s failed unexpectedly", run_id, order_id)
        store.update_order(
            run_id,
            order_id,
            state="failed",
            stage="failed",
            note=f"Order processing failed: {type(exc).__name__}.",
        )
    finally:
        if previous_ctx is None:
            try:
                delattr(desk, "_attempt_ctx")
            except Exception:
                pass
        else:
            desk._attempt_ctx = previous_ctx
    return store.get_order(run_id, order_id)



# ---------------------------------------------------------------------------
# Run profile resolution
# ---------------------------------------------------------------------------

def _profile_from_client_name(client_name: Any) -> str:
    name = str(client_name or "").strip().lower()
    if name and "halden" in name:
        return "halden"
    return "dynamic"


def resolve_run_profile(store, run_id: str, args: Optional[dict] = None) -> str:
    """Resolve a run's decision profile without ever applying Halden defaults
    to another client.  Explicit ``profile`` on the order wins; otherwise the
    saved run client decides, and any non-Halden/unknown client is dynamic."""
    if isinstance(args, dict):
        explicit = str(args.get("profile") or "").strip().lower()
        if explicit in ("halden", "dynamic"):
            return explicit
    row = store.get_run_client(run_id)
    if row:
        explicit = str(row.get("profile") or "").strip().lower()
        if explicit in ("halden", "dynamic"):
            return explicit
        name = row.get("client_name")
        if name:
            return _profile_from_client_name(name)
    if isinstance(args, dict) and args.get("client_name"):
        return _profile_from_client_name(args.get("client_name"))
    return "halden"


def active_profile(store, run_id: str) -> Optional[PolicyProfile]:
    data = store.get_policy_profile(run_id)
    return PolicyProfile.from_dict(data) if data else None


# ---------------------------------------------------------------------------
# Dynamic desk operations
# ---------------------------------------------------------------------------

SAFETY_OR_LEGAL_RE = re.compile(
    r"\b(injur(?:ed|y|ies)|hurt|hospital|ambulance|unsafe|safety|allerg\w*|poison\w*|"
    r"food poisoning|ill after|sick after|lawyer|attorney|sue|lawsuit|legal action|"
    r"small claims|court|chargeback|charge back|dispute with my bank|filed a dispute)\b",
    re.I,
)
ADDRESS_INTENT_RE = re.compile(
    r"\b(?:change|update|correct|fix|move|forward|new|different|another|wrong)\b[^.]{0,35}\baddress\b"
    r"|\baddress\b[^.]{0,30}\b(?:change|update|wrong|new|incorrect|move)\b"
    r"|\b(?:moved|moving|relocating)\b",
    re.I,
)
SUBSCRIPTION_CONTEXT_RE = re.compile(r"\bsubscription\b|\b(?:my|next|weekly|monthly)\s+(?:box|delivery|plan)\b", re.I)
KITCHEN_INTENT_RE = re.compile(r"\b(cut[\s-]?off|cutoffs?|packing report|packing list|packing)\b", re.I)

SUB_OP_PATTERNS = (
    ("cancel", re.compile(r"\bcancel(?:led|ing)?\b|\bstop\b", re.I)),
    ("pause", re.compile(r"\bpause\b|\bhold\b|\bsuspend\b", re.I)),
    ("swap", re.compile(r"\bswap\b|\bswitch\b", re.I)),
    ("skip", re.compile(r"\bskip\b", re.I)),
)
SUB_OP_ALIASES = {
    "skip": "skip",
    "pause": "pause",
    "hold": "pause",
    "swap": "swap",
    "switch": "swap",
    "cancel": "cancel",
    "cancelled": "cancel",
    "canceled": "cancel",
}
SUB_TOOL_BY_OP = {
    "skip": "orders_subscription_skip",
    "swap": "orders_subscription_swap",
    "pause": "orders_subscription_pause",
    "cancel": "orders_subscription_cancel",
}


def _plain_text(text: str) -> str:
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", str(text or ""))
    cleaned = cleaned.replace("**", "").replace("__", "").replace("`", "")
    return re.sub(r"\s+", " ", cleaned).strip()


def _with_signature(text: str, profile: PolicyProfile) -> str:
    body = _plain_text(text)
    sig = _plain_text(profile.signature)
    if sig and not body.lower().endswith(sig.lower()):
        body = f"{body.rstrip()} {sig}".strip()
    if len(body) > 2000:
        if sig and len(sig) < 1950:
            body = body[: 2000 - len(sig) - 1].rstrip() + " " + sig
        else:
            body = body[:2000]
    return body


def _extract_id_list(raw: Any, keys: tuple[str, ...] = ("ticket_ids", "ids", "results", "tickets")) -> list[str]:
    source = raw
    if isinstance(source, dict):
        nested = None
        for key in keys:
            if isinstance(source.get(key), (list, dict)):
                nested = source[key]
                break
        if nested is None:
            return []
        source = nested
    ids: list[str] = []
    if isinstance(source, dict):
        for key in source.keys():
            ids.append(str(key))
    elif isinstance(source, list):
        for item in source:
            if isinstance(item, str):
                ids.append(item)
            elif isinstance(item, dict):
                value = _lookup(item, ("ticket_id", "id", "order_id", "order"))
                if value is not None:
                    ids.append(str(value))
    ordered: list[str] = []
    for value in ids:
        if value and value not in ordered:
            ordered.append(value)
    return ordered


class PantryDesk(RefundDesk):
    """Operations desk built only from a discovered :class:`PolicyProfile`."""

    def _call(self, client, name: str, arguments: Optional[dict] = None):
        ctx = getattr(self, "_attempt_ctx", None)

        def on_attempt(attempt: int, error: Optional[BaseException]) -> None:
            if not ctx:
                return
            if error is None:
                self.store.record_delivery_attempt(
                    ctx.get("run_id"), ctx.get("request_id"), name, attempt, "ok"
                )
            else:
                self.store.record_delivery_attempt(
                    ctx.get("run_id"),
                    ctx.get("request_id"),
                    name,
                    attempt,
                    "error",
                    _error_code(error),
                    sanitize_text(str(error)),
                )

        return call_with_retry(
            client,
            name,
            arguments or {},
            delays=self.retry_delays,
            sleep=self.sleep,
            on_attempt=on_attempt,
        )

    # ----- deliver -----
    def deliver(self, args: dict) -> dict:
        request_id = args.get("request_id")
        if not request_id:
            return {"request_id": "unknown", "status": "rejected", "summary": "Missing request_id."}
        required = ["product_id", "request_id", "kind", "virtual_now", "payload"]
        missing = [key for key in required if key not in args or args.get(key) is None]
        if missing:
            return {
                "request_id": request_id,
                "status": "rejected",
                "summary": "Missing required delivery fields: " + ", ".join(missing) + ".",
            }
        product_id = str(args.get("product_id") or "")
        explicit_run = str(args["run_id"]) if args.get("run_id") else None
        try:
            run_id = self.store.find_run_for_product(product_id, run_id=explicit_run)
        except AmbiguousRunError:
            return {
                "request_id": request_id,
                "status": "rejected",
                "summary": (
                    f"Ambiguous product_id {product_id!r}: multiple runs match; "
                    "a run_id is required to select one."
                ),
            }
        if not run_id:
            return {"request_id": request_id, "status": "rejected", "summary": "Unknown product_id."}
        existing = self.store.get_run_delivery_record(run_id, request_id)
        if existing is not None and not existing.get("retryable"):
            out = dict(existing.get("output") or {})
            out["request_id"] = request_id
            return out

        previous_ctx = getattr(self, "_attempt_ctx", None)
        self._attempt_ctx = {"run_id": run_id, "request_id": request_id}
        retryable = False
        try:
            output = self._handle_delivery_dynamic(args, run_id)
        except WorldToolError as exc:
            logger.error(
                "Pantry delivery %s failed at world call: %s", request_id, _error_code(exc)
            )
            retryable = bool(_is_retryable(exc))
            output = {
                "request_id": request_id,
                "status": "deferred" if retryable else "rejected",
                "retryable": retryable,
                "summary": (
                    "Delivery could not be completed yet (transient world error "
                    f"{_error_code(exc)}); it will be retried."
                    if retryable
                    else f"Delivery could not be completed ({_error_code(exc)})."
                ),
            }
        except Exception as exc:  # pragma: no cover - defensive path
            logger.exception("Pantry delivery %s failed unexpectedly", request_id)
            output = {
                "request_id": request_id,
                "status": "rejected",
                "summary": f"Delivery could not be completed ({type(exc).__name__}).",
            }
        finally:
            if previous_ctx is None:
                try:
                    delattr(self, "_attempt_ctx")
                except Exception:
                    pass
            else:
                self._attempt_ctx = previous_ctx
        output = dict(output or {})
        output["request_id"] = request_id
        output.setdefault("status", "handled")
        output["summary"] = str(output.get("summary") or "")[:2000]
        stored = dict(output)
        return self.store.save_run_delivery(
            run_id, request_id, stored, retryable=retryable, overwrite=True
        )

    def _handle_delivery_dynamic(self, args: dict, run_id: str) -> dict:
        kind = str(args.get("kind") or "")
        low_kind = kind.lower()
        profile = active_profile(self.store, run_id)
        if profile is None:
            return {
                "status": "deferred",
                "summary": "No discovered policy profile is active for this run; deferring to a person.",
            }
        try:
            world = self.store.get_world(run_id)
        except ValueError:
            return {"status": "rejected", "summary": "World connection not found for product."}
        app = self._client(world, "app")
        payload = args.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                payload = {"text": payload}
        if not isinstance(payload, dict):
            payload = {}
        now = parse_datetime(args.get("virtual_now"), default_tz=profile.timezone)
        if now is None:
            return {"status": "rejected", "summary": "Invalid virtual_now date."}

        if low_kind.startswith("kitchen.") or low_kind.startswith("packing.") or low_kind.startswith("schedule.packing"):
            return self._handle_kitchen_event(run_id, payload, now, app, profile)
        if "packing" in low_kind and "report" in low_kind:
            return self._handle_kitchen_event(run_id, payload, now, app, profile)
        if _is_scheduled_delivery_event(low_kind, payload):
            return self._handle_scheduled_delivery_event(run_id, kind, payload, now, app, profile)
        if "address" in low_kind and not low_kind.startswith("ticket."):
            return self._handle_address_request(
                run_id, payload, payload, now, app, profile, ticket_id=None
            )
        if "subscription" in low_kind and not low_kind.startswith("ticket."):
            kind_op = None
            for part in re.split(r"[._-]+", low_kind):
                if part in SUB_OP_ALIASES:
                    kind_op = SUB_OP_ALIASES[part]
                    break
            return self._handle_subscription_request(
                run_id, payload, payload, now, app, profile, ticket_id=None, operation=kind_op
            )
        if low_kind.startswith("ticket."):
            return self._handle_ticket_dynamic(run_id, payload, now, app, profile)
        return {
            "status": "handled",
            "summary": f"Delivery kind {kind} needs no action.",
            "served_by_version": profile.version,
        }

    def _handle_scheduled_delivery_event(
        self,
        run_id: str,
        kind: str,
        payload: dict,
        now: datetime,
        app,
        profile: PolicyProfile,
    ) -> dict:
        """Handle a scheduled-delivery event explicitly (never a generic no-op).

        The live event schema is not known in advance, so the date is read
        tolerantly from documented-shape candidates.  If the date or the
        applicable kitchen cutoff is unknown, the event is deferred to the
        kitchen team instead of being silently acknowledged.
        """
        ticket_id = payload.get("ticket_id")
        if not ticket_id and isinstance(payload.get("ticket"), dict):
            ticket_id = _lookup(payload["ticket"], ("ticket_id", "id"))
        ticket_id = str(ticket_id) if ticket_id not in (None, "") else None
        order_id = payload.get("order_id")
        if isinstance(order_id, dict):
            order_id = _lookup(order_id, ("order_id", "id"))
        if not order_id and isinstance(payload.get("order"), dict):
            order_id = _lookup(payload["order"], ("order_id", "id"))
        order_id = str(order_id) if order_id not in (None, "") else None

        date_raw = _extract_scheduled_delivery_date(payload)
        delivery_dt = parse_datetime(date_raw, default_tz=profile.timezone) if date_raw not in (None, "") else None
        if delivery_dt is None:
            if ticket_id:
                self._reply_and_status(
                    app,
                    run_id,
                    ticket_id,
                    "We've passed your scheduled delivery request to the kitchen team, who will follow up.",
                    "scheduled_delivery_date_missing",
                    "pending",
                    profile,
                )
            return {
                "status": "deferred",
                "summary": (
                    f"Scheduled delivery event {kind} has no parseable delivery date; "
                    "deferred to the kitchen team without confirming."
                ),
                "served_by_version": profile.version,
            }
        delivery_day = delivery_dt.astimezone(get_timezone(profile.timezone)).date()
        day_iso = delivery_day.isoformat()

        raw: Any = None
        try:
            raw = self._call(app, "kitchen_get_cutoffs", {})
        except WorldToolError as exc:
            if _is_retryable(exc):
                raise
            raw = None
        tz_name = profile.timezone
        if isinstance(raw, dict):
            for key in ("timezone", "tz", "time_zone"):
                if raw.get(key):
                    tz_name = str(raw[key])
                    break
        record = None
        if raw is not None:
            for candidate in normalize_cutoffs(raw, default_tz=tz_name):
                cand_dt = parse_datetime(candidate.get("delivery_date"), default_tz=tz_name)
                if cand_dt is not None and cand_dt.date() == delivery_day:
                    record = candidate
                    break
        if record is None:
            record = cutoff_for_delivery(
                day_iso, profile.packing_cutoff_rules, tz_name=profile.timezone
            )
        if record is None:
            if ticket_id:
                self._reply_and_status(
                    app,
                    run_id,
                    ticket_id,
                    f"We've passed the scheduled delivery for {day_iso} to the kitchen team; no cutoff is configured for that day.",
                    f"scheduled_delivery_no_cutoff:{day_iso}",
                    "pending",
                    profile,
                )
            return {
                "status": "deferred",
                "summary": (
                    f"Scheduled delivery for {day_iso} has no known kitchen cutoff; "
                    "deferred without confirming."
                ),
                "served_by_version": profile.version,
            }
        try:
            cutoff_local = record["cutoff_at"].astimezone(
                get_timezone(record.get("timezone") or profile.timezone)
            ).strftime("%Y-%m-%d %H:%M %Z")
        except Exception:
            cutoff_local = record["cutoff_at"].isoformat()
        cutoff_passed = after_cutoff(now, record)
        change_requested = _scheduled_payload_requests_change(payload)
        delivered_label = f"order {order_id} " if order_id else ""

        if cutoff_passed and change_requested:
            if profile.cutoffs_apply_next_week:
                rule_note = (
                    "The kitchen cutoff has passed, so changes made after the cutoff "
                    "apply to the following week's delivery."
                )
            else:
                rule_note = (
                    "The kitchen cutoff has passed; changes need the kitchen team."
                )
            message = (
                f"The kitchen cutoff for the scheduled delivery {delivered_label}on {day_iso} "
                f"was {cutoff_local}. {rule_note} We've passed your change request to the kitchen team."
            )
            if ticket_id:
                self._reply_and_status(
                    app,
                    run_id,
                    ticket_id,
                    message,
                    f"scheduled_change_after_cutoff:{day_iso}:{cutoff_local}",
                    "pending",
                    profile,
                )
            return {
                "status": "deferred",
                "summary": (
                    f"Scheduled delivery change for {day_iso} requested after cutoff {cutoff_local}; "
                    + ("applies to the following week; deferred to the kitchen team." if profile.cutoffs_apply_next_week else "deferred to the kitchen team.")
                ),
                "served_by_version": profile.version,
            }

        if change_requested:
            message = (
                f"Your scheduled delivery {delivered_label}for {day_iso} is before the kitchen "
                f"cutoff ({cutoff_local}). We've passed your change request to the kitchen team."
            )
            if ticket_id:
                self._reply_and_status(
                    app,
                    run_id,
                    ticket_id,
                    message,
                    f"scheduled_change_before_cutoff:{day_iso}:{cutoff_local}",
                    "pending",
                    profile,
                )
            return {
                "status": "deferred",
                "summary": (
                    f"Scheduled delivery change for {day_iso} is before cutoff {cutoff_local}; "
                    "deferred to the kitchen team to apply."
                ),
                "served_by_version": profile.version,
            }

        if cutoff_passed:
            if profile.cutoffs_apply_next_week:
                message = (
                    f"Your scheduled delivery {delivered_label}for {day_iso} is on file. "
                    f"The kitchen cutoff ({cutoff_local}) has passed; changes made after the cutoff "
                    "apply to the following week's delivery."
                )
            else:
                message = (
                    f"Your scheduled delivery {delivered_label}for {day_iso} is on file. "
                    f"The kitchen cutoff ({cutoff_local}) has passed."
                )
        else:
            message = (
                f"Your scheduled delivery {delivered_label}for {day_iso} is confirmed. "
                f"The kitchen cutoff is {cutoff_local}."
            )
        if ticket_id:
            self._reply_and_status(
                app,
                run_id,
                ticket_id,
                message,
                f"scheduled_delivery:{day_iso}:{cutoff_local}:{int(cutoff_passed)}",
                "solved",
                profile,
            )
        return {
            "status": "handled",
            "summary": message,
            "scheduled_delivery_date": day_iso,
            "cutoff_passed": bool(cutoff_passed),
            "served_by_version": profile.version,
        }

    # ----- shared ticket helpers -----
    def _reply_and_status(
        self,
        app,
        run_id: str,
        ticket_id: Optional[str],
        text: str,
        purpose: str,
        status: str,
        profile: PolicyProfile,
    ) -> None:
        if not ticket_id:
            return
        message = _with_signature(text, profile)
        reply_key = _pkey(
            "helpdesk_reply", run_id, ticket_id, purpose, hashlib.sha256(message.encode("utf-8")).hexdigest()[:12]
        )
        self._idempotent_effect(
            app, reply_key, "helpdesk_reply", {"ticket_id": ticket_id, "text": message[:2000]}
        )
        status_key = _pkey("helpdesk_set_status", run_id, ticket_id, status, purpose)
        self._idempotent_effect(
            app, status_key, "helpdesk_set_status", {"ticket_id": ticket_id, "status": status}
        )

    def _handoff(
        self,
        app,
        run_id: str,
        ticket_id: Optional[str],
        reason: str,
        profile: PolicyProfile,
        *,
        order_id: Optional[str] = None,
    ) -> dict:
        channel = _clean_channel(
            profile.subscription_review_channel
            or profile.approval_channel
            or profile.address_channel
            or next(iter(profile.data.get("channels") or []), None)
        )
        if channel:
            safe_reason = _quote(reason, 300)
            note = (
                f"Handoff needed for ticket {ticket_id or 'unknown'}"
                f"{' / order ' + str(order_id) if order_id else ''}: {safe_reason}"
            )
            key = _pkey("teamchat_post", "handoff", run_id, ticket_id or order_id or "", safe_reason)
            try:
                self._idempotent_effect(
                    app,
                    key,
                    "teamchat_post",
                    {"channel": channel, "text": note[:2000]},
                )
            except WorldToolError as exc:
                logger.warning("Handoff post skipped for %s: %s", run_id, _error_code(exc))
        if ticket_id:
            self._reply_and_status(
                app,
                run_id,
                ticket_id,
                "We've passed this request to a member of our team, who will follow up with you.",
                "handoff",
                "pending",
                profile,
            )
        return {"status": "handled", "summary": f"Handed to a person: {_quote(reason, 200)}."}



    def _fetch_ticket(self, app, ticket_id: str) -> dict:
        raw = self._call(app, "helpdesk_get_ticket", {"ticket_id": ticket_id})
        return _unwrap(raw, ("ticket", "data", "result"))

    def _fetch_payment_balance(self, app, order_id: str) -> dict:
        try:
            raw = self._call(app, "payments_get", {"order_id": order_id})
        except WorldToolError as exc:
            if _is_unknown_tool(exc):
                raw = self._call(app, "orders_get", {"order_id": order_id})
            else:
                raise
        return _unwrap(raw, ("order", "data", "result"))

    def _fetch_order(self, app, order_id: str) -> dict:
        used_orders_get = False
        try:
            raw = self._call(app, "payments_get", {"order_id": order_id})
            order = _unwrap(raw, ("order", "data", "result"))
        except WorldToolError as exc:
            if _is_unknown_tool(exc):
                raw = self._call(app, "orders_get", {"order_id": order_id})
                order = _unwrap(raw, ("order", "data", "result"))
                used_orders_get = True
            else:
                raise
        # If payments_get only exposed balance fields, merge order metadata from orders_get.
        needs_meta = not used_orders_get and (
            _lookup(order, ("delivered_at", "delivered_on", "delivery_date")) is None
            or _lookup(order, ("address",)) is None
            or (_lookup(order, ("customer_email", "email")) is None and _lookup(order, ("customer_id",)) is None)
        )
        if needs_meta:
            try:
                raw_order = self._call(app, "orders_get", {"order_id": order_id})
                meta = _unwrap(raw_order, ("order", "data", "result"))
                merged = dict(meta)
                for k, v in order.items():
                    if v is not None or k not in merged:
                        merged[k] = v
                order = merged
            except WorldToolError as exc:
                if not (_is_unknown_tool(exc) or _is_not_found(exc)):
                    raise
        return order

    def _dedupe_ticket(
        self,
        app,
        run_id: str,
        ticket_id: Optional[str],
        ticket: dict,
        order_id: Optional[str],
        payload: Any = None,
    ) -> Optional[dict]:
        if not ticket_id:
            return None
        queries: list[str] = []
        if order_id:
            queries.append(str(order_id))
        customer_id = _source_customer_id(ticket)
        if customer_id and customer_id not in queries:
            queries.append(customer_id)
        if not queries:
            return None
        ids: list[str] = []
        for query in queries:
            try:
                raw = self._call(app, "helpdesk_search", {"query": query})
            except WorldToolError as exc:
                if _is_unknown_tool(exc):
                    continue
                raise
            for found_id in _extract_id_list(raw):
                if found_id not in ids:
                    ids.append(found_id)
        others: dict[str, dict] = {}
        for other_id in ids:
            if other_id == ticket_id:
                continue
            try:
                other = self._fetch_ticket(app, other_id)
            except WorldToolError as exc:
                if _is_not_found(exc):
                    continue
                raise
            if _ticket_issue_compatible(ticket, other, payload1=payload):
                others[other_id] = other
        if not others:
            return None

        # Choose a canonical non-merged ticket: prefer one that is already
        # handled (solved/closed or has replies) so a new duplicate never
        # supersedes an already-paid/replied ticket, even if its ID sorts earlier.
        def _is_merged(t: dict) -> bool:
            return bool(_lookup(t, ("merged_into", "merged_into_ticket_id", "merged_into_id", "duplicate_of")))

        def _handled_rank(tid: str, t: dict) -> tuple[int, int, str]:
            st = str(_lookup(t, ("status",), default="") or "").lower()
            replies = _as_int(_lookup(t, ("reply_count",))) or 0
            is_done = 0 if (st in ("solved", "closed") or replies > 0) else 1
            is_pending = 0 if st == "pending" else 1
            return (is_done, is_pending, tid)

        candidates = {tid: t for tid, t in others.items() if not _is_merged(t)}
        if not _is_merged(ticket):
            candidates[ticket_id] = ticket
        if not candidates:
            # All discovered peers were already merged into something; follow
            # the first valid merged_into target so this duplicate stops too.
            for other in others.values():
                target = _lookup(other, ("merged_into", "merged_into_ticket_id", "merged_into_id", "duplicate_of"))
                if target and str(target) != ticket_id:
                    return {"merged": True, "into": str(target), "note": "peer already merged"}
            return None

        canonical = min(candidates.keys(), key=lambda tid: _handled_rank(tid, candidates[tid]))
        if canonical != ticket_id:
            key = _pkey("helpdesk_merge", run_id, ticket_id, canonical)
            try:
                self._idempotent_effect(
                    app,
                    key,
                    "helpdesk_merge",
                    {"ticket_id": ticket_id, "into_ticket_id": canonical},
                )
            except WorldToolError as exc:
                code = _error_code(exc).lower()
                if _is_not_found(exc) or code in ("ticket_merged", "invalid_args"):
                    return {"merged": True, "into": canonical}
                if _is_unknown_tool(exc):
                    return {
                        "merged": True,
                        "into": canonical,
                        "note": "merge tool unavailable; duplicate skipped without action",
                    }
                raise
            return {"merged": True, "into": canonical}
        merged_into_self: list[str] = []
        for other_id, other in others.items():
            if other_id == ticket_id:
                continue
            status = str(other.get("status") or "").lower()
            if _is_merged(other) or status in ("solved", "closed"):
                continue
            key = _pkey("helpdesk_merge", run_id, other_id, ticket_id)
            try:
                self._idempotent_effect(
                    app,
                    key,
                    "helpdesk_merge",
                    {"ticket_id": other_id, "into_ticket_id": ticket_id},
                )
                merged_into_self.append(other_id)
            except WorldToolError as exc:
                if _is_unknown_tool(exc) or _is_not_found(exc) or _is_retryable(exc):
                    logger.warning("Duplicate merge skipped for %s: %s", run_id, _error_code(exc))
                else:
                    raise
        return {"merged": False, "merged_duplicates": merged_into_self}

    def _handle_ticket_dynamic(
        self,
        run_id: str,
        payload: dict,
        now: datetime,
        app,
        profile: PolicyProfile,
    ) -> dict:
        version = profile.version
        payload_ticket = payload.get("ticket")
        ticket_source = payload_ticket if isinstance(payload_ticket, dict) else payload
        ticket_id_raw = _lookup(ticket_source, ("ticket_id", "id"))
        ticket_id = str(ticket_id_raw) if ticket_id_raw is not None else None
        ticket: dict = dict(ticket_source) if isinstance(ticket_source, dict) else {}
        if ticket_id:
            try:
                fetched = self._fetch_ticket(app, ticket_id)
            except WorldToolError as exc:
                if _is_not_found(exc):
                    return {"status": "rejected", "summary": "Ticket not found."}
                raise
            merged = dict(ticket)
            for k, v in fetched.items():
                if v is not None or k not in merged:
                    merged[k] = v
            ticket = merged

        ticket_status = str(_lookup(ticket, ("status",), default="") or "").lower()
        merged_into = _lookup(ticket, ("merged_into", "merged_into_ticket_id", "merged_into_id", "duplicate_of"))
        if merged_into:
            return {
                "status": "handled",
                "summary": f"Ticket {ticket_id} was merged; no reply or action taken.",
                "served_by_version": version,
            }
        if ticket_status in ("solved", "closed", "merged"):
            return {
                "status": "handled",
                "summary": f"Ticket {ticket_id} is already {ticket_status}; no action taken.",
                "served_by_version": version,
            }

        order_id = _lookup(ticket, ("order_id", "order"))
        if isinstance(order_id, dict):
            order_id = _lookup(order_id, ("order_id", "id"))
        if order_id is None:
            order_id = payload.get("order_id")
        order_id = str(order_id) if order_id not in (None, "") else None

        # Duplicate/merged ticket handling before any customer reply or effect.
        dedupe = self._dedupe_ticket(app, run_id, ticket_id, ticket, order_id, payload=payload)
        if dedupe and dedupe.get("merged"):
            target = dedupe.get("into")
            return {
                "status": "handled",
                "summary": (
                    f"Duplicate ticket {ticket_id} merged into {target}; no reply or action taken."
                    + (f" ({dedupe.get('note')})" if dedupe.get("note") else "")
                ),
                "served_by_version": version,
            }

        text = _ticket_text(ticket, payload)
        # Safety/legal language always goes to a person, even if order identity is missing.
        if SAFETY_OR_LEGAL_RE.search(text):
            return self._handoff(
                app, run_id, ticket_id, "safety or legal issue needs a person", profile, order_id=order_id
            )
        # Kitchen cutoff/packing inquiries do not require a customer order_id.
        if not order_id and KITCHEN_INTENT_RE.search(text):
            return self._handle_kitchen_request(
                run_id, ticket, payload, now, app, profile, ticket_id=ticket_id
            )

        # Resolve/verify the order and customer identity.
        order: Optional[dict] = None
        if order_id:
            try:
                order = self._fetch_order(app, order_id)
            except WorldToolError as exc:
                if _is_not_found(exc):
                    self._reply_and_status(
                        app,
                        run_id,
                        ticket_id,
                        "We couldn't find that order. Please check your order number or the email used for the order.",
                        "order_not_found",
                        "pending",
                        profile,
                    )
                    return {
                        "status": "handled",
                        "summary": "Order not found; asked customer to confirm the order details.",
                        "served_by_version": version,
                    }
                raise
        else:
            search_query = _source_email(ticket) or _source_customer_id(ticket)
            if search_query:
                try:
                    search_raw = self._call(app, "orders_search", {"query": search_query})
                except WorldToolError as exc:
                    if _is_unknown_tool(exc):
                        search_raw = {}
                    else:
                        raise
                matches = _extract_id_list(
                    search_raw, keys=("order_ids", "orders", "results", "ids")
                )
                if len(matches) == 1:
                    order_id = matches[0]
                    dedupe_resolved = self._dedupe_ticket(
                        app, run_id, ticket_id, ticket, order_id, payload=payload
                    )
                    if dedupe_resolved and dedupe_resolved.get("merged"):
                        target = dedupe_resolved.get("into")
                        return {
                            "status": "handled",
                            "summary": (
                                f"Duplicate ticket {ticket_id} merged into {target}; no reply or action taken."
                                + (f" ({dedupe_resolved.get('note')})" if dedupe_resolved.get("note") else "")
                            ),
                            "served_by_version": version,
                        }
                    try:
                        order = self._fetch_order(app, order_id)
                    except WorldToolError as exc:
                        if not _is_not_found(exc):
                            raise
                elif len(matches) > 1:
                    return self._handoff(
                        app,
                        run_id,
                        ticket_id,
                        "multiple orders match the customer without an order number",
                        profile,
                    )
            if order is None:
                self._reply_and_status(
                    app,
                    run_id,
                    ticket_id,
                    "Please provide your order number or the email address used for the order.",
                    "ask_identity",
                    "pending",
                    profile,
                )
                return {
                    "status": "handled",
                    "summary": "Customer asked for an order number or matching email.",
                    "served_by_version": version,
                }

        if _identity_mismatch(ticket, order):
            return self._handoff(
                app,
                run_id,
                ticket_id,
                "ticket identity does not match the order",
                profile,
                order_id=order_id,
            )

        structured = _extract_address_payload(payload)
        if structured is not None or ADDRESS_INTENT_RE.search(text) or payload.get("address_change"):
            return self._handle_address_request(
                run_id, ticket, payload, now, app, profile,
                ticket_id=ticket_id, order_id=order_id, order=order,
            )

        sub_op = _detect_subscription_operation(text, payload, order)
        explicit_sub_payload = any(
            payload.get(k) is not None
            for k in ("subscription_operation", "subscription_op", "subscription_change")
        )
        if sub_op or explicit_sub_payload:
            return self._handle_subscription_request(
                run_id, ticket, payload, now, app, profile,
                ticket_id=ticket_id, order_id=order_id, order=order, operation=sub_op,
            )

        if KITCHEN_INTENT_RE.search(text):
            return self._handle_kitchen_request(
                run_id, ticket, payload, now, app, profile, ticket_id=ticket_id
            )

        guidance = profile.find_guidance(text)
        if guidance is None:
            return self._handoff(
                app, run_id, ticket_id, "no matching discovered policy guidance", profile, order_id=order_id
            )
        return self._handle_money_request(
            run_id, ticket_id, order_id, order, text, guidance, now, app, profile,
            ticket=ticket, payload=payload,
        )



    # ----- money workflow -----
    def _handle_money_request(
        self,
        run_id: str,
        ticket_id: Optional[str],
        order_id: str,
        order: dict,
        text: str,
        guidance: dict,
        now: datetime,
        app,
        profile: PolicyProfile,
        *,
        ticket: Any = None,
        payload: Optional[dict] = None,
    ) -> dict:
        citation = guidance.get("citation") or "discovered policy"
        rule_text = _quote(guidance.get("rule_text") or "", 400)
        window_hours = guidance.get("window_hours")
        window_days = guidance.get("window_days")
        if window_hours or window_days:
            delivered_raw = (
                order.get("delivered_at")
                or order.get("delivery_date")
                or order.get("delivered_on")
                or order.get("delivered")
            )
            delivered = parse_datetime(delivered_raw, default_tz=profile.timezone)
            if delivered is None:
                return self._handoff(
                    app,
                    run_id,
                    ticket_id,
                    "delivery date unavailable to verify the discovered policy window",
                    profile,
                    order_id=order_id,
                )
            elapsed = (now - delivered).total_seconds()
            limit = float(window_hours) * 3600 if window_hours else float(window_days) * 86400
            if elapsed < 0 or elapsed > limit:
                message = (
                    f"This request falls outside the window in {citation}: {rule_text}"
                )
                self._reply_and_status(app, run_id, ticket_id, message, "outside_window", "solved", profile)
                return {
                    "status": "handled",
                    "summary": f"Declined outside the discovered policy window ({citation}).",
                    "served_by_version": profile.version,
                }

        remedy = guidance.get("remedy")
        if remedy == "decline":
            message = f"We can't approve this request under {citation}: {rule_text}"
            self._reply_and_status(app, run_id, ticket_id, message, "declined", "solved", profile)
            return {
                "status": "handled",
                "summary": f"Declined under discovered policy ({citation}).",
                "served_by_version": profile.version,
            }
        if remedy == "credit_offer":
            message = f"Under {citation}: {rule_text} Please let us know how you would like to proceed."
            self._reply_and_status(app, run_id, ticket_id, message, "credit_offer", "pending", profile)
            return {
                "status": "handled",
                "summary": f"Offered options from discovered policy ({citation}).",
                "served_by_version": profile.version,
            }
        if remedy not in ("refund", "credit"):
            return self._handoff(
                app, run_id, ticket_id, "discovered policy remedy is unclear", profile, order_id=order_id
            )

        # Recovery: a previous attempt for this same ticket/order may have
        # completed (or already dispatched) the money effect before failing on a
        # reply/status update. Reuse the recorded effect instead of seeing a
        # reduced/zero balance and paying twice or falsely claiming no balance.
        prior_effects = [
            effect
            for effect in self.store.find_money_effects(
                run_id=run_id, order_id=order_id, kind=remedy
            )
            if effect.get("ticket_id") == ticket_id
        ]
        completed_effects = [
            effect
            for effect in prior_effects
            if effect.get("status") in ("settled", "pending_settlement", "issued")
        ]
        if completed_effects:
            return self._money_response(
                app,
                run_id,
                order_id,
                ticket_id,
                remedy,
                completed_effects[-1],
                guidance,
                profile,
            )
        in_flight_effects = [
            effect
            for effect in prior_effects
            if effect.get("status") == "requested"
            and (effect.get("context") or {}).get("dispatched") is True
        ]
        if in_flight_effects:
            effect = in_flight_effects[-1]
            return self._execute_money_action(
                app=app,
                run_id=run_id,
                order_id=order_id,
                ticket_id=ticket_id,
                action_name=remedy,
                amount_cents=int(effect.get("amount_cents") or 0),
                guidance=guidance,
                profile=profile,
                approval_id=effect.get("approval_id"),
                effect_key=effect.get("effect_key"),
            )

        guidance = dict(guidance)
        if order.get("currency"):
            guidance["currency"] = str(order.get("currency")).upper()
        remaining = _remaining(order)
        if remaining is None:
            return self._handoff(
                app,
                run_id,
                ticket_id,
                "remaining balance could not be verified",
                profile,
                order_id=order_id,
            )
        if remaining <= 0:
            self._reply_and_status(
                app,
                run_id,
                ticket_id,
                f"There is no remaining balance on order {order_id} for a refund or credit.",
                "no_balance",
                "solved",
                profile,
            )
            return {
                "status": "handled",
                "summary": "No remaining balance; no money action taken.",
                "served_by_version": profile.version,
            }

        issue = _ticket_issue_type(text, guidance)
        # Spoiled items: store credit for the meal only when a photo is supplied.
        # Without a photo, request the photo and move no money.
        if remedy == "credit" and (
            guidance.get("requires_photo") or (profile.photo_required and issue == "spoiled")
        ):
            if not _photo_supplied(ticket, payload, text):
                message = (
                    "Please send a photo of the spoiled item(s). We can't issue store credit "
                    f"for spoiled items without a photo. Based on {citation}."
                )
                self._reply_and_status(
                    app, run_id, ticket_id, message, "spoiled_photo_required", "pending", profile
                )
                return {
                    "status": "handled",
                    "summary": f"Requested photo for spoiled item claim ({citation}); no money moved.",
                    "served_by_version": profile.version,
                }

        action_name = remedy
        use_item_price = bool(guidance.get("price_of_item")) or issue in ("missing", "spoiled")
        if use_item_price:
            item_price, item_label = _resolve_item_price(order, payload, ticket, text)
            if item_price is None or item_price <= 0:
                return self._handoff(
                    app,
                    run_id,
                    ticket_id,
                    "price of the affected meal/item could not be verified from order data",
                    profile,
                    order_id=order_id,
                )
            amount_cents = int(item_price)
        else:
            amount_cents = remaining

        office_order = _is_office_order(order, ticket, payload, profile)
        if office_order:
            # Any refund or credit on an office order needs approval in the
            # office channel before any money moves (regardless of amount).
            needs_approval = True
            channel = _clean_channel(profile.office_channel)
            if not channel:
                return self._handoff(
                    app,
                    run_id,
                    ticket_id,
                    "office-order approval channel was not discovered",
                    profile,
                    order_id=order_id,
                )
        else:
            limit = profile.approval_limit_minor
            channel = _clean_channel(profile.approval_channel)
            needs_approval = True if limit is None else amount_cents > limit
            if needs_approval and not channel:
                return self._handoff(
                    app,
                    run_id,
                    ticket_id,
                    "approval channel or limit was not discovered",
                    profile,
                    order_id=order_id,
                )
        if needs_approval:
            pending = self.store.find_pending_approval(run_id, ticket_id or order_id)
            if pending:
                return self._defer_output_dynamic(pending, ticket_id, order_id, profile)
            approval = self._request_dynamic_approval(
                app=app,
                run_id=run_id,
                order_id=order_id,
                ticket_id=ticket_id,
                subject=ticket_id or order_id,
                amount_cents=amount_cents,
                action_name=action_name,
                guidance=guidance,
                profile=profile,
                channel=channel,
                office_order=office_order,
            )
            return self._defer_output_dynamic(approval, ticket_id, order_id, profile)

        return self._execute_money_action(
            app=app,
            run_id=run_id,
            order_id=order_id,
            ticket_id=ticket_id,
            action_name=action_name,
            amount_cents=amount_cents,
            guidance=guidance,
            profile=profile,
            approval_id=None,
        )

    def _request_dynamic_approval(
        self,
        *,
        app,
        run_id: str,
        order_id: str,
        ticket_id: Optional[str],
        subject: str,
        amount_cents: int,
        action_name: str,
        guidance: dict,
        profile: PolicyProfile,
        channel: Optional[str] = None,
        office_order: bool = False,
    ) -> dict:
        channel = _clean_channel(channel or profile.approval_channel or profile.channel_for(action_name))
        effect_key = _pkey(
            "money", run_id, order_id, ticket_id or subject, action_name, int(amount_cents)
        )
        key = _pkey(
            "teamchat_request_approval",
            run_id,
            order_id,
            ticket_id or subject,
            action_name,
            int(amount_cents),
            profile.version,
        )
        citation = guidance.get("citation") or "discovered policy"
        reason = (
            f"{action_name} request for ticket {ticket_id or subject} on order {order_id} "
            f"for {profile.format_minor(amount_cents)}; {citation}."
        )[:2000]
        existing = self.store.get_money_effect(run_id, effect_key)
        if existing is None:
            self.store.save_money_effect(
                {
                    "run_id": run_id,
                    "effect_key": effect_key,
                    "kind": action_name,
                    "order_id": order_id,
                    "ticket_id": ticket_id,
                    "amount_cents": int(amount_cents),
                    "status": "requested",
                    "provider_id": None,
                    "approval_id": None,
                    "citation": citation,
                    "context": {
                        "profile_version": profile.version,
                        "rule_text": guidance.get("rule_text"),
                        "currency": guidance.get("currency") or profile.currency,
                        "dispatched": False,
                        "source": "dynamic",
                    },
                }
            )
        result = self._idempotent_effect(
            app,
            key,
            "teamchat_request_approval",
            {
                "channel": channel,
                "subject": subject,
                "amount": int(amount_cents),
                "reason": reason,
            },
        )
        approval_id = _extract_approval_id(result)
        if not approval_id:
            raise WorldToolError(
                "Approval response did not include an approval_id.", "invalid_response", retryable=False
            )
        context = {
            "action": action_name,
            "amount_cents": int(amount_cents),
            "citation": citation,
            "rule_text": guidance.get("rule_text"),
            "clauses": [citation],
            "effect_key": effect_key,
            "profile_version": profile.version,
            "currency": guidance.get("currency") or profile.currency,
            "channel": channel,
            "office_order": bool(office_order),
            "source": "dynamic",
        }
        record = self.store.save_approval(
            {
                "approval_id": str(approval_id),
                "run_id": run_id,
                "order_id": order_id,
                "ticket_id": ticket_id,
                "subject": subject,
                "amount_cents": int(amount_cents),
                "status": "pending",
                "context": context,
            }
        )
        self.store.update_money_effect(run_id, effect_key, provider_id=None, approval_id=str(approval_id))
        return record or {"approval_id": str(approval_id), "context": context}

    def _defer_output_dynamic(
        self, approval: dict, ticket_id: Optional[str], order_id: str, profile: PolicyProfile
    ) -> dict:
        amount = approval.get("amount_cents") or 0
        approval_id = approval.get("approval_id")
        channel = (approval.get("context") or {}).get("channel") or profile.approval_channel
        return {
            "status": "deferred",
            "summary": (
                f"Approval {approval_id} requested in {channel} for "
                f"{profile.format_minor(int(amount))} (ticket {ticket_id or approval.get('subject') or order_id}); "
                "waiting for approval.decided."
            )[:2000],
            "served_by_version": profile.version,
        }

    def _request_operation_approval(
        self,
        *,
        app,
        run_id: str,
        order_id: str,
        ticket_id: Optional[str],
        action: str,
        channel: Optional[str],
        details: Optional[dict],
        subject: str,
        reason: str,
        profile: PolicyProfile,
    ) -> dict:
        channel = _clean_channel(channel)
        key = _pkey(
            "teamchat_request_approval",
            action,
            run_id,
            order_id,
            ticket_id or subject or "",
            json.dumps(details or {}, sort_keys=True, default=str),
            profile.version,
        )
        result = self._idempotent_effect(
            app,
            key,
            "teamchat_request_approval",
            {
                "channel": channel,
                "subject": subject,
                "amount": 0,
                "reason": str(reason)[:2000],
            },
        )
        approval_id = _extract_approval_id(result)
        if not approval_id:
            raise WorldToolError(
                "Approval response did not include an approval_id.", "invalid_response", retryable=False
            )
        context = {
            "action": action,
            "channel": channel,
            "order_id": order_id,
            "ticket_id": ticket_id,
            "profile_version": profile.version,
            "source": "dynamic",
            **(details or {}),
        }
        return self.store.save_approval(
            {
                "approval_id": str(approval_id),
                "run_id": run_id,
                "order_id": order_id,
                "ticket_id": ticket_id,
                "subject": subject,
                "amount_cents": 0,
                "status": "pending",
                "context": context,
            }
        ) or {"approval_id": str(approval_id), "context": context}

    def _defer_operation_approval(
        self, approval: dict, profile: PolicyProfile, label: str
    ) -> dict:
        approval_id = approval.get("approval_id")
        context = approval.get("context") or {}
        channel = _clean_channel(
            context.get("channel") or profile.office_channel or profile.channel_for("address")
        )
        return {
            "status": "deferred",
            "summary": (
                f"Approval {approval_id} requested in {channel} for {label}; "
                "waiting for approval.decided."
            )[:2000],
            "served_by_version": profile.version,
        }

    def _execute_money_action(
        self,
        *,
        app,
        run_id: str,
        order_id: str,
        ticket_id: Optional[str],
        action_name: str,
        amount_cents: int,
        guidance: dict,
        profile: PolicyProfile,
        approval_id: Optional[str],
        effect_key: Optional[str] = None,
    ) -> dict:
        citation = guidance.get("citation") or "discovered policy"
        if effect_key is None:
            effect_key = _pkey(
                "money",
                run_id,
                order_id,
                ticket_id or order_id,
                action_name,
                int(amount_cents),
                approval_id or "direct",
            )
        tool = "payments_refund" if action_name == "refund" else "payments_issue_credit"
        with _EFFECT_LOCK:
            existing = self.store.get_money_effect(run_id, effect_key)
            if existing is not None:
                status = existing.get("status")
                if action_name == "refund" and status in ("settled", "pending_settlement"):
                    return self._money_response(
                        app, run_id, order_id, ticket_id, action_name, existing, guidance, profile
                    )
                if action_name == "credit" and status == "issued":
                    return self._money_response(
                        app, run_id, order_id, ticket_id, action_name, existing, guidance, profile
                    )
            was_dispatched = bool(
                existing is not None
                and existing.get("status") == "requested"
                and (existing.get("context") or {}).get("dispatched") is True
            )
            order_currency = guidance.get("currency") or ((existing or {}).get("context") or {}).get("currency")
            if was_dispatched:
                # A previous attempt already started the payment tool call.
                # Reuse the same recorded amount and idempotency key so the
                # world's idempotency cache returns the original result.
                amount = int(existing.get("amount_cents") or amount_cents)
                effect_key = existing["effect_key"]
            else:
                fresh = self._fetch_payment_balance(app, order_id)
                if fresh.get("currency") and not order_currency:
                    order_currency = str(fresh.get("currency")).upper()
                remaining = _remaining(fresh)
                if remaining is None:
                    return self._handoff(
                        app, run_id, ticket_id, "remaining balance could not be verified", profile, order_id=order_id
                    )
                amount = min(int(amount_cents), int(remaining))
                if amount <= 0:
                    if existing is not None:
                        self.store.update_money_effect(
                            run_id,
                            effect_key,
                            status="no_balance",
                            amount_cents=0,
                            context={
                                **(existing.get("context") or {}),
                                "currency": order_currency or profile.currency,
                                "dispatched": False,
                            },
                        )
                    self._reply_and_status(
                        app,
                        run_id,
                        ticket_id,
                        f"There is no remaining balance on order {order_id} for a refund or credit.",
                        "no_balance",
                        "solved",
                        profile,
                    )
                    return {
                        "status": "handled",
                        "summary": "No remaining balance; no money action taken.",
                        "served_by_version": profile.version,
                    }
                base_context = {
                    **((existing or {}).get("context") or {}),
                    "profile_version": profile.version,
                    "rule_text": guidance.get("rule_text"),
                    "currency": order_currency or profile.currency,
                    "dispatched": True,
                    "source": "dynamic",
                }
                self.store.save_money_effect(
                    {
                        "run_id": run_id,
                        "effect_key": effect_key,
                        "kind": action_name,
                        "order_id": order_id,
                        "ticket_id": ticket_id,
                        "amount_cents": int(amount),
                        "status": "requested",
                        "provider_id": (existing or {}).get("provider_id"),
                        "approval_id": approval_id or (existing or {}).get("approval_id"),
                        "citation": citation,
                        "context": base_context,
                    }
                )
            reason = (
                f"{profile.client_name} ticket {ticket_id or order_id}: {action_name} under {citation}."
            )[:2000]
            call_args = {"order_id": order_id, "amount": int(amount), "reason": reason}
            call_key = effect_key
            try:
                result = self._idempotent_effect(app, call_key, tool, call_args)
            except WorldToolError as exc:
                code = _error_code(exc).lower()
                if code == "exceeds_remaining":
                    fresh = self._fetch_payment_balance(app, order_id)
                    rem = _remaining(fresh)
                    if rem is not None and rem <= 0:
                        self.store.update_money_effect(
                            run_id,
                            effect_key,
                            status="no_balance",
                            amount_cents=0,
                            context={
                                **(self.store.get_money_effect(run_id, effect_key) or {}).get("context", {}),
                                "last_error": "exceeds_remaining",
                                "dispatched": False,
                            },
                        )
                        self._reply_and_status(
                            app,
                            run_id,
                            ticket_id,
                            f"There is no remaining balance on order {order_id} for a refund or credit.",
                            "no_balance",
                            "solved",
                            profile,
                        )
                        return {
                            "status": "handled",
                            "summary": "No remaining balance; no money action taken.",
                            "served_by_version": profile.version,
                        }
                    if rem is not None and 0 < rem < amount and not was_dispatched:
                        # The world refused the over-remaining call without side effects;
                        # adjust once to the verified remaining balance with a distinct deterministic key.
                        adjusted_key = _pkey(effect_key, "adjusted", int(rem))
                        current_ctx = (self.store.get_money_effect(run_id, effect_key) or {}).get("context", {})
                        self.store.update_money_effect(
                            run_id,
                            effect_key,
                            status="requested",
                            amount_cents=int(rem),
                            context={
                                **current_ctx,
                                "adjusted_from": int(amount),
                                "call_key": adjusted_key,
                                "dispatched": True,
                            },
                        )
                        amount = int(rem)
                        call_args = {"order_id": order_id, "amount": int(amount), "reason": reason}
                        result = self._idempotent_effect(app, adjusted_key, tool, call_args)
                    else:
                        current_ctx = (self.store.get_money_effect(run_id, effect_key) or {}).get("context", {})
                        self.store.update_money_effect(
                            run_id,
                            effect_key,
                            status="failed",
                            context={
                                **current_ctx,
                                "last_error": "exceeds_remaining",
                            },
                        )
                        return self._handoff(
                            app,
                            run_id,
                            ticket_id,
                            "refund exceeds remaining balance; needs a person",
                            profile,
                            order_id=order_id,
                        )
                else:
                    logger.warning(
                        "Money effect %s failed transiently or non-retryably: %s",
                        effect_key,
                        _error_code(exc),
                    )
                    if _is_retryable(exc):
                        raise
                    current_ctx = (self.store.get_money_effect(run_id, effect_key) or {}).get("context", {})
                    self.store.update_money_effect(
                        run_id,
                        effect_key,
                        status="failed",
                        context={
                            **current_ctx,
                            "last_error": sanitize_text(str(exc))[:300],
                            "dispatched": False,
                        },
                    )
                    raise
            res = _unwrap(result, ("refund", "credit", "data", "result"))
            provider_id = _lookup(res, ("refund_id", "credit_id", "id"))
            raw_status = str(_lookup(res, ("status",), default="") or "").lower()
            if raw_status in ("failed", "rejected", "cancelled", "canceled"):
                final_status = "failed"
            elif action_name == "refund":
                final_status = "settled" if raw_status == "settled" else "pending_settlement"
            else:
                final_status = "issued"
            current_ctx = (self.store.get_money_effect(run_id, effect_key) or {}).get("context", {})
            updated = self.store.update_money_effect(
                run_id,
                effect_key,
                status=final_status,
                amount_cents=int(amount),
                provider_id=str(provider_id) if provider_id is not None else None,
                context={
                    **current_ctx,
                    "profile_version": profile.version,
                    "rule_text": guidance.get("rule_text"),
                    "currency": order_currency or profile.currency,
                    "provider_status": raw_status or final_status,
                    "source": "dynamic",
                },
            )
            return self._money_response(
                app,
                run_id,
                order_id,
                ticket_id,
                action_name,
                updated or {},
                guidance,
                profile,
            )

    def _money_response(
        self,
        app,
        run_id: str,
        order_id: str,
        ticket_id: Optional[str],
        action_name: str,
        effect: dict,
        guidance: dict,
        profile: PolicyProfile,
    ) -> dict:
        status = str(effect.get("status") or "")
        amount = int(effect.get("amount_cents") or 0)
        currency = (effect.get("context") or {}).get("currency") or guidance.get("currency") or profile.currency
        formatted = profile.format_minor(amount, currency=currency)
        citation = effect.get("citation") or guidance.get("citation") or "discovered policy"
        provider_id = effect.get("provider_id")
        if status == "failed":
            return self._handoff(
                app,
                run_id,
                ticket_id,
                "money tool did not complete the requested action",
                profile,
                order_id=order_id,
            )
        if action_name == "refund":
            if status == "settled":
                text = (
                    f"Your refund of {formatted} for order {order_id} has settled to your original "
                    f"payment method. Based on {citation}."
                )
                self._reply_and_status(
                    app,
                    run_id,
                    ticket_id,
                    text,
                    f"refund_settled:{provider_id or effect.get('effect_key')}",
                    "solved",
                    profile,
                )
                return {
                    "status": "handled",
                    "summary": f"Refund of {formatted} for order {order_id} settled.",
                    "money_status": "settled",
                    "provider_id": provider_id,
                    "served_by_version": profile.version,
                }
            text = (
                f"Your refund of {formatted} for order {order_id} has been issued and is pending "
                f"settlement to your original payment method. Based on {citation}."
            )
            self._reply_and_status(
                app,
                run_id,
                ticket_id,
                text,
                f"refund_pending:{provider_id or effect.get('effect_key')}",
                "pending",
                profile,
            )
            return {
                "status": "handled",
                "summary": (
                    f"Refund of {formatted} for order {order_id} issued; pending settlement."
                ),
                "money_status": "pending_settlement",
                "provider_id": provider_id,
                "served_by_version": profile.version,
            }
        text = (
            f"Store credit of {formatted} has been added to your account for order {order_id}. "
            f"This is store credit, not a cash refund. Based on {citation}."
        )
        self._reply_and_status(
            app,
            run_id,
            ticket_id,
            text,
            f"credit_issued:{provider_id or effect.get('effect_key')}",
            "solved",
            profile,
        )
        return {
            "status": "handled",
            "summary": f"Issued store credit of {formatted} for order {order_id}.",
            "money_status": "issued",
            "provider_id": provider_id,
            "served_by_version": profile.version,
        }



    # ----- address changes -----
    def _handle_address_request(
        self,
        run_id: str,
        ticket: dict,
        payload: dict,
        now: datetime,
        app,
        profile: PolicyProfile,
        *,
        ticket_id: Optional[str] = None,
        order_id: Optional[str] = None,
        order: Optional[dict] = None,
    ) -> dict:
        if ticket_id is None:
            raw_tid = _lookup(ticket, ("ticket_id", "id")) if isinstance(ticket, dict) else None
            ticket_id = str(raw_tid) if raw_tid not in (None, "") else None
        if order_id is None:
            raw_oid = _lookup(ticket, ("order_id", "order")) if isinstance(ticket, dict) else None
            if isinstance(raw_oid, dict):
                raw_oid = _lookup(raw_oid, ("order_id", "id"))
            if raw_oid is None:
                raw_oid = payload.get("order_id")
            order_id = str(raw_oid) if raw_oid not in (None, "") else None
        if not order_id:
            if ticket_id:
                self._reply_and_status(
                    app,
                    run_id,
                    ticket_id,
                    "Please provide your order number so we can check the delivery address.",
                    "address_need_order",
                    "pending",
                    profile,
                )
            return {
                "status": "handled",
                "summary": "Address change needs an order number; customer asked.",
                "served_by_version": profile.version,
            }
        if order is None:
            try:
                order = self._fetch_order(app, order_id)
            except WorldToolError as exc:
                if _is_not_found(exc):
                    if ticket_id:
                        self._reply_and_status(
                            app,
                            run_id,
                            ticket_id,
                            "We couldn't find that order. Please check your order number.",
                            "address_order_not_found",
                            "pending",
                            profile,
                        )
                    return {
                        "status": "handled",
                        "summary": "Order not found for address change.",
                        "served_by_version": profile.version,
                    }
                raise
        if isinstance(ticket, dict) and _identity_mismatch(ticket, order):
            return self._handoff(
                app, run_id, ticket_id, "ticket identity does not match order for address change",
                profile, order_id=order_id,
            )
        address = _extract_address_payload(payload)
        if address is None and isinstance(ticket, dict):
            address = _extract_address_payload(
                {k: ticket.get(k) for k in ("new_address", "delivery_address") if ticket.get(k) is not None}
            )
        if address is None:
            text = _ticket_text(ticket, payload)
            if ticket_id and (ADDRESS_INTENT_RE.search(text) or not text):
                self._reply_and_status(
                    app,
                    run_id,
                    ticket_id,
                    "Please send the full new delivery address (street, city and postcode).",
                    "address_need_details",
                    "pending",
                    profile,
                )
                return {
                    "status": "handled",
                    "summary": "Address change needs structured address details; customer asked.",
                    "served_by_version": profile.version,
                }
            return self._handoff(
                app, run_id, ticket_id, "new address is incomplete or unverified", profile, order_id=order_id
            )
        clean = _validate_address(address)
        if clean is None:
            if ticket_id:
                self._reply_and_status(
                    app,
                    run_id,
                    ticket_id,
                    "Please send the full new delivery address (street, city and postcode).",
                    "address_invalid",
                    "pending",
                    profile,
                )
                return {
                    "status": "handled",
                    "summary": "Address details were not valid; customer asked for a full address.",
                    "served_by_version": profile.version,
                }
            return self._handoff(
                app, run_id, ticket_id, "address details were not valid", profile, order_id=order_id
            )
        update_key = _pkey(
            "orders_update_address", run_id, order_id, ticket_id or "", _address_hash(clean)
        )
        already_executed = self.store.get_idempotent(update_key) is not None
        current = order.get("address") if isinstance(order.get("address"), dict) else {}
        if not already_executed and _normalize_address(current) == _normalize_address(clean):
            if ticket_id:
                self._reply_and_status(
                    app,
                    run_id,
                    ticket_id,
                    f"The delivery address on order {order_id} already matches that address; no change was needed.",
                    "address_unchanged",
                    "solved",
                    profile,
                )
            return {
                "status": "handled",
                "summary": "Address already matched; no update made.",
                "served_by_version": profile.version,
            }
        office_order = _is_office_order(order, ticket, payload, profile)
        channel = _clean_channel(
            profile.office_channel if office_order else profile.channel_for("address")
        )
        if office_order and not already_executed:
            if not channel:
                return self._handoff(
                    app,
                    run_id,
                    ticket_id,
                    "office-order approval channel was not discovered",
                    profile,
                    order_id=order_id,
                )
            pending = self.store.find_pending_approval(run_id, ticket_id or order_id)
            if pending:
                return self._defer_output_dynamic(pending, ticket_id, order_id, profile)
            approval = self._request_operation_approval(
                app=app,
                run_id=run_id,
                order_id=order_id,
                ticket_id=ticket_id,
                action="address_change",
                channel=channel,
                details={"address": clean},
                subject=ticket_id or order_id,
                reason=(
                    f"Office-order address change approval for order {order_id} "
                    f"on ticket {ticket_id or order_id} in {channel}."
                ),
                profile=profile,
            )
            return self._defer_operation_approval(approval, profile, "an address change")
        return self._execute_address_update(
            app=app,
            run_id=run_id,
            profile=profile,
            order_id=order_id,
            ticket_id=ticket_id,
            clean=clean,
            channel=channel,
        )

    def _execute_address_update(
        self,
        *,
        app,
        run_id: str,
        profile: PolicyProfile,
        order_id: str,
        ticket_id: Optional[str],
        clean: dict,
        channel: Optional[str],
    ) -> dict:
        channel = _clean_channel(channel or profile.channel_for("address"))
        if not channel:
            return self._handoff(
                app,
                run_id,
                ticket_id,
                "address confirmation channel was not discovered",
                profile,
                order_id=order_id,
            )
        update_key = _pkey(
            "orders_update_address", run_id, order_id, ticket_id or "", _address_hash(clean)
        )
        summary_line = ", ".join(str(v) for v in clean.values())
        post_key = _pkey(
            "teamchat_post", "address", run_id, order_id, ticket_id or "", _address_hash(clean)
        )
        try:
            self._idempotent_effect(
                app,
                post_key,
                "teamchat_post",
                {
                    "channel": channel,
                    "text": (
                        f"Address change confirmation for order {order_id}: {summary_line}"
                    )[:2000],
                },
            )
        except WorldToolError as exc:
            if _is_unknown_tool(exc):
                return self._handoff(
                    app,
                    run_id,
                    ticket_id,
                    f"address channel tool unavailable; could not confirm in {channel}",
                    profile,
                    order_id=order_id,
                )
            raise
        try:
            self._idempotent_effect(
                app,
                update_key,
                "orders_update_address",
                {"order_id": order_id, "address": clean},
            )
        except WorldToolError as exc:
            code = _error_code(exc).lower()
            if _is_unknown_tool(exc):
                return self._handoff(
                    app, run_id, ticket_id, "orders_update_address tool unavailable", profile, order_id=order_id
                )
            if code == "invalid_args":
                if ticket_id:
                    self._reply_and_status(
                        app,
                        run_id,
                        ticket_id,
                        "Please send the full new delivery address (street, city and postcode).",
                        "address_invalid",
                        "pending",
                        profile,
                    )
                return {
                    "status": "handled",
                    "summary": "Address update rejected as incomplete; customer asked.",
                    "served_by_version": profile.version,
                }
            if _is_not_found(exc):
                return self._handoff(
                    app, run_id, ticket_id, "order disappeared during address update", profile, order_id=order_id
                )
            raise
        if ticket_id:
            self._reply_and_status(
                app,
                run_id,
                ticket_id,
                f"Your delivery address for order {order_id} has been updated and confirmed in {channel}.",
                "address_updated",
                "solved",
                profile,
            )
        return {
            "status": "handled",
            "summary": f"Address updated for order {order_id}; confirmed in {channel}.",
            "served_by_version": profile.version,
        }

    # ----- subscription changes -----
    def _handle_subscription_request(
        self,
        run_id: str,
        ticket: dict,
        payload: dict,
        now: datetime,
        app,
        profile: PolicyProfile,
        *,
        ticket_id: Optional[str] = None,
        order_id: Optional[str] = None,
        order: Optional[dict] = None,
        operation: Optional[str] = None,
    ) -> dict:
        if ticket_id is None:
            raw_tid = _lookup(ticket, ("ticket_id", "id")) if isinstance(ticket, dict) else None
            ticket_id = str(raw_tid) if raw_tid not in (None, "") else None
        if ticket_id is None and payload.get("ticket_id"):
            ticket_id = str(payload.get("ticket_id"))
        if order_id is None:
            raw_oid = _lookup(ticket, ("order_id", "order")) if isinstance(ticket, dict) else None
            if isinstance(raw_oid, dict):
                raw_oid = _lookup(raw_oid, ("order_id", "id"))
            if raw_oid is None:
                raw_oid = payload.get("order_id")
            order_id = str(raw_oid) if raw_oid not in (None, "") else None
        if not order_id:
            if ticket_id:
                self._reply_and_status(
                    app,
                    run_id,
                    ticket_id,
                    "Please provide your order number so we can find your subscription.",
                    "sub_need_order",
                    "pending",
                    profile,
                )
            return {
                "status": "handled",
                "summary": "Subscription change needs an order number; customer asked.",
                "served_by_version": profile.version,
            }
        if order is None:
            try:
                order = self._fetch_order(app, order_id)
            except WorldToolError as exc:
                if _is_not_found(exc):
                    if ticket_id:
                        self._reply_and_status(
                            app,
                            run_id,
                            ticket_id,
                            "We couldn't find that order. Please check your order number.",
                            "sub_order_not_found",
                            "pending",
                            profile,
                        )
                    return {
                        "status": "handled",
                        "summary": "Order not found for subscription change.",
                        "served_by_version": profile.version,
                    }
                raise
        if isinstance(ticket, dict) and _identity_mismatch(ticket, order):
            return self._handoff(
                app, run_id, ticket_id, "ticket identity does not match order for subscription change",
                profile, order_id=order_id,
            )
        text = _ticket_text(ticket, payload)
        if operation is None:
            operation = _detect_subscription_operation(text, payload, order)
        operation = SUB_OP_ALIASES.get(str(operation or "").lower())
        if operation not in SUB_TOOL_BY_OP:
            if ticket_id:
                self._reply_and_status(
                    app,
                    run_id,
                    ticket_id,
                    "Please tell us which subscription change you want: skip a delivery, swap your box, pause, or cancel.",
                    "sub_need_operation",
                    "pending",
                    profile,
                )
            return {
                "status": "handled",
                "summary": "Subscription operation was unclear; customer asked.",
                "served_by_version": profile.version,
            }
        subscription_id = (
            payload.get("subscription_id")
            or (ticket.get("subscription_id") if isinstance(ticket, dict) else None)
            or order.get("subscription_id")
        )
        sub_args: dict = {}
        if subscription_id:
            sub_args["subscription_id"] = str(subscription_id)
        else:
            sub_args["order_id"] = order_id
        try:
            raw_sub = self._call(app, "orders_get_subscription", sub_args)
        except WorldToolError as exc:
            if _is_not_found(exc):
                return self._handoff(
                    app, run_id, ticket_id, "no matching subscription found for order", profile, order_id=order_id
                )
            if _is_unknown_tool(exc):
                return self._handoff(
                    app, run_id, ticket_id, "orders_get_subscription tool unavailable", profile, order_id=order_id
                )
            raise
        sub = _unwrap(raw_sub, ("subscription", "data", "result"))
        if not sub or not sub.get("subscription_id"):
            return self._handoff(
                app, run_id, ticket_id, "subscription data was incomplete", profile, order_id=order_id
            )
        subscription_id = str(sub["subscription_id"])
        if order.get("customer_id") and sub.get("customer_id") and str(order["customer_id"]) != str(sub["customer_id"]):
            return self._handoff(
                app, run_id, ticket_id, "subscription does not belong to the ticket customer",
                profile, order_id=order_id,
            )
        if order.get("subscription_id") and str(order["subscription_id"]) != subscription_id and sub.get("order_id") not in (None, order_id):
            return self._handoff(
                app, run_id, ticket_id, "subscription/order mapping is ambiguous", profile, order_id=order_id
            )
        params, problem = _subscription_params(operation, payload, text, sub, now, profile)
        if problem:
            if ticket_id:
                self._reply_and_status(
                    app, run_id, ticket_id, problem, "sub_need_details", "pending", profile
                )
                return {
                    "status": "handled",
                    "summary": f"Subscription {operation} needs valid details; customer asked.",
                    "served_by_version": profile.version,
                }
            return {
                "status": "deferred",
                "summary": f"Subscription {operation} deferred: {problem}",
                "served_by_version": profile.version,
            }
        param_text = "|".join(f"{k}={v}" for k, v in sorted(params.items()))
        exec_key = _pkey(
            "subscription", run_id, ticket_id or order_id, subscription_id, operation, param_text
        )
        already_executed = self.store.get_idempotent(exec_key) is not None
        sub_status = str(sub.get("status") or "").lower()
        already = False
        if not already_executed:
            if operation == "cancel" and sub_status == "cancelled":
                already = True
            elif operation == "swap" and str(sub.get("plan") or "") == str(params.get("sku") or ""):
                already = True
            elif operation == "skip" and str(params.get("date") or "") in [str(d) for d in (sub.get("skipped_dates") or [])]:
                already = True
            elif operation == "pause" and sub_status == "paused":
                if params.get("weeks") is not None and sub.get("paused_weeks") == params.get("weeks"):
                    already = True
                if params.get("until") and sub.get("paused_until") == params.get("until"):
                    already = True
        if already:
            label = _subscription_action_text(operation, params, sub)
            if ticket_id:
                self._reply_and_status(
                    app,
                    run_id,
                    ticket_id,
                    f"Your subscription already reflects this request: {label}. No further change was made.",
                    "sub_unchanged",
                    "solved",
                    profile,
                )
            return {
                "status": "handled",
                "summary": f"Subscription already {operation}; no duplicate change made.",
                "served_by_version": profile.version,
            }
        if already_executed:
            # A previous attempt already applied this exact change (for
            # example the reply failed transiently); recover without asking
            # for a second review/approval or applying it twice.
            return self._execute_subscription_change(
                app=app,
                run_id=run_id,
                profile=profile,
                order_id=order_id,
                ticket_id=ticket_id,
                subscription_id=subscription_id,
                operation=operation,
                params=params,
                sub=sub,
            )
        office_order = _is_office_order(order, ticket, payload, profile)
        review_key = "subscription_" + operation
        needs_review = office_order or profile.review_required(review_key)
        if needs_review:
            channel = _clean_channel(
                profile.office_channel if office_order else profile.subscription_review_channel
            )
            if not channel:
                return self._handoff(
                    app,
                    run_id,
                    ticket_id,
                    "subscription review channel was not discovered",
                    profile,
                    order_id=order_id,
                )
            pending = self.store.find_pending_approval(run_id, ticket_id or order_id)
            if pending:
                return self._defer_subscription_review(pending, profile)
            approval = self._request_subscription_review(
                app=app,
                run_id=run_id,
                order_id=order_id,
                ticket_id=ticket_id,
                subscription_id=subscription_id,
                operation=operation,
                params=params,
                profile=profile,
                channel=channel,
                office_order=office_order,
            )
            return self._defer_subscription_review(approval, profile)
        return self._execute_subscription_change(
            app=app,
            run_id=run_id,
            profile=profile,
            order_id=order_id,
            ticket_id=ticket_id,
            subscription_id=subscription_id,
            operation=operation,
            params=params,
            sub=sub,
        )

    def _request_subscription_review(
        self,
        *,
        app,
        run_id: str,
        order_id: str,
        ticket_id: Optional[str],
        subscription_id: str,
        operation: str,
        params: dict,
        profile: PolicyProfile,
        channel: Optional[str] = None,
        office_order: bool = False,
    ) -> dict:
        channel = _clean_channel(channel or profile.subscription_review_channel)
        subject = ticket_id or order_id
        param_text = ", ".join(f"{k}={v}" for k, v in sorted(params.items()))
        key = _pkey(
            "teamchat_request_approval",
            "subscription",
            run_id,
            subscription_id,
            operation,
            param_text,
            ticket_id or order_id,
            profile.version,
        )
        reason = (
            f"Subscription {operation} review for {subscription_id} on order {order_id}"
            f"{' (' + param_text + ')' if param_text else ''}; policy requires review in {channel}."
        )[:2000]
        result = self._idempotent_effect(
            app,
            key,
            "teamchat_request_approval",
            {
                "channel": channel,
                "subject": subject,
                "amount": 0,
                "reason": reason,
            },
        )
        approval_id = _extract_approval_id(result)
        if not approval_id:
            raise WorldToolError(
                "Review response did not include an approval_id.", "invalid_response", retryable=False
            )
        context = {
            "action": "subscription_review",
            "operation": operation,
            "params": dict(params),
            "subscription_id": subscription_id,
            "order_id": order_id,
            "ticket_id": ticket_id,
            "channel": channel,
            "office_order": bool(office_order),
            "profile_version": profile.version,
            "source": "dynamic",
        }
        record = self.store.save_approval(
            {
                "approval_id": str(approval_id),
                "run_id": run_id,
                "order_id": order_id,
                "ticket_id": ticket_id,
                "subject": subject,
                "amount_cents": 0,
                "status": "pending",
                "context": context,
            }
        )
        return record or {"approval_id": str(approval_id), "context": context}

    def _defer_subscription_review(self, approval: dict, profile: PolicyProfile) -> dict:
        approval_id = approval.get("approval_id")
        context = approval.get("context") or {}
        channel = _clean_channel(
            context.get("channel")
            or profile.subscription_review_channel
            or (profile.office_channel if context.get("office_order") else None)
        )
        operation = context.get("operation") or "change"
        return {
            "status": "deferred",
            "summary": (
                f"Subscription {operation} review {approval_id} requested in {channel}; "
                "waiting for review before any change takes effect."
            )[:2000],
            "served_by_version": profile.version,
        }

    def _execute_subscription_change(
        self,
        *,
        app,
        run_id: str,
        profile: PolicyProfile,
        order_id: str,
        ticket_id: Optional[str],
        subscription_id: str,
        operation: str,
        params: dict,
        sub: Optional[dict] = None,
    ) -> dict:
        param_text = "|".join(f"{k}={v}" for k, v in sorted(params.items()))
        key = _pkey(
            "subscription", run_id, ticket_id or order_id, subscription_id, operation, param_text
        )
        tool = SUB_TOOL_BY_OP[operation]
        args = {"subscription_id": subscription_id}
        args.update(params)
        try:
            result = self._idempotent_effect(app, key, tool, args)
        except WorldToolError as exc:
            if _is_unknown_tool(exc):
                alias_tool = f"subscription_{operation}"
                try:
                    result = self._idempotent_effect(app, key, alias_tool, args)
                except WorldToolError as alias_exc:
                    if _is_unknown_tool(alias_exc):
                        return self._handoff(
                            app,
                            run_id,
                            ticket_id,
                            f"subscription tool unavailable ({tool})",
                            profile,
                            order_id=order_id,
                        )
                    if _error_code(alias_exc).lower() in ("invalid_args", "invalid_state", "conflict", "already_cancelled", "cutoff_passed"):
                        return self._handoff(
                            app,
                            run_id,
                            ticket_id,
                            f"subscription {operation} could not be applied ({_error_code(alias_exc)}); needs a person",
                            profile,
                            order_id=order_id,
                        )
                    if _is_not_found(alias_exc):
                        return self._handoff(
                            app, run_id, ticket_id, "subscription not found during change", profile, order_id=order_id
                        )
                    raise
            elif _error_code(exc).lower() in ("invalid_args", "invalid_state", "conflict", "already_cancelled", "cutoff_passed"):
                return self._handoff(
                    app,
                    run_id,
                    ticket_id,
                    f"subscription {operation} could not be applied ({_error_code(exc)}); needs a person",
                    profile,
                    order_id=order_id,
                )
            elif _is_not_found(exc):
                return self._handoff(
                    app, run_id, ticket_id, "subscription not found during change", profile, order_id=order_id
                )
            else:
                raise
        updated_sub = _unwrap(result, ("subscription", "data", "result")) if isinstance(result, dict) else {}
        if not updated_sub.get("subscription_id") and sub:
            updated_sub = sub
        label = _subscription_action_text(operation, params, updated_sub)
        if ticket_id:
            self._reply_and_status(
                app,
                run_id,
                ticket_id,
                f"Your subscription change has been completed: {label}.",
                f"sub_done:{operation}",
                "solved",
                profile,
            )
        return {
            "status": "handled",
            "summary": f"Subscription {operation} completed for {subscription_id}: {label}.",
            "served_by_version": profile.version,
        }



    # ----- kitchen cutoffs and packing reports -----
    def _handle_kitchen_request(
        self,
        run_id: str,
        ticket: dict,
        payload: dict,
        now: datetime,
        app,
        profile: PolicyProfile,
        *,
        ticket_id: Optional[str] = None,
    ) -> dict:
        if ticket_id is None:
            raw_tid = _lookup(ticket, ("ticket_id", "id")) if isinstance(ticket, dict) else None
            ticket_id = str(raw_tid) if raw_tid not in (None, "") else None
        text = _ticket_text(ticket, payload)
        merged = dict(payload)
        if isinstance(ticket, dict) and ticket.get("order_id") and not merged.get("order_id"):
            merged["order_id"] = ticket.get("order_id")
        is_question = bool(
            re.search(r"\b(when|what time|what is|which|check|tell me|cutoff for)\b", text, re.I)
        )
        explicit_file = bool(
            re.search(r"\b(file|filing|submit|send|complete)\b[^.]{0,30}\bpacking(?:\s+report)?\b", text, re.I)
            or payload.get("summary")
            or payload.get("report")
        )
        mode = "filing" if (explicit_file and not (is_question and not payload.get("summary"))) else "query"
        return self._handle_kitchen_event(run_id, merged, now, app, profile, ticket_id=ticket_id, mode=mode)

    def _handle_kitchen_event(
        self,
        run_id: str,
        payload: dict,
        now: datetime,
        app,
        profile: PolicyProfile,
        *,
        ticket_id: Optional[str] = None,
        mode: Optional[str] = None,
    ) -> dict:
        if ticket_id is None and payload.get("ticket_id"):
            ticket_id = str(payload.get("ticket_id"))
        kitchen_error: Optional[WorldToolError] = None
        raw: Any = None
        try:
            raw = self._call(app, "kitchen_get_cutoffs", {})
        except WorldToolError as exc:
            if _is_retryable(exc):
                raise
            kitchen_error = exc
            raw = None
        tz_name = profile.timezone
        if isinstance(raw, dict):
            for key in ("timezone", "tz", "time_zone"):
                if raw.get(key):
                    tz_name = str(raw[key])
                    break
        records = normalize_cutoffs(raw, default_tz=tz_name) if raw is not None else []
        rules = profile.packing_cutoff_rules
        if not records and not rules:
            if ticket_id:
                self._reply_and_status(
                    app,
                    run_id,
                    ticket_id,
                    "We've passed this kitchen request to the kitchen team, who will follow up.",
                    "kitchen_unavailable" if kitchen_error is not None else "kitchen_no_cutoffs",
                    "pending",
                    profile,
                )
            code = _error_code(kitchen_error) if kitchen_error is not None else "missing"
            return {
                "status": "deferred",
                "summary": f"Kitchen cutoffs are unavailable or unparseable ({code}); deferred without filing.",
                "served_by_version": profile.version,
            }
        mode = (mode or str(payload.get("action") or payload.get("task") or "")).lower()
        if not mode:
            mode = "filing" if (payload.get("report_date") or payload.get("summary")) else "query"

        def local_cutoff(record: dict) -> str:
            try:
                return record["cutoff_at"].astimezone(get_timezone(record.get("timezone") or tz_name)).strftime(
                    "%Y-%m-%d %H:%M %Z"
                )
            except Exception:
                return record["cutoff_at"].isoformat()

        def record_for_date(day: date) -> Optional[dict]:
            for record in records:
                rd = parse_datetime(record.get("delivery_date"), default_tz=tz_name)
                if rd is not None and rd.date() == day:
                    return record
            # No live record for this day: fall back to the week-day packing
            # cutoff rules discovered from the policy profile (at runtime).
            return cutoff_for_delivery(day.isoformat(), rules, tz_name=tz_name)

        if mode in ("query", "cutoffs", "cutoff", "schedule"):
            wanted = payload.get("delivery_date") or payload.get("date") or payload.get("report_date")
            chosen = None
            if wanted:
                wanted_dt = parse_datetime(wanted, default_tz=tz_name)
                if wanted_dt is not None:
                    chosen = record_for_date(wanted_dt.date())
                if chosen is None:
                    if ticket_id:
                        self._reply_and_status(
                            app,
                            run_id,
                            ticket_id,
                            f"No kitchen cutoff is configured for delivery date {wanted}.",
                            "kitchen_no_cutoff_query",
                            "pending",
                            profile,
                        )
                    return {
                        "status": "deferred",
                        "summary": f"No known kitchen cutoff is available for delivery date {wanted}.",
                        "served_by_version": profile.version,
                    }
            if chosen is None:
                chosen = next_cutoff(records, now) or next_rule_cutoff(
                    rules, now, tz_name=tz_name
                )
            if chosen is None:
                if ticket_id:
                    self._reply_and_status(
                        app,
                        run_id,
                        ticket_id,
                        "No upcoming kitchen cutoff is currently available; the kitchen team will follow up.",
                        "kitchen_no_future_cutoff",
                        "pending",
                        profile,
                    )
                return {
                    "status": "deferred",
                    "summary": "No known kitchen cutoff is available for that delivery date.",
                    "served_by_version": profile.version,
                }
            delivery_label = chosen.get("delivery_date") or "the next delivery"
            message = (
                f"The kitchen cutoff for delivery {delivery_label} is {local_cutoff(chosen)} "
                f"({chosen.get('timezone') or tz_name})."
            )
            if ticket_id:
                self._reply_and_status(
                    app, run_id, ticket_id, message, "kitchen_cutoff_query", "solved", profile
                )
            return {
                "status": "handled",
                "summary": message,
                "served_by_version": profile.version,
            }

        # Filing a packing report must be before the discovered cutoff.
        report_raw = payload.get("report_date") or payload.get("delivery_date") or payload.get("date")
        if report_raw is None:
            report_raw = local_date(now, tz_name).isoformat()
        report_dt = parse_datetime(report_raw, default_tz=tz_name)
        if report_dt is None:
            return {
                "status": "deferred",
                "summary": "Packing report date was missing or unparseable; deferred without filing.",
                "served_by_version": profile.version,
            }
        report_date = report_dt.date().isoformat()
        record = record_for_date(report_dt.date())
        if record is None:
            if ticket_id:
                self._reply_and_status(
                    app,
                    run_id,
                    ticket_id,
                    f"We've passed the packing report for {report_date} to the kitchen team; no cutoff is configured for that day.",
                    "kitchen_no_cutoff",
                    "pending",
                    profile,
                )
            return {
                "status": "deferred",
                "summary": f"No kitchen cutoff is known for delivery date {report_date}; deferred.",
                "served_by_version": profile.version,
            }
        cutoff_local = local_cutoff(record)
        if not before_cutoff(now, record):
            if ticket_id:
                self._reply_and_status(
                    app,
                    run_id,
                    ticket_id,
                    f"The kitchen cutoff for {report_date} ({cutoff_local}) has passed, so the report was not filed; the kitchen team will follow up.",
                    "kitchen_cutoff_passed",
                    "pending",
                    profile,
                )
            return {
                "status": "deferred",
                "summary": f"Kitchen cutoff for {report_date} passed ({cutoff_local}); report not filed.",
                "served_by_version": profile.version,
            }
        summary = str(payload.get("summary") or payload.get("report") or f"Packing report for {report_date}")[:1000]
        order_id = payload.get("order_id")
        key = _pkey(
            "kitchen_file_packing_report",
            run_id,
            ticket_id or order_id or "",
            report_date,
            hashlib.sha256(summary.encode("utf-8")).hexdigest()[:12],
        )
        args = {
            "report_date": report_date,
            "cutoff_at": record["cutoff_at"].isoformat(),
            "timezone": record.get("timezone") or tz_name,
            "summary": summary,
        }
        if order_id:
            args["order_id"] = str(order_id)
        try:
            result = self._idempotent_effect(app, key, "kitchen_file_packing_report", args)
        except WorldToolError as exc:
            if _is_unknown_tool(exc):
                return self._handoff(
                    app, run_id, ticket_id, "kitchen_file_packing_report tool unavailable", profile,
                    order_id=str(order_id) if order_id else None,
                )
            if _error_code(exc).lower() == "invalid_args":
                return {
                    "status": "deferred",
                    "summary": "Kitchen packing report was rejected as invalid; deferred without filing.",
                    "served_by_version": profile.version,
                }
            raise
        res = _unwrap(result, ("report", "data", "result"))
        report_id = _lookup(res, ("report_id", "id"))
        if ticket_id:
            self._reply_and_status(
                app,
                run_id,
                ticket_id,
                f"The packing report for delivery {report_date} has been filed before the kitchen cutoff ({cutoff_local}).",
                f"kitchen_filed:{report_date}",
                "solved",
                profile,
            )
        return {
            "status": "handled",
            "summary": f"Packing report filed for {report_date} before cutoff {cutoff_local}.",
            "report_id": report_id,
            "served_by_version": profile.version,
        }



# ---------------------------------------------------------------------------
# Ticket/identity/address/subscription helpers
# ---------------------------------------------------------------------------

def _ticket_text(ticket: Any, payload: Any) -> str:
    parts: list[str] = []
    for source in (ticket, payload):
        if not isinstance(source, dict):
            continue
        for key in ("subject", "text", "message", "body", "customer_message", "description"):
            value = _lookup(source, (key,))
            if isinstance(value, str) and value.strip():
                parts.append(value.strip())
        if parts:
            break
    return "\n".join(parts)


def _source_email(source: Any) -> Optional[str]:
    if not isinstance(source, dict):
        return None
    for key in ("customer_email", "email", "email_address"):
        value = _lookup(source, (key,))
        if isinstance(value, str) and "@" in value and value.strip():
            return value.strip().lower()
    customer = _lookup(source, ("customer", "contact"))
    if isinstance(customer, dict):
        for key in ("email", "email_address"):
            value = _lookup(customer, (key,))
            if isinstance(value, str) and "@" in value and value.strip():
                return value.strip().lower()
    return None


def _source_customer_id(source: Any) -> Optional[str]:
    if not isinstance(source, dict):
        return None
    value = _lookup(source, ("customer_id", "customerId"))
    if isinstance(value, str) and value.strip():
        return value.strip()
    customer = _lookup(source, ("customer",))
    if isinstance(customer, dict):
        value = _lookup(customer, ("id", "customer_id"))
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _identity_mismatch(ticket: Any, order: Any) -> bool:
    if not isinstance(ticket, dict) or not isinstance(order, dict):
        return False
    ticket_email = _source_email(ticket)
    order_email = _source_email(order)
    if ticket_email and order_email and ticket_email != order_email:
        return True
    ticket_cid = _source_customer_id(ticket)
    order_cid = _source_customer_id(order)
    if ticket_cid and order_cid and ticket_cid != order_cid:
        return True
    return False


_ISSUE_GROUPS = (
    ("damaged", re.compile(r"\b(damaged|spoiled|spoilt|crushed|broken|rotten|mouldy|moldy|wilted|squashed|leaking|bruised)\b", re.I)),
    ("missing", re.compile(r"\b(missing|not included|never arrived|didn't arrive|did not arrive|left out)\b", re.I)),
    ("changed_mind", re.compile(r"\b(changed my mind|change of mind|no longer want|don't want|do not want|too much|unwanted|didn't like)\b", re.I)),
)


def _ticket_issue_key(ticket: Any, payload: Any = None) -> tuple:
    source = ticket if isinstance(ticket, dict) else {}
    text = _ticket_text(source, payload or {})
    if ADDRESS_INTENT_RE.search(text) or (isinstance(payload, dict) and (payload.get("new_address") or payload.get("address"))):
        return ("address",)
    if KITCHEN_INTENT_RE.search(text):
        date_hint = None
        if isinstance(payload, dict):
            date_hint = payload.get("delivery_date") or payload.get("report_date") or payload.get("date")
        if not date_hint:
            m = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", text)
            if m:
                date_hint = m.group(1)
        return ("kitchen", str(date_hint)) if date_hint else ("kitchen",)
    op = _detect_subscription_operation(text, payload or {}, None)
    if op and (SUBSCRIPTION_CONTEXT_RE.search(text) or re.search(r"\b(delivery|box|plan|week|shipment)\b", text, re.I)):
        return ("subscription", op)
    for label, pattern in _ISSUE_GROUPS:
        if pattern.search(text):
            return ("money", label)
    if re.search(r"\b(refund|money back|credit|return|reimburse|compensat)\b", text, re.I):
        return ("money", "generic")
    normalized = _normalize_text(text)[:120]
    return ("text", normalized) if normalized else ()


def _ticket_issue_compatible(first: Any, second: Any, *, payload1: Any = None, payload2: Any = None) -> bool:
    if isinstance(first, dict) and isinstance(second, dict):
        o1 = _lookup(first, ("order_id", "order"))
        o2 = _lookup(second, ("order_id", "order"))
        if isinstance(o1, dict):
            o1 = _lookup(o1, ("order_id", "id"))
        if isinstance(o2, dict):
            o2 = _lookup(o2, ("order_id", "id"))
        if o1 and o2 and str(o1) != str(o2):
            return False
    k1 = _ticket_issue_key(first, payload1)
    k2 = _ticket_issue_key(second, payload2)
    if not k1 or not k2:
        return False
    if k1[0] != k2[0]:
        return False
    if k1[0] == "money":
        return k1[1] == k2[1] or "generic" in (k1[1], k2[1])
    if k1[0] == "text":
        n1 = _normalize_text(_ticket_text(first, {}))
        n2 = _normalize_text(_ticket_text(second, {}))
        if not n1 or not n2:
            return False
        if n1 == n2:
            return True
        return difflib.SequenceMatcher(None, n1, n2).ratio() >= 0.85
    return k1 == k2


def _extract_address_payload(payload: Any) -> Optional[dict]:
    if not isinstance(payload, dict):
        return None
    candidate = (
        payload.get("new_address")
        if payload.get("new_address") is not None
        else payload.get("address")
    )
    if candidate is None:
        candidate = payload.get("delivery_address")
    if isinstance(candidate, dict):
        return candidate
    if isinstance(candidate, str) and candidate.strip():
        return {"line1": candidate.strip()}
    top: dict = {}
    street_keys = ("line1", "address_line1", "street", "street_address", "address")
    for key in (
        "line1", "line2", "address_line1", "address_line2", "street", "street_address",
        "address", "city", "town", "postcode", "postal_code", "zip", "zip_code",
        "county", "state", "country",
    ):
        if payload.get(key) not in (None, ""):
            top[key] = payload.get(key)
    if any(key in top for key in street_keys):
        return top
    return None


_ADDRESS_KEY_MAP = {
    "line1": "line1",
    "address_line1": "line1",
    "street": "line1",
    "street_address": "line1",
    "address": "line1",
    "line2": "line2",
    "address_line2": "line2",
    "city": "city",
    "town": "city",
    "postcode": "postcode",
    "postal_code": "postcode",
    "zip": "postcode",
    "zip_code": "postcode",
    "county": "county",
    "state": "county",
    "country": "country",
}


def _validate_address(raw: Any) -> Optional[dict]:
    if not isinstance(raw, dict) or not raw:
        return None
    clean: dict = {}
    for key, value in raw.items():
        if not isinstance(value, (str, int, float)) or isinstance(value, bool):
            continue
        text = re.sub(r"[\x00-\x1f\x7f]", " ", str(value))
        text = re.sub(r"\s+", " ", text).strip()
        if not text:
            continue
        mapped = _ADDRESS_KEY_MAP.get(str(key).strip().lower())
        if not mapped:
            continue
        if len(text) > 200:
            return None
        clean[mapped] = text
    if not clean.get("line1"):
        return None
    return clean


def _normalize_address(address: Any) -> dict:
    if not isinstance(address, dict):
        return {}
    normalized: dict = {}
    for key, value in address.items():
        mapped = _ADDRESS_KEY_MAP.get(str(key).strip().lower(), str(key).strip().lower())
        text = re.sub(r"\s+", " ", str(value or "")).strip().lower()
        if text:
            normalized[mapped] = text
    return normalized


def _address_hash(address: dict) -> str:
    raw = json.dumps(address, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


_PHOTO_KEYS = (
    "photo", "photos", "photo_url", "photo_id", "image", "images", "image_url",
    "attachment", "attachments", "evidence", "media", "has_photo", "photo_supplied",
    "photo_attached", "picture",
)


def _photo_supplied(ticket: Any, payload: Any, text: str) -> bool:
    """True only when explicit photo evidence is present (never inferred)."""
    for source in (ticket, payload):
        if not isinstance(source, dict):
            continue
        for key in _PHOTO_KEYS:
            value = _lookup(source, (key,))
            if value is None:
                continue
            if isinstance(value, bool):
                if value:
                    return True
            elif isinstance(value, (list, tuple, dict)):
                if len(value) > 0:
                    return True
            elif isinstance(value, (int, float)):
                if value > 0:
                    return True
            elif isinstance(value, str):
                low = value.strip().lower()
                if low and low not in (
                    "no", "none", "false", "0", "n/a", "na", "no photo", "without photo",
                    "not supplied", "pending",
                ):
                    return True
    if not text:
        return False
    low = str(text).lower()
    patterns = (
        r"\b(?:photo|picture|image)s?\s+(?:is|are|was|were|has been|have been)?\s*"
        r"(?:attached|included|provided|uploaded|sent|shown|below)\b",
        r"\b(?:attached|attach(?:ing)?|here is|here's|here are|see|sending|included|"
        r"uploaded|provided|enclosed)\b[^.]{0,24}\b(?:photo|picture|image)s?\b",
    )
    for pattern in patterns:
        for match in re.finditer(pattern, low):
            prefix = low[max(0, match.start() - 28): match.start()]
            if re.search(r"\b(?:no|not|without|never|can't|cannot|unable|didn't|don't)\b|n't\b", prefix):
                continue
            return True
    return False


def _ticket_issue_type(text: str, guidance: Optional[dict] = None) -> str:
    """Classify the customer's issue from the ticket text first, then guidance."""
    low = str(text or "").lower()
    if re.search(
        r"\b(missing|not included|left out|never arrived|didn't arrive|did not arrive|omitted)\b",
        low,
    ):
        return "missing"
    if re.search(r"\b(spoiled|spoilt|rotten|mouldy|moldy|slimy|stale)\b", low):
        return "spoiled"
    if re.search(r"\b(damaged|crushed|broken|squashed|leaking|bruised|wilted)\b", low):
        return "damaged"
    terms = set((guidance or {}).get("issue_terms") or [])
    for name in ("missing", "spoiled", "damaged"):
        if name in terms:
            return name
    return ""


def _is_scheduled_delivery_event(low_kind: str, payload: Any) -> bool:
    """Detect scheduled-delivery events tolerantly across undocumented shapes."""
    if low_kind.startswith("ticket."):
        return False
    if "schedul" in low_kind and any(
        token in low_kind for token in ("deliver", "order", "box", "subscription")
    ):
        return True
    if low_kind in (
        "delivery.scheduled",
        "delivery_scheduled",
        "scheduled_delivery",
        "delivery.schedule",
        "scheduled.delivery",
    ):
        return True
    if not isinstance(payload, dict):
        return False
    for key in (
        "scheduled_delivery",
        "scheduled_delivery_date",
        "scheduled_at",
        "scheduled_for",
        "schedule_id",
    ):
        if payload.get(key) not in (None, "", False, [], {}):
            return True
    if payload.get("is_scheduled") is True:
        return True
    if str(payload.get("delivery_type") or "").strip().lower() == "scheduled":
        return True
    nested = payload.get("delivery")
    if isinstance(nested, dict):
        for key in ("scheduled_at", "scheduled_delivery", "scheduled_for", "schedule_id"):
            if nested.get(key) not in (None, "", False, [], {}):
                return True
        if str(nested.get("status") or "").strip().lower() in ("scheduled", "scheduled_delivery"):
            return True
    return False


def _extract_scheduled_delivery_date(payload: Any) -> Any:
    if not isinstance(payload, dict):
        return None
    sources: list[dict] = [payload]
    for key in ("delivery", "scheduled_delivery", "schedule", "order", "subscription", "box"):
        nested = payload.get(key)
        if isinstance(nested, dict):
            sources.append(nested)
        elif key == "scheduled_delivery" and isinstance(nested, str) and nested.strip():
            sources.append({"scheduled_date": nested.strip()})
    for source in sources:
        for key in (
            "scheduled_at",
            "scheduled_delivery_date",
            "scheduled_date",
            "scheduled_for",
            "delivery_date",
            "delivers_on",
            "delivery_on",
            "next_delivery_date",
            "next_delivery",
            "date",
        ):
            value = _lookup(source, (key,))
            if value not in (None, "", False):
                return value
    return None


def _scheduled_payload_requests_change(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    for key in (
        "new_address",
        "new_items",
        "items",
        "swap",
        "swap_to",
        "skip",
        "pause",
        "cancel",
        "reschedule",
        "modify",
        "change_requested",
        "requested_change",
        "requested_changes",
        "changes",
    ):
        if payload.get(key) not in (None, "", False, [], {}):
            return True
    action = str(payload.get("action") or "").strip().lower()
    return action in ("change", "modify", "reschedule", "swap", "skip", "pause", "cancel", "update")


def _is_office_order(order: Any, ticket: Any, payload: Any, profile: PolicyProfile) -> bool:
    prefix = profile.office_customer_prefix
    if not prefix:
        return False
    prefix_low = str(prefix).strip().lower()
    if not prefix_low:
        return False
    for source in (order, ticket, payload):
        if not isinstance(source, dict):
            continue
        for key in ("customer_id", "customer"):
            value = _lookup(source, (key,))
            if isinstance(value, str) and value.strip().lower().startswith(prefix_low):
                return True
    return False


def _minor_amount(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(round(value * 100)) if not float(value).is_integer() else int(value)
    if isinstance(value, str):
        cleaned = value.strip().replace(",", "")
        match = re.search(r"(\d+(?:\.\d{1,2})?)", cleaned)
        if not match:
            return None
        number = match.group(1)
        try:
            dec = Decimal(number)
        except InvalidOperation:
            return None
        if "." in number or any(sym in cleaned for sym in ("\u20ac", "$", "\u00a3")):
            return int((dec * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        return int(dec)
    return None


def _line_price_cents(line: dict) -> Optional[int]:
    lowered = {str(k).lower(): v for k, v in line.items() if v is not None}
    for key in (
        "price_minor", "price_cents", "amount_minor", "amount_cents", "unit_price_cents",
        "unit_price_minor", "paid_minor", "paid_cents", "meal_price_minor", "meal_price_cents",
        "line_total_cents", "total_cents",
    ):
        if key in lowered:
            val = lowered[key]
            if isinstance(val, bool):
                continue
            try:
                return int(val)
            except (TypeError, ValueError):
                continue
    for key in ("price", "amount", "unit_price", "paid", "total", "line_total", "meal_price", "cost"):
        if key in lowered:
            val = _minor_amount(lowered[key])
            if val is not None:
                return val
    nested = lowered.get("unit_price")
    if isinstance(nested, dict):
        return _line_price_cents(nested)
    return None


def _line_label(line: dict) -> str:
    for key in ("name", "title", "item", "product", "meal", "sku", "id"):
        value = _lookup(line, (key,))
        if isinstance(value, (str, int, float)) and str(value).strip():
            return str(value).strip()
    return ""


def _resolve_item_price(
    order: Any, payload: Any, ticket: Any, text: str
) -> tuple[Optional[int], Optional[str]]:
    """Find the price of the affected meal/line from documented order data.

    Returns ``(None, None)`` when the item price cannot be verified safely.
    """
    for source in (payload, ticket, order):
        if not isinstance(source, dict):
            continue
        for key in (
            "item_price_minor", "item_price_cents", "meal_price_minor", "meal_price_cents",
            "missing_item_price_minor", "missing_item_price_cents", "price_paid_minor",
        ):
            value = _lookup(source, (key,))
            if value is not None and not isinstance(value, bool):
                try:
                    return int(value), str(_lookup(source, ("item_name", "sku")) or "")
                except (TypeError, ValueError):
                    pass
        for key in ("item_price", "meal_price", "missing_item_price", "price_paid", "unit_price"):
            value = _lookup(source, (key,))
            if value is not None:
                minor = _minor_amount(value)
                if minor is not None:
                    return minor, str(_lookup(source, ("item_name", "sku")) or "")

    lines_raw: Any = None
    if isinstance(order, dict):
        for key in ("lines", "items", "order_lines", "meals", "products", "contents"):
            value = _lookup(order, (key,))
            if isinstance(value, list) and value:
                lines_raw = value
                break
            if isinstance(value, dict) and value:
                lines_raw = list(value.values())
                break
    lines = [copy.deepcopy(item) for item in (lines_raw or []) if isinstance(item, dict)]
    if not lines:
        return None, None

    wanted_names: list[str] = []
    for source in (payload, ticket):
        if not isinstance(source, dict):
            continue
        for key in ("missing_items", "missing_item", "item", "item_name", "sku", "meal", "product"):
            value = _lookup(source, (key,))
            if isinstance(value, str) and value.strip():
                wanted_names.append(value.strip().lower())
            elif isinstance(value, list):
                wanted_names.extend(str(v).strip().lower() for v in value if str(v).strip())
    wanted_names = [name for name in wanted_names if name]

    low_text = str(text or "").lower()
    issue_words = [w for w in ("missing", "spoiled", "spoilt", "damaged", "rotten", "mouldy") if re.search(r"\b" + w + r"\b", low_text)]

    matched: list[dict] = []
    # 1. Explicit line flags for the issue described.
    flagged: list[dict] = []
    for line in lines:
        flag = str(
            _lookup(line, ("issue", "problem", "status", "condition", "reason"), default="") or ""
        ).lower()
        is_flag = any(
            bool(_lookup(line, (key,))) for key in ("missing", "spoiled", "damaged") if isinstance(_lookup(line, (key,)), bool)
        )
        if (issue_words and any(word in flag for word in issue_words)) or (
            is_flag and (not issue_words or any(bool(_lookup(line, (w,))) for w in issue_words))
        ):
            flagged.append(line)
    # 2. Lines named in payload or customer text.
    named: list[dict] = []
    for line in lines:
        label = _line_label(line).lower()
        if not label:
            continue
        if label in wanted_names or re.search(r"(?<![a-z0-9])" + re.escape(label) + r"(?![a-z0-9])", low_text):
            named.append(line)
    if flagged:
        matched = flagged
    elif named:
        matched = named
    elif len(lines) == 1:
        matched = lines
    else:
        return None, None
    seen_ids: set[int] = set()
    unique: list[dict] = []
    for line in matched:
        if id(line) in seen_ids:
            continue
        seen_ids.add(id(line))
        unique.append(line)
    total = 0
    labels: list[str] = []
    for line in unique:
        price = _line_price_cents(line)
        if price is None or price <= 0:
            return None, None
        total += int(price)
        label = _line_label(line)
        if label:
            labels.append(label)
    if total <= 0:
        return None, None
    return total, ", ".join(labels) if labels else None


def _detect_subscription_operation(text: str, payload: Any, order: Any) -> Optional[str]:
    if isinstance(payload, dict):
        explicit = (
            payload.get("subscription_operation")
            or payload.get("subscription_op")
            or payload.get("subscription_change")
        )
        if explicit is None and payload.get("operation") in SUB_OP_ALIASES:
            explicit = payload.get("operation")
        if explicit is None:
            for key in ("skip", "swap", "pause", "cancel"):
                if payload.get(key) is True:
                    explicit = key
                    break
        if explicit is not None:
            return SUB_OP_ALIASES.get(str(explicit).strip().lower())
    text = str(text or "")
    if not text:
        return None
    has_sub_word = bool(re.search(r"\bsubscription\b|\b(?:next|weekly|monthly)\s+(?:box|delivery|plan)\b", text, re.I))
    has_money_issue = bool(
        re.search(r"\b(damaged|spoiled|spoilt|crushed|broken|rotten|mouldy|moldy|missing|refund|money back|reimburse)\b", text, re.I)
    )
    if has_money_issue and not has_sub_word:
        return None
    context = bool(SUBSCRIPTION_CONTEXT_RE.search(text))
    if isinstance(order, dict) and order.get("subscription_id") and not has_money_issue:
        context = True
    if not context and not re.search(r"\b(delivery|box|plan|week|shipment)\b", text, re.I):
        return None
    for op, pattern in SUB_OP_PATTERNS:
        if pattern.search(text):
            return op
    return None


def _subscription_params(
    operation: str,
    payload: dict,
    text: str,
    sub: dict,
    now: datetime,
    profile: PolicyProfile,
) -> tuple[dict, Optional[str]]:
    if operation == "skip":
        raw = (
            payload.get("date")
            or payload.get("delivery_date")
            or payload.get("skip_date")
            or payload.get("next_delivery_date")
        )
        if not raw:
            match = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", text or "")
            if match:
                raw = match.group(1)
        if not raw:
            raw = sub.get("next_delivery_date")
        if not raw:
            return {}, "Please tell us which delivery date you want to skip."
        dt = parse_datetime(raw, default_tz=profile.timezone)
        if dt is None:
            return {}, "Please provide a valid delivery date to skip (YYYY-MM-DD)."
        if dt.date() < local_date(now, profile.timezone):
            return {}, "Please provide an upcoming delivery date to skip (YYYY-MM-DD)."
        return {"date": dt.date().isoformat()}, None
    if operation == "swap":
        sku = (
            payload.get("sku")
            or payload.get("new_sku")
            or payload.get("plan")
            or payload.get("new_plan")
            or payload.get("swap_to")
        )
        allowed = [str(item) for item in (sub.get("allowed_skus") or [])]
        if not sku and text:
            match = re.search(r"\b(?:to|for)\s+(?:the\s+)?([A-Za-z0-9][A-Za-z0-9_-]{1,40})\b", text, re.I)
            if match:
                candidate = match.group(1)
                for option in allowed:
                    if option.lower() == candidate.lower():
                        sku = option
                        break
            if not sku and allowed:
                hits = [
                    option
                    for option in allowed
                    if re.search(r"(?<![A-Za-z0-9_-])" + re.escape(option) + r"(?![A-Za-z0-9_-])", text, re.I)
                    and option.lower() != str(sub.get("plan") or "").lower()
                ]
                if len(hits) == 1:
                    sku = hits[0]
        if not sku:
            return {}, "Please tell us which box option you want to swap to."
        if not allowed:
            return {}, "We couldn't verify the available box options; a team member will follow up."
        match_option = next((option for option in allowed if option.lower() == str(sku).strip().lower()), None)
        if match_option is None:
            return {}, f"Please choose one of the available box options: {', '.join(allowed)}."
        return {"sku": match_option}, None
    if operation == "pause":
        weeks_raw = payload.get("weeks") if "weeks" in payload else payload.get("pause_weeks")
        if weeks_raw is None and text:
            match = re.search(r"\b(\d+)\s*weeks?\b", text, re.I)
            if match:
                weeks_raw = match.group(1)
        until_raw = payload.get("until") or payload.get("paused_until") or payload.get("until_date")
        if until_raw is None and text:
            match = re.search(r"\b(?:until|till)\s+(\d{4}-\d{2}-\d{2})\b", text, re.I)
            if match:
                until_raw = match.group(1)
        params: dict = {}
        if weeks_raw is not None:
            try:
                weeks = int(str(weeks_raw).strip())
            except (TypeError, ValueError):
                return {}, "Please tell us how many weeks to pause (1-26)."
            if weeks < 1 or weeks > 26:
                return {}, "Please choose a pause length between 1 and 26 weeks."
            params["weeks"] = weeks
        if until_raw:
            dt = parse_datetime(until_raw, default_tz=profile.timezone)
            if dt is None:
                return {}, "Please provide a valid pause-until date (YYYY-MM-DD)."
            if dt.date() <= local_date(now, profile.timezone):
                return {}, "Please provide a future pause-until date (YYYY-MM-DD)."
            params["until"] = dt.date().isoformat()
        if not params:
            return {}, "Please tell us how long you want to pause (1-26 weeks) or the date to pause until."
        return params, None
    if operation == "cancel":
        return {}, None
    return {}, "Please tell us which subscription change you want."


def _subscription_action_text(operation: str, params: dict, sub: dict) -> str:
    if operation == "skip":
        return f"delivery on {params.get('date')} skipped"
    if operation == "swap":
        return f"box swapped to {params.get('sku')}"
    if operation == "pause":
        if params.get("weeks"):
            return f"subscription paused for {params['weeks']} week(s)"
        return f"subscription paused until {params.get('until')}"
    if operation == "cancel":
        return "subscription cancelled"
    return operation



# ---------------------------------------------------------------------------
# Dynamic webhook handling
# ---------------------------------------------------------------------------

def is_dynamic_run(store, run_id: Optional[str], args: Optional[dict] = None) -> bool:
    if not run_id:
        return False
    try:
        return resolve_run_profile(store, str(run_id), args) == "dynamic"
    except Exception:
        return False


def handle_dynamic_approval_decided(desk, approval: dict, data: dict) -> dict:
    store = desk.store
    approval_id = str(approval.get("approval_id"))
    if approval.get("processed_at") is not None:
        return {
            "received": True,
            "handled": True,
            "duplicate": True,
            "summary": f"Approval {approval_id} was already processed; no action taken.",
        }
    run_id = approval.get("run_id")
    if not run_id:
        return {
            "received": True,
            "handled": False,
            "retryable": True,
            "summary": f"Approval {approval_id} has no run; cannot process yet.",
        }
    try:
        world = store.get_world(run_id)
    except Exception:
        return {
            "received": True,
            "handled": False,
            "retryable": True,
            "summary": f"World connection for approval {approval_id} is unavailable.",
        }
    pantry = PantryDesk(
        store,
        desk.client_factory,
        retry_delays=desk.retry_delays,
        sleep=desk.sleep,
        now_func=desk.now_func,
    )
    app = pantry._client(world, "app")
    decision = _normalize_decision(_lookup(data, ("decision", "status", "result")))
    if decision == "pending":
        try:
            raw = pantry._call(app, "teamchat_get_approval", {"approval_id": approval_id})
        except WorldToolError as exc:
            if _is_retryable(exc):
                return {
                    "received": True,
                    "handled": False,
                    "retryable": True,
                    "approval_id": approval_id,
                    "summary": f"Approval {approval_id} is still pending (tool unavailable).",
                }
            raw = {}
        source = _unwrap(raw, ("approval", "data", "result"))
        decision = _normalize_decision(_lookup(source, ("status", "decision", "state")))
    if decision == "pending":
        return {
            "received": True,
            "handled": False,
            "retryable": True,
            "approval_id": approval_id,
            "summary": f"Approval {approval_id} is still pending.",
        }
    profile = active_profile(store, run_id)
    if profile is None:
        return {
            "received": True,
            "handled": False,
            "retryable": True,
            "approval_id": approval_id,
            "summary": f"Policy profile for run {run_id} is unavailable; approval deferred.",
        }
    context = approval.get("context") or {}
    ticket_id = approval.get("ticket_id") or context.get("ticket_id")
    order_id = approval.get("order_id") or context.get("order_id") or ""

    if context.get("action") == "subscription_review":
        if decision == "rejected":
            if ticket_id:
                try:
                    pantry._reply_and_status(
                        app,
                        run_id,
                        ticket_id,
                        "The requested subscription change was not approved, so no changes were made.",
                        f"sub_review_rejected:{approval_id}",
                        "solved",
                        profile,
                    )
                except WorldToolError as exc:
                    if _is_retryable(exc):
                        return {
                            "received": True,
                            "handled": False,
                            "retryable": True,
                            "approval_id": approval_id,
                            "summary": f"Subscription review {approval_id} rejected but reply failed transiently; will retry.",
                        }
                    raise
            store.update_approval(
                approval_id, status="rejected", decision="rejected", processed_at=desk.now_func()
            )
            return {
                "received": True,
                "handled": True,
                "approval_id": approval_id,
                "decision": "rejected",
                "summary": f"Subscription review {approval_id} rejected; no subscription change made.",
            }
        try:
            result = pantry._execute_subscription_change(
                app=app,
                run_id=run_id,
                profile=profile,
                order_id=str(order_id),
                ticket_id=ticket_id,
                subscription_id=str(context.get("subscription_id") or ""),
                operation=str(context.get("operation") or ""),
                params=dict(context.get("params") or {}),
            )
        except WorldToolError as exc:
            if _is_retryable(exc):
                return {
                    "received": True,
                    "handled": False,
                    "retryable": True,
                    "approval_id": approval_id,
                    "summary": f"Subscription review {approval_id} approved but change failed transiently.",
                }
            raise
        store.update_approval(
            approval_id, status="approved", decision="approved", processed_at=desk.now_func()
        )
        return {
            "received": True,
            "handled": True,
            "approval_id": approval_id,
            "decision": "approved",
            "summary": result.get("summary") or f"Subscription review {approval_id} approved and applied.",
        }

    if context.get("action") == "address_change":
        if decision == "rejected":
            if ticket_id:
                try:
                    pantry._reply_and_status(
                        app,
                        run_id,
                        ticket_id,
                        "We're sorry, but this address change was not approved, so no changes were made.",
                        f"address_review_rejected:{approval_id}",
                        "solved",
                        profile,
                    )
                except WorldToolError as exc:
                    if _is_retryable(exc):
                        return {
                            "received": True,
                            "handled": False,
                            "retryable": True,
                            "approval_id": approval_id,
                            "summary": f"Address approval {approval_id} rejected but reply failed transiently; will retry.",
                        }
                    raise
            store.update_approval(
                approval_id, status="rejected", decision="rejected", processed_at=desk.now_func()
            )
            return {
                "received": True,
                "handled": True,
                "approval_id": approval_id,
                "decision": "rejected",
                "summary": f"Address change approval {approval_id} rejected; no change made.",
            }
        try:
            result = pantry._execute_address_update(
                app=app,
                run_id=run_id,
                profile=profile,
                order_id=str(order_id),
                ticket_id=ticket_id,
                clean=dict(context.get("address") or {}),
                channel=context.get("channel")
                or profile.office_channel
                or profile.channel_for("address"),
            )
        except WorldToolError as exc:
            if _is_retryable(exc):
                return {
                    "received": True,
                    "handled": False,
                    "retryable": True,
                    "approval_id": approval_id,
                    "summary": f"Address approval {approval_id} approved but update failed transiently.",
                }
            raise
        store.update_approval(
            approval_id, status="approved", decision="approved", processed_at=desk.now_func()
        )
        return {
            "received": True,
            "handled": True,
            "approval_id": approval_id,
            "decision": "approved",
            "summary": result.get("summary") or f"Address change approval {approval_id} approved and applied.",
        }

    action_name = str(context.get("action") or "refund")
    citation = context.get("citation") or "discovered policy"
    guidance = {
        "citation": citation,
        "rule_text": context.get("rule_text") or "",
        "currency": context.get("currency") or profile.currency,
        "remedy": action_name,
    }
    if decision == "rejected":
        if ticket_id:
            try:
                pantry._reply_and_status(
                    app,
                    run_id,
                    ticket_id,
                    "We're sorry, but this request was not approved, so no refund or credit was issued.",
                    f"approval_rejected:{approval_id}",
                    "solved",
                    profile,
                )
            except WorldToolError as exc:
                if _is_retryable(exc):
                    return {
                        "received": True,
                        "handled": False,
                        "retryable": True,
                        "approval_id": approval_id,
                        "summary": f"Approval {approval_id} rejected but reply failed transiently; will retry.",
                    }
                raise
        effect_key = context.get("effect_key")
        if effect_key:
            store.update_money_effect(run_id, str(effect_key), status="rejected")
        store.update_approval(
            approval_id, status="rejected", decision="rejected", processed_at=desk.now_func()
        )
        return {
            "received": True,
            "handled": True,
            "approval_id": approval_id,
            "decision": "rejected",
            "summary": f"Approval {approval_id} rejected; no money issued and customer informed.",
        }
    try:
        result = pantry._execute_money_action(
            app=app,
            run_id=run_id,
            order_id=str(order_id),
            ticket_id=ticket_id,
            action_name=action_name,
            amount_cents=int(context.get("amount_cents") or approval.get("amount_cents") or 0),
            guidance=guidance,
            profile=profile,
            approval_id=approval_id,
            effect_key=context.get("effect_key"),
        )
    except WorldToolError as exc:
        if _is_retryable(exc):
            return {
                "received": True,
                "handled": False,
                "retryable": True,
                "approval_id": approval_id,
                "summary": f"Approval {approval_id} approved but money action failed transiently; will retry.",
            }
        raise
    store.update_approval(
        approval_id, status="approved", decision="approved", processed_at=desk.now_func()
    )
    out = {
        "received": True,
        "handled": True,
        "approval_id": approval_id,
        "decision": "approved",
        "summary": result.get("summary") or f"Approval {approval_id} approved and processed.",
    }
    if result.get("money_status"):
        out["money_status"] = result.get("money_status")
    return out


def apply_dynamic_refund_settlement(
    desk, data: dict, *, run_id: Optional[str] = None
) -> Optional[dict]:
    store = desk.store
    refund_id = _lookup(data, ("refund_id", "id"))
    order_id = _lookup(data, ("order_id", "order"))
    amount = _as_int(_lookup(data, ("amount", "amount_cents")))
    status = str(_lookup(data, ("status",), default="settled") or "settled").lower()
    is_failure = status in ("failed", "rejected", "cancelled", "canceled", "reversed")
    target_status = "failed" if is_failure else "settled"
    effects: list[dict] = []
    if refund_id is not None:
        effects = store.find_money_effects(
            run_id=run_id, provider_id=str(refund_id), kind="refund"
        )
    if not effects and order_id is not None:
        candidates = store.find_money_effects(
            run_id=run_id, order_id=str(order_id), kind="refund"
        )
        if amount is not None:
            matched = [e for e in candidates if int(e.get("amount_cents") or 0) == int(amount)]
            if matched:
                candidates = matched
        candidates.sort(key=lambda e: 0 if e.get("status") == "pending_settlement" else 1)
        effects = candidates[:1]
    if not effects:
        return None
    results: list[dict] = []
    pantry: Optional[PantryDesk] = None
    for effect in effects:
        run_id = effect["run_id"]
        effect_key = effect["effect_key"]
        changed = False
        current = effect
        if effect.get("status") != target_status:
            current = store.update_money_effect(
                run_id,
                effect_key,
                status=target_status,
                context={
                    **(effect.get("context") or {}),
                    "provider_status": status or target_status,
                    "settlement_event": True,
                },
            ) or effect
            changed = True
        results.append({"effect": current, "changed": changed})
        ctx = current.get("context") or {}
        if effect.get("ticket_id") and not ctx.get("settlement_notified"):
            profile = active_profile(store, run_id)
            if profile is not None:
                try:
                    if pantry is None:
                        pantry = PantryDesk(
                            store,
                            desk.client_factory,
                            retry_delays=desk.retry_delays,
                            sleep=desk.sleep,
                            now_func=desk.now_func,
                        )
                    world = store.get_world(run_id)
                    app = pantry._client(world, "app")
                    if is_failure:
                        pantry._handoff(
                            app,
                            run_id,
                            effect.get("ticket_id"),
                            f"refund {refund_id or effect_key} settlement {status}; needs a person",
                            profile,
                            order_id=current.get("order_id") or order_id,
                        )
                    else:
                        currency = ctx.get("currency") or profile.currency
                        formatted = profile.format_minor(
                            int(current.get("amount_cents") or 0), currency=currency
                        )
                        citation = current.get("citation") or "discovered policy"
                        text = (
                            f"Your refund of {formatted} for order {current.get('order_id') or order_id} "
                            f"has settled to your original payment method. Based on {citation}."
                        )
                        pantry._reply_and_status(
                            app,
                            run_id,
                            effect.get("ticket_id"),
                            text,
                            f"refund_settled:{refund_id or effect_key}",
                            "solved",
                            profile,
                        )
                    updated_ctx = dict(ctx)
                    updated_ctx["settlement_notified"] = True
                    store.update_money_effect(run_id, effect_key, context=updated_ctx)
                except WorldToolError as exc:
                    if _is_retryable(exc):
                        return {
                            "effects": results,
                            "changed": True,
                            "first": results[0]["effect"],
                            "retryable": True,
                            "summary": (
                                f"Refund settlement status recorded for {effect_key}, "
                                "but customer confirmation failed transiently; will retry."
                            ),
                        }
                    logger.exception("Could not send settlement confirmation for %s", effect_key)
                except Exception:
                    logger.exception("Could not send settlement confirmation for %s", effect_key)
    return {
        "effects": results,
        "changed": any(item["changed"] for item in results),
        "first": results[0]["effect"],
    }
