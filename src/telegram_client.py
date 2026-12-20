"""Small, testable Telegram Bot API client."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import sleep, time
from urllib.parse import urlencode

import requests


class TelegramError(RuntimeError):
    """Raised when Telegram rejects a notification."""


class TelegramTransientError(TelegramError):
    """Raised after retrying a temporary Telegram transport/API failure."""


class TelegramAttemptError(TelegramError):
    """One non-retried API attempt with an explicit durable-guard outcome."""

    def __init__(self, message: str, *, outcome: str, retry_after_at: datetime | None = None) -> None:
        super().__init__(message)
        self.outcome = outcome
        self.retry_after_at = retry_after_at


SEND_ATTEMPTS = 3
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
MAX_GUARDED_ATTEMPTS = 3
MAX_INLINE_RETRY_DELAY_SECONDS = 30
FAILED_RECIPIENT_RETRIES = 1
MAX_FAILED_RECIPIENT_RETRIES = 3
# Public text has enough room for one complete evidence sentence.  Photo
# captions keep their separate 40-character layout contract in the photo
# delivery modules.
PUBLIC_TEXT_MAX_CHARS = 60
SCHEDULED_BRIEF_MAX_CHARS = 4096  # Telegram sendMessage hard limit
PUBLIC_SUMMARY_VERSION = "public-summary-v4"
MINI_APP_INLINE_BUTTON_TEXT = "📡 D.iNV Detector"
MINI_APP_MENU_BUTTON_TEXT = "📡D.iNV"
PRSTK_RISK_LEVELS = frozenset({"R0", "R1", "R2", "R3", "R4"})
_RISK_ICONS = {"R0": "🟢", "R1": "🟢", "R2": "🟡", "R3": "🟠", "R4": "🔴"}
# This is intentionally a Unicode-range filter instead of a short list.  A
# relay can prepend a flag, skin-tone sequence, keycap or a newer pictograph;
# all of those are decorations and must not become a second public identity.
_PUBLIC_ICON_RE = re.compile(
    r"(?:[#*0-9]\ufe0f?\u20e3|[\U0001F1E6-\U0001F1FF]{2}|"
    r"[\U0001F000-\U0001FAFF\u2300-\u23FF\u2600-\u27BF]"
    r"(?:\ufe0e|\ufe0f|[\U0001F3FB-\U0001F3FF]|\u200d)*)",
    flags=re.UNICODE,
)
PUBLIC_MESSAGE_KINDS = frozenset({"risk_alert", "financialjuice", "scheduled_brief"})
_RISK_CATEGORIES = {"R0": "市場觀察", "R1": "市場觀察", "R2": "市場觀察", "R3": "市場風險", "R4": "重大風險"}
_GENERIC_PUBLIC_LABELS = frozenset({
    "市場觀察", "市場風險", "重大風險", "市場待核對", "市場資訊待核對",
    "資料待核對", "資訊待核對", "資訊待核對。", "快訊", "價格訊號", "重大事件", "重要事件",
})

_FJ_INVALID_FACT_PATTERNS = (
    re.compile(r"^(?:[📰🟢🟡🟠🔴⚪⚫🟣]\s*)?(?:undefined|financialjuice|morning\s+juice)(?:\s+公開)?(?:新聞|快訊)?(?:\s|[（(]|[-–—]|$)", re.IGNORECASE),
    re.compile(r"(?:關聯市場|資料待更新|報價待取得|資訊待核對)", re.IGNORECASE),
    re.compile(r"[-–—]\s*\.?$"),
    re.compile(r"[🟢🟡🟠🔴⚪⚫🟣]\s*[。！？!?，,、:：；;.\s]*$"),
)


def _failed_recipient_retry_count() -> int:
    """Return a bounded retry count for recipients that had transient errors.

    ``send_brief`` already performs its own transport/API retry cycle.  This
    second, recipient-scoped cycle is deliberately small: it prevents one
    Telegram edge reset from permanently losing a recipient while avoiding a
    long-running workflow or duplicate sends to recipients that already
    succeeded.  An invalid environment value falls back to the safe default.
    """
    raw = os.environ.get("TELEGRAM_FAILED_RECIPIENT_RETRIES", "").strip()
    if not raw:
        return FAILED_RECIPIENT_RETRIES
    try:
        return max(0, min(MAX_FAILED_RECIPIENT_RETRIES, int(raw)))
    except ValueError:
        return FAILED_RECIPIENT_RETRIES


@dataclass(frozen=True)
class TelegramResult:
    message_id: int
    sent_at: int | None = None


def _telegram_sent_at(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


@dataclass(frozen=True)
class TelegramDelivery:
    """Outcome for one configured Telegram recipient."""

    chat_id: str
    result: TelegramResult | None = None
    error: str | None = None

    @property
    def delivered(self) -> bool:
        return self.result is not None


@dataclass(frozen=True)
class PhotoDeliveryReceipt:
    """Auditable result for one sendPhoto call without storing private content."""

    alert_id: str
    release_id: str
    snapshot_id: str
    chat_id_hash: str
    status: str
    message_id: int | None = None
    error_class: str | None = None
    # Kept internal to the process; only a short hash is safe to persist.
    telegram_file_id: str | None = None
    telegram_file_id_hash: str | None = None
    # Correlates the Telegram receipt with the exact source observation used
    # to produce the published alert.  Kept last with a default for backward
    # compatibility with existing positional test fixtures.
    observation_id: str = ""
    sent_at: int | None = None


@dataclass(frozen=True)
class TextDeliveryReceipt:
    """Auditable result for one non-Creator text delivery."""

    alert_id: str
    release_id: str
    snapshot_id: str
    chat_id_hash: str
    status: str
    message_id: int | None = None
    error_class: str | None = None
    observation_id: str = ""
    prstk_risk_level: str = "R2"
    sent_at: int | None = None
    snapshot_error: str | None = None


def _confirm_text_snapshot(
    receipt: TextDeliveryReceipt, chat_id: str, confirm: Callable[[str, int], None] | None,
) -> TextDeliveryReceipt:
    if confirm is None or receipt.status != "delivered":
        return receipt
    if receipt.sent_at is None:
        return replace(receipt, snapshot_error="snapshot_send_timestamp_missing")
    try:
        confirm(chat_id, receipt.sent_at)
    except Exception:  # Pages-side failure must never block Telegram
        return replace(receipt, snapshot_error="snapshot_confirmation_failed")
    return receipt


def canonical_prstk_risk_level(event: dict[str, object] | None) -> str:
    """Read the canonical R0–R4 risk field at the notification boundary.

    Production producers should always attach ``prstk_risk_level`` before a
    sender is called.  The small label mapping is retained for older event
    records so a missing canonical field is not silently turned into an
    arbitrary R2 when an unambiguous legacy label is available.
    """
    if not isinstance(event, dict):
        return "R2"
    nested = event.get("prstk_risk")
    candidates = [
        nested.get("prstk_risk_level") if isinstance(nested, dict) else None,
        event.get("prstk_risk_level"),
    ]
    for value in candidates:
        level = str(value or "").strip().upper()
        if level in PRSTK_RISK_LEVELS:
            return level
    legacy = str(event.get("risk_level") or event.get("importance") or "").strip().casefold()
    legacy_map = {
        "觀察": "R1", "持續觀察": "R1", "市場待核對": "R1", "normal": "R1",
        "警戒": "R3", "warning": "R3", "高波動": "R2", "波動擴大": "R2",
        "高風險": "R4", "high-risk": "R4", "high risk": "R4",
    }
    if legacy in legacy_map:
        return legacy_map[legacy]
    return "R2"


@dataclass(frozen=True)
class DeliverySummary:
    """Aggregate outcome without exposing recipient identifiers in logs."""

    delivered_count: int
    failed_count: int
    failed_recipient_hashes: tuple[str, ...]

    @property
    def any_delivered(self) -> bool:
        return self.delivered_count > 0


def summarize_deliveries(deliveries: tuple[TelegramDelivery, ...] | list[TelegramDelivery]) -> DeliverySummary:
    failed = [item for item in deliveries if not item.delivered]
    return DeliverySummary(
        delivered_count=len(deliveries) - len(failed),
        failed_count=len(failed),
        failed_recipient_hashes=tuple(
            hashlib.sha256(item.chat_id.encode("utf-8")).hexdigest()[:12] for item in failed
        ),
    )


def validate_brief(text: str) -> None:
    """Enforce the watch-friendly brief format before sending."""
    if not text.strip():
        raise ValueError("快報內容不可空白。")
    limit = SCHEDULED_BRIEF_MAX_CHARS if "\n" in text else PUBLIC_TEXT_MAX_CHARS
    if len(text) > limit:
        raise ValueError(f"快報超過 {limit} 字，目前為 {len(text)} 字：{text}")


def _guarded_retry_delay(retry_after_at: datetime | None, deadline: datetime) -> float | None:
    """Honor Telegram's explicit retry time only when it fits the live deadline."""
    if retry_after_at is None:
        return None
    now = datetime.now(UTC)
    retry_at = retry_after_at.astimezone(UTC)
    deadline_at = deadline.astimezone(UTC)
    delay = max(0.0, (retry_at - now).total_seconds())
    remaining = (deadline_at - now).total_seconds()
    if delay > MAX_INLINE_RETRY_DELAY_SECONDS or remaining <= 0 or delay >= remaining:
        return None
    return delay


def _clean_public_fragment(value: object) -> str:
    """Remove transport/attribution noise before selecting a public clause."""
    source = " ".join(str(value or "").replace("\n", " ").split()).strip()
    source = re.sub(r"https?://\S+", "", source).strip(" ｜|,，:：")
    source = re.sub(
        r"^(?:translation|original headline|headline|ai commentary|possible impact|"
        r"possible linkage|why important|importance(?: score)?|事件|為何重要|可能連動|股市觀察)\s*[:：]\s*",
        "",
        source,
        flags=re.IGNORECASE,
    )
    source = re.sub(
        r"^(?:據|根據)\s*[《「\"']([^》」\"']+)[》」\"']\s*"
        r"(?:報導|指出|稱|消息稱)?\s*[,，:：]?\s*",
        "",
        source,
    )
    if re.match(r"^(?:據|根據)\s*[《「\"']", source) and not re.search(r"[》」\"']", source):
        return ""
    # A relay attribution is provenance, not the event itself.  Removing the
    # generic speaker wrapper keeps the subject/action that follows visible;
    # named institutions and people (for example ``聯準會表示``) are kept.
    source = re.sub(
        r"^(?:[0-9一二兩三四五六七八九十百多]+名)?(?:匿名)?消息人士\s*"
        r"(?:表示|指出|稱|称|說|说|宣稱|宣称)\s*[:：,，]?\s*",
        "",
        source,
    )
    return source.strip(" ｜|,，:：")


def _strip_public_icons(value: object) -> str:
    """Remove caller decorations before the one canonical icon is rebuilt."""
    return _PUBLIC_ICON_RE.sub(" ", str(value or ""))


_FACT_ACTION_RE = re.compile(
    r"(?:表示|指出|宣稱|宣称|宣布|公布|發布|发布|更新|完成|組成|组成|影響|上漲|上升|下跌|下降|升息|降息|"
    r"中斷|中断|供應|供给|簽署|簽約|簽|簽訂|達|高於|低於|發射|发射|擊落|击落|攔截|拦截|"
    r"摧毀|摧毁|扣押|封鎖|封锁|撤離|撤离|否認|否认|可能|擬|拟|"
    r"考慮|考虑|評估|评估|計劃|計畫|计划|擁有|拥有|具備|具备|達到|达到|容量|攻擊|攻击|會面|会面|討論|讨论|發表|发表|推出|部署|"
    r"said|says|announc|report|rise|fall|jump|drop|increase|decrease|disrupt|supply|rate|outlook|earnings|guidance|forecast|profit|revenue|policy)",
    re.IGNORECASE,
)
_CONDITION_START_RE = re.compile(r"(如果|若|除非|if|unless)", re.IGNORECASE)
def _structured_scalar(value: object) -> str:
    """Render one already-parsed fact value without inventing text."""
    if value in (None, "") or isinstance(value, bool):
        return ""
    if isinstance(value, dict):
        direct = next(
            (value.get(key) for key in ("text", "fact", "normalized_fact", "what_happened", "summary")
             if value.get(key) not in (None, "")),
            None,
        )
        if direct not in (None, ""):
            return _structured_scalar(direct)
        number = value.get("value", value.get("number"))
        unit = value.get("unit")
        if number not in (None, ""):
            return "".join(part for part in (str(number).strip(), str(unit or "").strip()) if part)
        return ""
    if isinstance(value, (list, tuple, set)):
        return "、".join(item for item in (_structured_scalar(item) for item in value) if item)
    return _clean_public_fragment(value)


def _join_fact_words(left: str, right: str) -> str:
    if not left:
        return right
    if not right:
        return left
    if re.search(r"[A-Za-z0-9]$", left) and re.match(r"[A-Za-z0-9]", right):
        return f"{left} {right}"
    return left + right


def structured_public_fact(record: object) -> dict[str, object]:
    """Build a short-summary fact from parsed fields, never from clipped text.

    Producers may supply ``structured_fact``/``fact`` as a mapping containing
    subject, action, object, numbers, condition and result.  The helper is
    deliberately conservative: a subject/action pair without an object or
    result is incomplete and is not allowed to become a public fragment.
    """
    if not isinstance(record, dict):
        return {"text": "", "complete": False, "reason": "missing_structured_fact", "evidence_fields": []}
    candidates: list[tuple[str, dict[str, object]]] = []
    direct_candidates: list[tuple[str, str]] = []
    for field in ("structured_fact", "fact", "summary_facts", "fact_projection"):
        value = record.get(field)
        if isinstance(value, dict):
            candidates.append((field, value))
        elif isinstance(value, list):
            candidates.extend(
                (f"{field}[{index}]", item)
                for index, item in enumerate(value)
                if isinstance(item, dict)
            )
    # Parsed event text is a source fact, not a pre-clipped notification.  It
    # is a fallback only after an explicitly structured projection, but all
    # candidates are evaluated before selecting one.  The previous
    # first-match behavior allowed a short title such as "更節能" to win over
    # the complete event stored in ``event``.
    for field in (
        "event", "what_happened", "chinese_translation", "vendor_translation",
        "headline", "original_headline", "vendor_original_headline",
    ):
        value = _structured_scalar(record.get(field))
        if value:
            direct_candidates.append((field, value))

    evaluated: list[tuple[int, int, str, dict[str, object]]] = []

    def add_evaluated(
        source_field: str,
        direct: str,
        projection: dict[str, object],
        *,
        complete_override: bool | None = None,
    ) -> None:
        complete = _fact_text_is_complete(direct) if complete_override is None else complete_override
        evidence = projection.get("evidence_fields")
        if not isinstance(evidence, list):
            evidence = [source_field]
        evaluated.append((
            1 if complete else 0,
            _fact_text_quality(direct),
            source_field,
            {
                "text": direct,
                "complete": complete,
                "reason": "" if complete else "structured_fact_incomplete",
                "evidence_fields": [str(item) for item in evidence],
            },
        ))

    for source_field, candidate in candidates:
        direct = _structured_scalar(candidate.get("text") or candidate.get("fact_text"))
        if direct:
            add_evaluated(source_field, direct, {"evidence_fields": [source_field]})
            continue
        subject = _structured_scalar(candidate.get("subject") or candidate.get("actor") or candidate.get("entity"))
        action = _structured_scalar(candidate.get("action") or candidate.get("verb"))
        target = _structured_scalar(candidate.get("object") or candidate.get("target") or candidate.get("topic"))
        numbers = _structured_scalar(candidate.get("key_numbers") or candidate.get("numbers") or candidate.get("material_numbers"))
        condition = _structured_scalar(candidate.get("condition") or candidate.get("conditions"))
        result = _structured_scalar(candidate.get("result") or candidate.get("consequence") or candidate.get("outcome"))
        certainty = _structured_scalar(candidate.get("certainty") or candidate.get("qualification"))
        attribution = _structured_scalar(candidate.get("attribution"))
        if attribution.casefold() in {"financialjuice", "fj", "source", "來源"}:
            attribution = ""
        composed = ""
        for part in (certainty, attribution, subject, action, target):
            composed = _join_fact_words(composed, part)
        if condition and result:
            condition_result = condition
            if result not in condition_result:
                condition_result = f"{condition_result}，{result}"
            composed = _join_fact_words(composed, condition_result)
        else:
            composed = _join_fact_words(composed, numbers)
            composed = _join_fact_words(composed, condition or result)
        composed = _clean_public_fragment(composed)
        if composed:
            structured_complete = bool(
                subject and action and (target or numbers or condition or result)
                and len(composed.rstrip("。！？.!?")) >= 8
                and _conditional_fact_is_complete(composed)
                and not any(pattern.search(composed) for pattern in _FJ_INVALID_FACT_PATTERNS)
            )
            add_evaluated(source_field, composed, {"evidence_fields": [source_field, *[key for key, value in (
                ("subject", subject), ("action", action), ("object", target),
                ("key_numbers", numbers), ("condition", condition), ("result", result),
            ) if value]]}, complete_override=structured_complete)

    for source_field, direct in direct_candidates:
        add_evaluated(source_field, direct, {"evidence_fields": [source_field]})

    if evaluated:
        # Completeness dominates brevity.  Quality then favors a concrete
        # object, named subject and material number over a generic verb-only
        # clause while retaining deterministic behavior.
        _, _, _, projection = max(evaluated, key=lambda item: (item[0], item[1], -len(str(item[3].get("text") or ""))))
        return projection
    return {"text": "", "complete": False, "reason": "missing_structured_fact", "evidence_fields": []}


def _fact_text_is_complete(text: str) -> bool:
    """Return whether a source fact can stand alone as a public sentence."""
    value = _clean_public_fragment(text).strip()
    if not value or len(value.rstrip("。！？.!?")) < 8:
        return False
    attributed_statement = False
    if not _FACT_ACTION_RE.search(value):
        # A speaker-attributed relay can be complete even when its claim does
        # not contain one of the generic action verbs (for example, a minister
        # saying that talks were successful).  Keep the structural validation
        # in the shared FJ contract so ingress, monitor and sender agree.
        from src.financialjuice_summary_contract import is_complete_attributed_statement

        attributed_statement = is_complete_attributed_statement(value)
    if (not attributed_statement and not _FACT_ACTION_RE.search(value)) or not _conditional_fact_is_complete(value):
        return False
    if any(pattern.search(value) for pattern in _FJ_INVALID_FACT_PATTERNS):
        return False
    # These are unresolved references when no qualifying object follows.  A
    # longer source sentence containing the concrete proposal is evaluated as
    # a separate candidate and can still pass.
    if re.search(r"(?:考慮|考虑|評估|评估)\s*(?:一項|一项)?\s*(?:提議|提议|提案|proposal)\s*[。.!！]?$", value, re.IGNORECASE):
        return False
    if re.fullmatch(r"(?:更|較為|更加)?(?:省錢|省钱|節能|节能|有效率|efficient)\s*[。.!！]?", value, re.IGNORECASE):
        return False
    return bool(re.search(r"[\u4e00-\u9fffA-Za-z0-9]", value))


def _fact_text_quality(text: str) -> int:
    """Score specificity without using an opaque model or external service."""
    value = _clean_public_fragment(text)
    score = 0
    if re.search(r"[\u4e00-\u9fffA-Za-z]{2,}", value):
        score += 1
    if re.search(r"[\u4e00-\u9fffA-Za-z]+\s*(?:表示|指出|宣布|公布|考慮|考虑|擬|拟|將|将|下跌|上漲|上升|下降)", value):
        score += 2
    if re.search(r"\d+(?:\.\d+)?\s*(?:%|％|億|億美元|美元|萬|點|家|年|月|日)?", value):
        score += 3
    if re.search(r"(?:因|由於|由于|較|比|相較|超過|觸及|觸|對|与|和|以及|並|並且)", value):
        score += 2
    if re.search(r"(?:標普|道瓊|Nasdaq|費半|聯準會|美國|台灣|Meta|Nvidia|輝達|伊朗|革命衛隊|MQ-9|荷姆茲|油輪|晶片)", value, re.IGNORECASE):
        score += 2
    return score


def _conditional_fact_is_complete(text: str) -> bool:
    """Require both halves of 如果／若／除非 statements."""
    for match in _CONDITION_START_RE.finditer(text):
        tail = text[match.end():]
        sentence = re.split(r"[。！？.!?;；]", tail, maxsplit=1)[0]
        keyword = match.group(1).casefold()
        if keyword in {"除非", "unless"}:
            if not re.search(r"(?:，|,).*(?:否則|否则|不然|才會|才会|才將|才将|otherwise)", sentence, re.IGNORECASE):
                return False
        elif not re.search(r"(?:，|,).*(?:則|则|就|將|将|會|会|可能|因此|then|would|will)", sentence, re.IGNORECASE):
            return False
    return True


def _is_usable_financialjuice_fact(value: object) -> bool:
    """Reject source envelopes and market-status fragments as FJ facts."""
    text = _clean_public_fragment(value)
    if not text or "…" in text or "..." in text:
        return False
    if re.search(r"https?://|www\.", text, flags=re.IGNORECASE):
        return False
    if text.casefold() in {"直播影片", "直播", "影片", "embed", "live", "financialjuice", "morning juice"}:
        return False
    if re.fullmatch(r"[🟢🟡🟠🔴⚪⚫🟣\s。！？!?，,、:：|｜()（）\[\]{}]*", text):
        return False
    if any(pattern.search(text) for pattern in _FJ_INVALID_FACT_PATTERNS):
        return False
    return _fact_text_is_complete(text)


def _semantic_excerpt(value: str, limit: int, *, allow_char_cut: bool = True) -> str:
    """Fit one fact without ellipses or an incomplete English word.

    A public alert is either a complete readable clause or no alert.  The
    ``allow_char_cut`` argument remains for compatibility with older callers,
    but character cutting is deliberately no longer permitted at this public
    boundary.
    """
    text = _clean_public_fragment(value)
    if limit <= 0 or not text or "…" in text or "..." in text:
        return ""
    if len(text) > limit:
        # These are deterministic relay-word reductions, not a character
        # slice: the factual subject, action and object remain intact.
        text = re.sub(r"\bemergency\s+(?=liquidity\s+support)", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s+liquidity\s+support\s+measures(?=\.?$)", " liquidity support", text, flags=re.IGNORECASE)
        text = re.sub(r"\btelecommunications\s+infrastructure\b", "infrastructure", text, flags=re.IGNORECASE)
        text = " ".join(text.split())
        if not text or "…" in text or "..." in text:
            return ""
    if len(text) <= limit:
        return text
    # Do not mistake the full stop in abbreviations such as ``U.S.`` for a
    # sentence boundary.  Without this guard a bounded English headline can
    # lose its subject and start at the word after the abbreviation.
    protected = re.sub(r"\b([A-Z])\.", r"\1<dot>", text)
    clauses = [
        part.replace("<dot>", ".").strip()
        for part in re.split(r"(?<=[。！？；.!?;])(?:\s+|$)", protected)
        if part.strip()
    ]
    for clause in clauses:
        # A period in U.S., Inc., etc. is not a complete sentence boundary.
        if re.search(r"(?:\b[A-Za-z]\.)+$", clause):
            continue
        if len(clause) <= limit:
            return clause
    # Never turn a truncated title into a sentence by appending punctuation.
    # Callers must provide a complete clause or the content gate suppresses it.
    return ""


def summarize_public_message(
    text: str,
    *,
    prstk_risk_level: str = "R2",
    limit: int = PUBLIC_TEXT_MAX_CHARS,
    message_kind: str = "risk_alert",
    label: str | None = None,
) -> str:
    """Create one deterministic, evidence-grounded public Telegram summary.

    Risk is deliberately an internal-only field.  The public contract keeps
    the colour cue but never exposes ``R0``-``R4``.  Existing risk tokens,
    colour icons, generic taxonomy labels and wrappers are normalized instead
    of being stacked by downstream senders.  Facts are selected at segment or
    sentence boundaries; raw source text is never blindly cut before cleanup.
    """
    if limit <= 0:
        return ""
    # Preview-spec scheduled reports are multi-line by design; the one-line
    # summarizer must not collapse them (that turned the five daily reports
    # into a single truncated sentence). Preserve valid preview text as-is.
    if str(message_kind or "").strip().casefold() == "scheduled_brief" and "\n" in str(text or ""):
        # Transport never re-gates a producer-checked report: keep it whole,
        # truncating only at a line boundary to Telegram's 4096-char limit.
        preview = str(text).strip()
        if len(preview) <= SCHEDULED_BRIEF_MAX_CHARS:
            return preview
        kept: list[str] = []
        total = 0
        for line in preview.splitlines():
            add = len(line) + (1 if kept else 0)
            if total + add > SCHEDULED_BRIEF_MAX_CHARS:
                break
            kept.append(line)
            total += add
        return "\n".join(kept) or preview[:SCHEDULED_BRIEF_MAX_CHARS]
    level = str(prstk_risk_level or "R2").upper()
    if level not in PRSTK_RISK_LEVELS:
        level = "R2"
    kind = str(message_kind or "risk_alert").strip().casefold()
    if kind not in PUBLIC_MESSAGE_KINDS:
        kind = "risk_alert"
    source = " ".join(_strip_public_icons(text).split())
    # Preserve the vendor score while removing any existing severity token.
    fj_match = re.search(r"FJ\s*\d+(?:\.\d+)?\s*/\s*10", source, flags=re.IGNORECASE)
    # Remove all caller-provided icons and risk tokens before rebuilding the
    # canonical prefix. This guarantees ``R2｜...｜R2`` cannot leak through.
    source = re.sub(r"(?<![A-Za-z0-9])R[0-4](?![A-Za-z0-9])\s*[｜|:]?", "", source, flags=re.IGNORECASE)
    source = re.sub(r"\s*FJ\s*\d+(?:\.\d+)?\s*/\s*10\s*[｜|:]?", "", source, flags=re.IGNORECASE)
    segments = []
    for part in re.split(r"[｜|]", source):
        cleaned = _clean_public_fragment(part)
        if (
            cleaned
            and cleaned not in _GENERIC_PUBLIC_LABELS
            and not re.search(r"\bundefined\b", cleaned, flags=re.IGNORECASE)
            and not re.match(r"^(?:https?://|www\.)", cleaned, flags=re.IGNORECASE)
            and "…" not in cleaned
            and "..." not in cleaned
        ):
            segments.append(cleaned)
    if kind == "financialjuice" or fj_match:
        if not fj_match:
            fj_match = re.search(r"FJ\s*\d+(?:\.\d+)?\s*/\s*10", str(text or ""), flags=re.IGNORECASE)
        if not fj_match:
            return ""
        fj_score = re.sub(r"\s+", " ", fj_match.group(0)).strip()
        # FJ's vendor importance is evidence metadata, not a replacement for
        # the PRStK risk grade.  The risk remains in the receipt/audit only.
        head = f"🟣 {fj_score}｜"
        category = ""
    elif kind == "scheduled_brief":
        known_labels = {"晨報", "台股盤前", "台股盤中", "台股午盤", "台股收盤前", "台股盤後", "美股盤前", "盤中", "午報", "午盤", "盤後", "美股開盤", "市場簡報"}
        scheduled_label = str(label or "").strip()
        if not scheduled_label and segments and segments[0] in known_labels:
            scheduled_label = segments[0]
        scheduled_label = scheduled_label or "市場簡報"
        # The label is structured metadata, not a second body fact.
        if segments and segments[0].casefold() == scheduled_label.casefold():
            segments = segments[1:]
        head = f"📊 {scheduled_label}｜"
        category = ""
    else:
        head = f"{_RISK_ICONS[level]} "
        category = ""
    body_segments = ([category] if category and (not segments or segments[0] != category) else []) + segments
    if not body_segments:
        # FJ metadata without an event fact is suppression-worthy.  Other
        # legacy callers retain a neutral, bounded fallback.
        return "" if kind in {"financialjuice", "scheduled_brief"} or fj_match else f"{head}資訊待核對。"[:limit]

    # Public text has one body sentence.  Prefer the first event fact and add
    # a second fact only when it can be joined as a complete clause; never
    # concatenate fields with another visible separator.
    first = _semantic_excerpt(body_segments[0], limit - len(head), allow_char_cut=False)
    if not first:
        return ""
    body = first
    if len(body_segments) > 1:
        second = _semantic_excerpt(body_segments[1], limit - len(head) - len(body) - 1, allow_char_cut=False)
        if second:
            left = body.rstrip("。！？；.!?;，,")
            right = second.lstrip("。！？；.!?;，,")
            # Scheduled brief facts may be unrelated events.  A semicolon
            # keeps them as separate observations instead of implying that
            # the second fact is caused by the first one.
            separator = "；" if kind == "scheduled_brief" else "，"
            joined = f"{left}{separator}{right}"
            if len(head + joined) <= limit:
                body = joined
    if len(head + body) > limit:
        body = _semantic_excerpt(body, limit - len(head), allow_char_cut=False)
    if not body or "…" in body or "..." in body:
        return ""
    if not _conditional_fact_is_complete(body):
        return ""
    if kind == "financialjuice" and not _is_usable_financialjuice_fact(body):
        return ""
    result = head + body
    if kind == "scheduled_brief":
        result = re.sub(
            r"(?:[；;]\s*(?:晨報|台股盤前|台股盤中|台股午盤|台股收盤前|台股盤後|美股盤前|市場簡報))+[。．.]?$",
            "",
            result.strip(),
        ).strip()
    return result


def is_valid_public_summary(text: str, *, source: str = "") -> bool:
    """Return whether text satisfies the public one-sentence contract.

    This validator is intentionally stricter than ``validate_brief``.  The
    latter is a transport boundary and accepts legacy test/operational text;
    this function is the content gate used before a release or notification
    exposes a source event to users.
    """
    raw = str(text or "").strip()
    # Transport callers (send_brief/_send_brief_once) do not carry
    # message_kind; a preview-spec report must not fall into the
    # one-sentence contract just because source was omitted.  That
    # omission turned the full five-report format into a ValueError
    # at the last mile even after summarize_public_message kept it.
    if not source.strip() and "\n" in raw:
        source = "scheduled_brief"
    if source.casefold() in {"scheduled_brief", "market_briefing"} and "\n" in raw:
        # Preview-spec report. Transport must not re-gate content the
        # producer already quality-checked: a calendar title carrying a
        # URL, or a slot without a risk/calendar emoji, previously turned
        # the whole report into text_delivery_failed at the last mile.
        return bool(raw)
    value = " ".join(raw.split()).strip()
    if not value or len(value) > PUBLIC_TEXT_MAX_CHARS:
        return False
    if any(marker in value for marker in ("…", "...")):
        return False
    if re.search(r"\bundefined\b", value, flags=re.IGNORECASE) or re.search(r"https?://|www\.", value, flags=re.IGNORECASE):
        return False
    if any(label.casefold() == value.casefold() for label in _GENERIC_PUBLIC_LABELS):
        return False
    if source.casefold() == "financialjuice":
        match = re.match(r"^🟣\s*FJ\s*\d+(?:\.\d+)?\s*/\s*10｜(.+)$", value, flags=re.IGNORECASE)
        if not match or value.count("｜") != 1:
            return False
        body = match.group(1).strip()
        if not body or body.casefold() in {label.casefold() for label in _GENERIC_PUBLIC_LABELS}:
            return False
        if re.fullmatch(r"[🟢🟡🟠🔴⚪⚫🟣\s。！？!?，,、:：|｜]*", body):
            return False
        if body.endswith(("：", ":", "|", "｜")):
            return False
        return _is_usable_financialjuice_fact(body)
    if source.casefold() in {"scheduled_brief", "market_briefing"}:
        match = re.match(r"^📊\s*[^｜|]+[｜|](.+)$", value)
        if not match or value.count("｜") + value.count("|") != 1:
            return False
        body = match.group(1).strip()
        return bool(body) and not any(icon in body for icon in ("🟢", "🟡", "🟠", "🔴", "🟣", "📊", "📡"))
    body = re.sub(r"^[🟢🟡🟠🔴⚪⚫🟣]\s*", "", value).strip()
    return bool(body) and body.casefold() not in {label.casefold() for label in _GENERIC_PUBLIC_LABELS}


def canonical_short_message(
    text: str, *, prstk_risk_level: str = "R2", message_kind: str = "risk_alert",
    label: str | None = None, limit: int = PUBLIC_TEXT_MAX_CHARS,
) -> str:
    """Backward-compatible entry point for the shared public summarizer."""
    return summarize_public_message(
        text, prstk_risk_level=prstk_risk_level, message_kind=message_kind, label=label, limit=limit,
    )


def format_text_brief(
    text: str, *, prstk_risk_level: str = "R2", message_kind: str = "risk_alert",
    label: str | None = None,
) -> str:
    """Backward-compatible bounded formatter with the public display policy."""
    level = str(prstk_risk_level or "R2").upper()
    if level not in PRSTK_RISK_LEVELS:
        level = "R2"
    return canonical_short_message(
        text, prstk_risk_level=level, message_kind=message_kind, label=label,
    )


def sanitize_public_photo_caption(caption: str) -> str:
    """Remove internal R0-R4 tokens while preserving public caption cues."""
    source = " ".join(str(caption or "").split())
    source = re.sub(r"(?<![A-Za-z0-9])R[0-4](?![A-Za-z0-9])\s*[｜|:]?", "", source, flags=re.IGNORECASE)
    source = re.sub(r"[｜|]\s*([｜|])+", "｜", source)
    source = re.sub(r"^[｜|]\s*|\s*[｜|]$", "", source).strip()
    return source or "市場資訊待核對"


def mini_app_button(mini_app_url: str) -> dict[str, object]:
    """Build an Inline Keyboard button that opens inside Telegram."""
    if not mini_app_url.startswith("https://"):
        raise ValueError("Mini App 網址必須使用 HTTPS。")
    return {
        "text": MINI_APP_INLINE_BUTTON_TEXT,
        "web_app": {"url": mini_app_url},
    }


def versioned_mini_app_url(mini_app_url: str) -> str:
    """Give each sent Telegram button a unique URL to bypass WebView cache."""
    if not mini_app_url.startswith("https://"):
        raise ValueError("Mini App 網址必須使用 HTTPS。")
    separator = "&" if "?" in mini_app_url else "?"
    return f"{mini_app_url}{separator}v={int(time() * 1000)}"


def alert_mini_app_url(
    mini_app_url: str, *, alert_id: str, release_id: str, snapshot_id: str,
    observation_id: str = "", view: str = "event"
) -> str:
    """Build a cache-busting Mini App URL that targets one published artifact."""
    if not mini_app_url.startswith("https://"):
        raise ValueError("Mini App URL must use HTTPS")
    separator = "&" if "?" in mini_app_url else "?"
    query_values = {
        "alert": alert_id,
        "release": release_id,
        "snapshot": snapshot_id,
        "view": view,
    }
    if observation_id:
        query_values["observation"] = observation_id
    query = urlencode(query_values)
    return f"{mini_app_url}{separator}{query}"


def mini_app_menu_button(mini_app_url: str) -> dict[str, object]:
    """Build the persistent Telegram chat-menu entry for this Mini App."""
    if not mini_app_url.startswith("https://"):
        raise ValueError("Mini App 網址必須使用 HTTPS。")
    return {
        "type": "web_app",
        "text": MINI_APP_MENU_BUTTON_TEXT,
        "web_app": {"url": mini_app_url},
    }


def configure_mini_app_menu(*, token: str, chat_id: str | None = None, mini_app_url: str) -> None:
    """Set the global or one private chat's persistent Mini App menu button."""
    body: dict[str, object] = {"menu_button": mini_app_menu_button(mini_app_url)}
    if chat_id:
        body["chat_id"] = chat_id
    response = requests.post(
        f"https://api.telegram.org/bot{token}/setChatMenuButton",
        json=body,
        timeout=20,
    )
    try:
        payload = response.json()
    except ValueError as exc:
        raise TelegramError("Telegram 回傳了無法辨識的內容。") from exc

    if not response.ok or not payload.get("ok"):
        raise TelegramError(payload.get("description", "Mini App 選單設定失敗。"))


def _recipient_unavailable(error: TelegramError) -> bool:
    """Recognise recipient-only failures without hiding a broken Bot configuration."""
    description = str(error).lower()
    return any(
        phrase in description
        for phrase in ("chat not found", "bot was blocked by the user", "user is deactivated")
    )


def classify_telegram_error(error: BaseException) -> str:
    """Reduce a transport/API error to a safe operational category.

    Telegram descriptions can contain recipient-specific details.  Delivery
    receipts and workflow summaries therefore keep only a stable category.
    """
    if isinstance(error, TelegramTransientError) or isinstance(error, (OSError, requests.RequestException)):
        return "temporary_transport"
    if isinstance(error, TelegramError) and _recipient_unavailable(error):
        return "recipient_unavailable"
    description = str(error).casefold()
    if "429" in description or "rate limit" in description or "too many requests" in description:
        return "rate_limited"
    return "telegram_api"


def configure_mini_app_menus(*, token: str, chat_ids: tuple[str, ...], mini_app_url: str) -> tuple[TelegramDelivery, ...]:
    """Configure every reachable private-chat Mini App entry.

    Telegram requires a person to press Start before a Bot can configure that
    private chat. One unavailable recipient must not block every other user.
    """
    # Set Telegram's default menu first, so new users see the icon after they
    # press Start. Per-chat calls below preserve compatibility with existing
    # users who previously received an override.
    configure_mini_app_menu(token=token, mini_app_url=mini_app_url)
    deliveries: list[TelegramDelivery] = []
    for chat_id in chat_ids:
        try:
            configure_mini_app_menu(token=token, chat_id=chat_id, mini_app_url=mini_app_url)
        except TelegramError as exc:
            if not _recipient_unavailable(exc):
                raise
            deliveries.append(TelegramDelivery(chat_id=chat_id, error=str(exc)))
        else:
            deliveries.append(TelegramDelivery(chat_id=chat_id, result=TelegramResult(message_id=0)))
    return tuple(deliveries)


def _brief_reply_markup(
    dashboard_url: str, *, target_url: str | None, snapshot_url: str | None,
) -> dict[str, object] | None:
    # TG and Pages must correspond AND open the app layout: the button
    # always targets the dashboard deep link carrying this exact
    # alert/release/snapshot, which the app resolves to the same report
    # in the new Pages layout. The plain-text notification snapshot page
    # (snapshot_url) is an archive copy only and must never be the button
    # target, not even as a fallback. A malformed button URL must never
    # kill the message itself.
    for candidate in (target_url, dashboard_url):
        if candidate and candidate.startswith("https://"):
            return {"inline_keyboard": [[mini_app_button(versioned_mini_app_url(candidate))]]}
    return None


def send_brief(
    *, token: str, chat_id: str, text: str, dashboard_url: str,
    target_url: str | None = None, include_dashboard_button: bool = True,
    snapshot_url: str | None = None,
) -> TelegramResult:
    """Send a text brief, optionally with its verified dashboard button."""
    if not text.strip():
        raise ValueError("快報內容不可空白。")
    # Last-mile transport: truncate to the platform limit, never re-gate
    # content the producer already checked into text_delivery_failed.
    text = text[: SCHEDULED_BRIEF_MAX_CHARS if "\n" in text else PUBLIC_TEXT_MAX_CHARS]
    payload_to_send: dict[str, object] = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    if include_dashboard_button:
        markup = _brief_reply_markup(
            dashboard_url, target_url=target_url, snapshot_url=snapshot_url,
        )
        if markup is not None:
            payload_to_send["reply_markup"] = markup
    endpoint = f"https://api.telegram.org/bot{token}/sendMessage"
    response = None
    last_error: Exception | None = None

    for attempt in range(SEND_ATTEMPTS):
        retry_after = None
        try:
            response = requests.post(endpoint, json=payload_to_send, timeout=20)
        except requests.RequestException as exc:
            last_error = exc
        else:
            if getattr(response, "status_code", 200) not in RETRYABLE_STATUS_CODES:
                break
            retry_after = None
            if getattr(response, "status_code", 200) == 429:
                try:
                    retry_after = int((response.json() or {}).get("parameters", {}).get("retry_after", 0))
                except (TypeError, ValueError, AttributeError):
                    retry_after = None
            last_error = TelegramTransientError(f"HTTP {response.status_code}")

        if attempt < SEND_ATTEMPTS - 1:
            # Short exponential backoff covers GitHub Runner / Telegram edge
            # resets without delaying a watch-sized alert for long.
            # Telegram's Retry-After is authoritative for rate limits.  Bound
            # it so one stale response cannot hold a GitHub runner forever.
            sleep(min(60, max(1, retry_after)) if retry_after else 2**attempt)

    if response is None or getattr(response, "status_code", 200) in RETRYABLE_STATUS_CODES:
        detail = str(last_error or "temporary Telegram delivery failure")
        raise TelegramTransientError(f"Telegram temporary delivery failure: {detail}")

    try:
        payload = response.json()
    except ValueError as exc:
        raise TelegramError("Telegram 回傳了無法辨識的內容。") from exc

    if not response.ok or not payload.get("ok"):
        raise TelegramError(payload.get("description", "Telegram 發送失敗。"))

    result = payload["result"]
    return TelegramResult(message_id=result["message_id"], sent_at=_telegram_sent_at(result.get("date")))


def send_briefs(
    *, token: str, chat_ids: tuple[str, ...], text: str, dashboard_url: str,
    target_url: str | None = None, prstk_risk_level: str = "R2",
    message_kind: str = "risk_alert", label: str | None = None,
    notification_key: str = "", delivery_deadline=None,
    include_dashboard_button: bool = True,
) -> tuple[TelegramDelivery, ...]:
    """Send one identical brief to every reachable configured recipient.

    A recipient who has not started the Bot produces a local Telegram error.
    Temporary Telegram transport failures are retried, then recorded without
    interrupting the public-market refresh, Pages deployment, or delivery to
    the remaining recipients. Configuration failures still raise normally.
    """
    if not chat_ids:
        raise ValueError("至少需要一個 Telegram 收件人。")
    guard_required = os.environ.get("TELEGRAM_DELIVERY_GUARD_REQUIRED", "").strip().casefold() in {"1", "true", "yes", "on"}
    if guard_required and not notification_key.strip():
        return tuple(
            TelegramDelivery(chat_id=chat_id, error="delivery guard notification key is missing")
            for chat_id in chat_ids
        )
    if notification_key:
        receipts = send_text_briefs_audited(
            token=token, chat_ids=chat_ids, text=text, dashboard_url=dashboard_url,
            alert_id=notification_key, release_id="scheduled-brief", snapshot_id="scheduled-brief",
            target_url=target_url, prstk_risk_level=prstk_risk_level,
            message_kind=message_kind, label=label, notification_key=notification_key,
            delivery_deadline=delivery_deadline,
            include_dashboard_button=include_dashboard_button,
        )
        return tuple(
            TelegramDelivery(chat_id=chat_id, result=TelegramResult(item.message_id or 0)
                             if item.status == "delivered" else None,
                             error=None if item.status == "delivered" else item.error_class or item.status)
            for chat_id, item in zip(chat_ids, receipts, strict=False)
        )
    # FJ producers persist one already-selected semantic summary.  Re-running
    # the generic formatter here used to select a shorter first clause and
    # erase the event's subject/object.  The sender is a transport boundary:
    # normalize whitespace, then validate; it must not rewrite content.
    if str(message_kind or "").casefold() == "financialjuice":
        text = " ".join(str(text or "").split()).strip()
    else:
        text = canonical_short_message(
            text, prstk_risk_level=prstk_risk_level, message_kind=message_kind, label=label,
        )
    if not is_valid_public_summary(text, source=message_kind):
        if str(message_kind or "").casefold() in {"scheduled_brief", "market_briefing"} and text.strip():
            text = text.strip()[:SCHEDULED_BRIEF_MAX_CHARS]
        else:
            raise ValueError("公開訊息內容不完整，已停止發送。")
    deliveries: list[TelegramDelivery] = []
    for chat_id in chat_ids:
        try:
            result = send_brief(
                token=token,
                chat_id=chat_id,
                text=text,
                dashboard_url=dashboard_url,
                target_url=target_url,
                include_dashboard_button=include_dashboard_button,
            )
        except TelegramError as exc:
            if not (_recipient_unavailable(exc) or isinstance(exc, TelegramTransientError)):
                raise
            deliveries.append(TelegramDelivery(chat_id=chat_id, error=str(exc)))
        else:
            deliveries.append(TelegramDelivery(chat_id=chat_id, result=result))
    # A transient outage affecting only some recipients must not cause a
    # second send to everyone. Retry only the failed recipients, with a
    # bounded number of rounds configurable for a deployment environment.
    pending = {
        index
        for index, delivery in enumerate(deliveries)
        if not delivery.delivered and "temporary delivery failure" in (delivery.error or "")
    }
    for _ in range(_failed_recipient_retry_count()):
        if not pending:
            break
        next_pending: set[int] = set()
        for index in pending:
            delivery = deliveries[index]
            try:
                result = send_brief(
                    token=token,
                    chat_id=delivery.chat_id,
                    text=text,
                    dashboard_url=dashboard_url,
                    target_url=target_url,
                    include_dashboard_button=include_dashboard_button,
                )
            except TelegramError as exc:
                deliveries[index] = TelegramDelivery(chat_id=delivery.chat_id, error=str(exc))
                if isinstance(exc, TelegramTransientError):
                    next_pending.add(index)
            else:
                deliveries[index] = TelegramDelivery(chat_id=delivery.chat_id, result=result)
        pending = next_pending
    return tuple(deliveries)


def send_text_briefs_audited(
    *, token: str, chat_ids: tuple[str, ...], text: str, dashboard_url: str,
    alert_id: str, release_id: str, snapshot_id: str,
    observation_id: str = "", target_url: str | None = None,
    prstk_risk_level: str = "R2", message_kind: str = "risk_alert",
    label: str | None = None, notification_key: str = "",
    delivery_deadline=None, include_dashboard_button: bool = True,
    snapshot_link: Callable[[str], str] | None = None,
    confirm_snapshot: Callable[[str, int], None] | None = None,
) -> tuple[TextDeliveryReceipt, ...]:
    """Send one text-only Mini App message per recipient with bounded receipts."""
    if not chat_ids:
        raise ValueError("Telegram recipient list is empty")
    if prstk_risk_level not in PRSTK_RISK_LEVELS:
        prstk_risk_level = "R2"
    if str(message_kind or "").casefold() == "financialjuice":
        text = " ".join(str(text or "").split()).strip()
    else:
        text = canonical_short_message(
            text, prstk_risk_level=prstk_risk_level, message_kind=message_kind, label=label,
        )
    if not is_valid_public_summary(text, source=message_kind):
        if str(message_kind or "").casefold() in {"scheduled_brief", "market_briefing"} and text.strip():
            text = text.strip()[:SCHEDULED_BRIEF_MAX_CHARS]
        else:
            raise ValueError("公開訊息內容不完整，已停止發送。")
    receipts: list[TextDeliveryReceipt] = []
    guard_required = os.environ.get("TELEGRAM_DELIVERY_GUARD_REQUIRED", "").strip().casefold() in {"1", "true", "yes", "on"}
    if guard_required and not notification_key.strip():
        return tuple(
            TextDeliveryReceipt(
                alert_id, release_id, snapshot_id,
                hashlib.sha256(chat_id.encode("utf-8")).hexdigest()[:12],
                "failed", error_class="delivery_guard_notification_key_missing",
                observation_id=observation_id, prstk_risk_level=prstk_risk_level,
            )
            for chat_id in chat_ids
        )
    for chat_id in chat_ids:
        recipient_hash = hashlib.sha256(chat_id.encode("utf-8")).hexdigest()[:12]
        if notification_key:
            try:
                from src.telegram_delivery_guard import DeliveryGuardError, resolve_deadline

                deadline = resolve_deadline(delivery_deadline)
            except DeliveryGuardError as exc:
                receipts.append(TextDeliveryReceipt(
                    alert_id, release_id, snapshot_id, recipient_hash, "failed",
                    error_class=str(exc), observation_id=observation_id,
                    prstk_risk_level=prstk_risk_level,
                ))
                continue
            receipt = _send_guarded_text_delivery(
                token=token, chat_id=chat_id, text=text, dashboard_url=dashboard_url,
                target_url=target_url, alert_id=alert_id, release_id=release_id,
                snapshot_id=snapshot_id, observation_id=observation_id,
                prstk_risk_level=prstk_risk_level, notification_key=notification_key,
                deadline=deadline,
                include_dashboard_button=include_dashboard_button,
                snapshot_link=snapshot_link, confirm_snapshot=confirm_snapshot,
            )
            receipts.append(receipt)
            continue
        snapshot_url = None
        snapshot_error = None
        if snapshot_link is not None:
            try:
                snapshot_url = snapshot_link(chat_id)
            except Exception:  # Pages-side failure must never block Telegram
                # Pages publication must not block Telegram: send now with
                # the corresponding dashboard target (same release /
                # snapshot params); Pages catches up independently.
                snapshot_error = "snapshot_publication_failed"
        try:
            result = send_brief(
                token=token, chat_id=chat_id, text=text,
                dashboard_url=dashboard_url, target_url=target_url,
                snapshot_url=snapshot_url,
                include_dashboard_button=include_dashboard_button,
            )
        except (TelegramError, OSError, requests.RequestException) as exc:
            receipts.append(TextDeliveryReceipt(
                alert_id, release_id, snapshot_id, recipient_hash, "failed",
                error_class=classify_telegram_error(exc), observation_id=observation_id,
                prstk_risk_level=prstk_risk_level,
            ))
        else:
            receipt = TextDeliveryReceipt(
                alert_id, release_id, snapshot_id, recipient_hash, "delivered",
                message_id=result.message_id, observation_id=observation_id,
                prstk_risk_level=prstk_risk_level, sent_at=_telegram_sent_at(getattr(result, "sent_at", None)),
                snapshot_error=snapshot_error,
            )
            receipts.append(
                receipt if snapshot_error else _confirm_text_snapshot(receipt, chat_id, confirm_snapshot)
            )
    return tuple(receipts)


def _send_guarded_text_delivery(
    *, token: str, chat_id: str, text: str, dashboard_url: str,
    target_url: str | None, alert_id: str, release_id: str, snapshot_id: str,
    observation_id: str, prstk_risk_level: str, notification_key: str,
    deadline: datetime, include_dashboard_button: bool = True,
    snapshot_link: Callable[[str], str] | None = None,
    confirm_snapshot: Callable[[str, int], None] | None = None,
) -> TextDeliveryReceipt:
    """Perform at most three durably reserved sends, retrying only explicit 429s."""
    from src.telegram_delivery_guard import DeliveryGuardError, record_result, reserve_and_start

    recipient_hash = hashlib.sha256(chat_id.encode("utf-8")).hexdigest()[:12]
    for guarded_attempt in range(MAX_GUARDED_ATTEMPTS):
        try:
            reservation = reserve_and_start(
                notification_key=notification_key, chat_id=chat_id, deadline_at=deadline,
            )
        except DeliveryGuardError as exc:
            return TextDeliveryReceipt(
                alert_id, release_id, snapshot_id, recipient_hash, "failed",
                error_class=str(exc), observation_id=observation_id,
                prstk_risk_level=prstk_risk_level,
            )
        if not reservation.allowed:
            retry_delay = (
                _guarded_retry_delay(reservation.retry_after_at, deadline)
                if reservation.status == "retry_wait" else None
            )
            if retry_delay is not None and guarded_attempt + 1 < MAX_GUARDED_ATTEMPTS:
                sleep(retry_delay)
                continue
            status = "delivered" if reservation.status == "delivered" else (
                "delivery_unknown" if reservation.status in {"sending", "delivery_unknown"} else "failed"
            )
            return TextDeliveryReceipt(
                alert_id, release_id, snapshot_id, recipient_hash, status,
                message_id=reservation.message_id,
                error_class=None if status == "delivered" else f"delivery_guard_{reservation.status}",
                observation_id=observation_id, prstk_risk_level=prstk_risk_level,
            )
        snapshot_url = None
        snapshot_error = None
        if snapshot_link is not None:
            try:
                snapshot_url = snapshot_link(chat_id)
            except Exception:  # Pages-side failure must never block Telegram
                # Pages publication runs alongside Telegram, not in front
                # of it: send now, button targets the same release /
                # snapshot on the dashboard, Pages catches up on its own.
                snapshot_url = None
                snapshot_error = "snapshot_publication_failed"
        try:
            result = _send_brief_once(
                token=token, chat_id=chat_id, text=text,
                dashboard_url=dashboard_url, target_url=target_url,
                snapshot_url=snapshot_url,
                include_dashboard_button=include_dashboard_button,
            )
        except TelegramAttemptError as exc:
            outcome = exc.outcome
            try:
                persisted = record_result(
                    notification_key=notification_key, chat_id=chat_id,
                    attempt_id=reservation.attempt_id, status=outcome,
                    retry_after_at=exc.retry_after_at,
                )
            except DeliveryGuardError:
                persisted = "delivery_unknown"
                outcome = "delivery_unknown"
            retry_delay = (
                _guarded_retry_delay(exc.retry_after_at, deadline)
                if outcome == "retryable_failed" and persisted == "retryable_failed" else None
            )
            if retry_delay is not None and guarded_attempt + 1 < MAX_GUARDED_ATTEMPTS:
                sleep(retry_delay)
                continue
            return TextDeliveryReceipt(
                alert_id, release_id, snapshot_id, recipient_hash,
                "delivery_unknown" if persisted == "delivery_unknown" else "failed",
                error_class=outcome, observation_id=observation_id,
                prstk_risk_level=prstk_risk_level,
            )
        try:
            persisted = record_result(
                notification_key=notification_key, chat_id=chat_id,
                attempt_id=reservation.attempt_id, status="delivered",
                message_id=result.message_id,
            )
        except DeliveryGuardError:
            persisted = "delivery_unknown"
        if persisted != "delivered":
            return TextDeliveryReceipt(
                alert_id, release_id, snapshot_id, recipient_hash,
                "delivery_unknown", error_class="delivery_result_persistence_unknown",
                observation_id=observation_id, prstk_risk_level=prstk_risk_level,
            )
        receipt = TextDeliveryReceipt(
            alert_id, release_id, snapshot_id, recipient_hash, "delivered",
            message_id=result.message_id, observation_id=observation_id,
            prstk_risk_level=prstk_risk_level,
            sent_at=result.sent_at, snapshot_error=snapshot_error,
        )
        return receipt if snapshot_error else _confirm_text_snapshot(receipt, chat_id, confirm_snapshot)
    return TextDeliveryReceipt(
        alert_id, release_id, snapshot_id, recipient_hash, "failed",
        error_class="delivery_guard_attempt_limit", observation_id=observation_id,
        prstk_risk_level=prstk_risk_level,
    )


def _send_brief_once(
    *, token: str, chat_id: str, text: str, dashboard_url: str,
    target_url: str | None = None, include_dashboard_button: bool = True,
    snapshot_url: str | None = None,
) -> TelegramResult:
    """Make one Telegram request; classify uncertainty for the recipient guard."""
    if not text.strip():
        raise ValueError("快報內容不可空白。")
    # Last-mile transport: truncate to the platform limit, never re-gate
    # content the producer already checked into text_delivery_failed.
    text = text[: SCHEDULED_BRIEF_MAX_CHARS if "\n" in text else PUBLIC_TEXT_MAX_CHARS]
    payload_to_send: dict[str, object] = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    if include_dashboard_button:
        markup = _brief_reply_markup(
            dashboard_url, target_url=target_url, snapshot_url=snapshot_url,
        )
        if markup is not None:
            payload_to_send["reply_markup"] = markup
    endpoint = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        response = requests.post(endpoint, json=payload_to_send, timeout=20)
    except requests.RequestException as exc:
        raise TelegramAttemptError("telegram response is ambiguous", outcome="delivery_unknown") from exc

    status_code = int(getattr(response, "status_code", 200))
    try:
        payload = response.json()
    except ValueError as exc:
        raise TelegramAttemptError("telegram response is invalid", outcome="delivery_unknown") from exc
    if status_code == 429 or (isinstance(payload, dict) and payload.get("error_code") == 429):
        parameters = payload.get("parameters") if isinstance(payload, dict) else None
        retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
        if isinstance(retry_after, int) and 0 <= retry_after <= 31_536_000:
            retry_at = datetime.now(UTC) + timedelta(seconds=max(1, retry_after))
            raise TelegramAttemptError("telegram rate limited", outcome="retryable_failed", retry_after_at=retry_at)
        raise TelegramAttemptError("telegram rate limit lacks a valid retry window", outcome="terminal_failed")
    if status_code >= 500:
        raise TelegramAttemptError("telegram server response is ambiguous", outcome="delivery_unknown")
    if not bool(getattr(response, "ok", 200 <= status_code < 300)) or not isinstance(payload, dict) or not payload.get("ok"):
        raise TelegramAttemptError("telegram rejected the message", outcome="terminal_failed")
    result_payload = payload.get("result")
    if not isinstance(result_payload, dict):
        raise TelegramAttemptError("telegram success identity is missing", outcome="delivery_unknown")
    message_id = result_payload.get("message_id")
    if not isinstance(message_id, int) or message_id <= 0:
        raise TelegramAttemptError("telegram success identity is missing", outcome="delivery_unknown")
    return TelegramResult(message_id=message_id, sent_at=_telegram_sent_at(result_payload.get("date")))


def send_photo_brief(
    *, token: str, chat_id: str, caption: str, photo_path: str | Path,
    mini_app_url: str, alert_id: str, release_id: str, snapshot_id: str,
    telegram_file_id: str | None = None,
    observation_id: str = "",
    notification_key: str = "",
    delivery_deadline=None,
) -> PhotoDeliveryReceipt:
    """Send one caption-above-photo message with an alert-specific Mini App URL.

    The function is deliberately small and injectable via monkeypatching
    `requests.post` for CI. It never logs the token, chat ID, or API payload.
    """
    if not caption.strip():
        raise ValueError("photo caption must be 1-40 characters")
    caption = sanitize_public_photo_caption(caption)
    if len(caption) > 40:
        raise ValueError("photo caption must be 1-40 characters")
    path = Path(photo_path)
    if not path.is_file():
        raise FileNotFoundError(path)
    if not mini_app_url.startswith("https://"):
        raise ValueError("Mini App URL must use HTTPS")
    target = alert_mini_app_url(
        mini_app_url,
        alert_id=alert_id,
        release_id=release_id,
        snapshot_id=snapshot_id,
        observation_id=observation_id,
    )
    endpoint = f"https://api.telegram.org/bot{token}/sendPhoto"
    recipient_hash = hashlib.sha256(chat_id.encode("utf-8")).hexdigest()[:12]
    guard_required = os.environ.get("TELEGRAM_DELIVERY_GUARD_REQUIRED", "").strip().casefold() in {"1", "true", "yes", "on"}
    if guard_required and not notification_key.strip():
        return PhotoDeliveryReceipt(
            alert_id, release_id, snapshot_id, recipient_hash, "failed",
            error_class="delivery_guard_notification_key_missing", observation_id=observation_id,
        )
    if notification_key:
        from src.telegram_delivery_guard import DeliveryGuardError, resolve_deadline

        try:
            deadline = resolve_deadline(delivery_deadline)
        except DeliveryGuardError as exc:
            return PhotoDeliveryReceipt(
                alert_id, release_id, snapshot_id, recipient_hash, "failed",
                error_class=str(exc), observation_id=observation_id,
            )
        return _send_guarded_photo_delivery(
            token=token, chat_id=chat_id, caption=caption, photo_path=path,
            endpoint=endpoint, target=target, alert_id=alert_id, release_id=release_id,
            snapshot_id=snapshot_id, observation_id=observation_id,
            telegram_file_id=telegram_file_id, notification_key=notification_key,
            deadline=deadline,
        )
    response = None
    last_error: Exception | None = None
    for attempt in range(SEND_ATTEMPTS):
        retry_after = None
        try:
            payload = {
                "chat_id": chat_id,
                "caption": caption,
                "parse_mode": "HTML",
                "show_caption_above_media": "true",
                "reply_markup": json.dumps({"inline_keyboard": [[mini_app_button(target)]]}),
            }
            if telegram_file_id:
                response = requests.post(
                    endpoint,
                    data={**payload, "photo": telegram_file_id},
                    timeout=30,
                )
            else:
                with path.open("rb") as photo:
                    response = requests.post(
                        endpoint,
                        data=payload,
                        files={"photo": photo},
                        timeout=30,
                    )
        except requests.RequestException as exc:
            last_error = exc
        else:
            if getattr(response, "status_code", 200) not in RETRYABLE_STATUS_CODES:
                break
            last_error = TelegramTransientError(f"HTTP {response.status_code}")
            if getattr(response, "status_code", 0) == 429:
                try:
                    retry_after = int((response.json() or {}).get("parameters", {}).get("retry_after", 0))
                except (TypeError, ValueError, AttributeError):
                    retry_after = None
        if attempt < SEND_ATTEMPTS - 1:
            sleep(min(60, max(1, retry_after)) if retry_after else 2**attempt)

    if response is None or getattr(response, "status_code", 200) in RETRYABLE_STATUS_CODES:
        return PhotoDeliveryReceipt(
            alert_id, release_id, snapshot_id, recipient_hash, "failed",
            error_class="temporary_transport" if last_error else "temporary_api",
            observation_id=observation_id,
        )
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if not response.ok or not payload.get("ok"):
        error_class = "rate_limit" if getattr(response, "status_code", 0) == 429 else "telegram_api"
        return PhotoDeliveryReceipt(
            alert_id, release_id, snapshot_id, recipient_hash, "failed",
            error_class=error_class, observation_id=observation_id,
        )
    raw_result = payload.get("result")
    result_payload: dict[str, object] = raw_result if isinstance(raw_result, dict) else {}
    file_id = None
    if not telegram_file_id:
        photos = result_payload.get("photo")
        if isinstance(photos, list) and photos:
            last_photo = photos[-1]
            if isinstance(last_photo, dict):
                candidate = last_photo.get("file_id")
                if isinstance(candidate, str) and candidate:
                    file_id = candidate
    file_id = telegram_file_id or file_id
    raw_message_id = result_payload.get("message_id")
    message_id = raw_message_id if isinstance(raw_message_id, int) else None
    return PhotoDeliveryReceipt(
        alert_id, release_id, snapshot_id, recipient_hash, "delivered",
        message_id=message_id,
        telegram_file_id=file_id,
        telegram_file_id_hash=hashlib.sha256(file_id.encode("utf-8")).hexdigest()[:12] if file_id else None,
        observation_id=observation_id,
    )


def _send_photo_brief_once(
    *, token: str, chat_id: str, caption: str, photo_path: Path,
    endpoint: str, payload_to_send: dict[str, str], telegram_file_id: str | None,
) -> tuple[TelegramResult, str | None]:
    """Make one sendPhoto request and classify ambiguous outcomes for the guard."""
    try:
        if telegram_file_id:
            response = requests.post(endpoint, data={**payload_to_send, "photo": telegram_file_id}, timeout=30)
        else:
            with photo_path.open("rb") as photo:
                response = requests.post(endpoint, data=payload_to_send, files={"photo": photo}, timeout=30)
    except (requests.RequestException, OSError) as exc:
        raise TelegramAttemptError("telegram photo response is ambiguous", outcome="delivery_unknown") from exc
    status_code = int(getattr(response, "status_code", 200))
    try:
        payload = response.json()
    except ValueError as exc:
        raise TelegramAttemptError("telegram photo response is invalid", outcome="delivery_unknown") from exc
    if status_code == 429 or (isinstance(payload, dict) and payload.get("error_code") == 429):
        parameters = payload.get("parameters") if isinstance(payload, dict) else None
        retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
        if isinstance(retry_after, int) and 0 <= retry_after <= 31_536_000:
            retry_at = datetime.now(UTC) + timedelta(seconds=max(1, retry_after))
            raise TelegramAttemptError("telegram photo rate limited", outcome="retryable_failed", retry_after_at=retry_at)
        raise TelegramAttemptError("telegram photo rate limit lacks a retry window", outcome="terminal_failed")
    if status_code >= 500:
        raise TelegramAttemptError("telegram photo server response is ambiguous", outcome="delivery_unknown")
    if not bool(getattr(response, "ok", 200 <= status_code < 300)) or not isinstance(payload, dict) or not payload.get("ok"):
        raise TelegramAttemptError("telegram rejected the photo", outcome="terminal_failed")
    raw_result = payload.get("result")
    result = raw_result if isinstance(raw_result, dict) else {}
    message_id = result.get("message_id")
    if not isinstance(message_id, int) or message_id <= 0:
        raise TelegramAttemptError("telegram photo success identity is missing", outcome="delivery_unknown")
    file_id = telegram_file_id
    if not file_id:
        photos = result.get("photo")
        if isinstance(photos, list) and photos and isinstance(photos[-1], dict):
            candidate = photos[-1].get("file_id")
            file_id = candidate if isinstance(candidate, str) and candidate else None
    return TelegramResult(message_id=message_id, sent_at=_telegram_sent_at(result.get("date"))), file_id


def _send_guarded_photo_delivery(
    *, token: str, chat_id: str, caption: str, photo_path: Path,
    endpoint: str, target: str, alert_id: str, release_id: str, snapshot_id: str,
    observation_id: str, telegram_file_id: str | None,
    notification_key: str, deadline: datetime,
) -> PhotoDeliveryReceipt:
    """Perform at most three durably reserved photo sends, retrying explicit 429s only."""
    from src.telegram_delivery_guard import DeliveryGuardError, record_result, reserve_and_start

    recipient_hash = hashlib.sha256(chat_id.encode("utf-8")).hexdigest()[:12]
    payload_to_send = {
        "chat_id": chat_id,
        "caption": caption,
        "parse_mode": "HTML",
        "show_caption_above_media": "true",
        "reply_markup": json.dumps({"inline_keyboard": [[mini_app_button(target)]]}),
    }
    for guarded_attempt in range(MAX_GUARDED_ATTEMPTS):
        try:
            reservation = reserve_and_start(
                notification_key=notification_key, chat_id=chat_id, deadline_at=deadline,
            )
        except DeliveryGuardError as exc:
            return PhotoDeliveryReceipt(
                alert_id, release_id, snapshot_id, recipient_hash, "failed",
                error_class=str(exc), observation_id=observation_id,
            )
        if not reservation.allowed:
            retry_delay = (
                _guarded_retry_delay(reservation.retry_after_at, deadline)
                if reservation.status == "retry_wait" else None
            )
            if retry_delay is not None and guarded_attempt + 1 < MAX_GUARDED_ATTEMPTS:
                sleep(retry_delay)
                continue
            status = "delivered" if reservation.status == "delivered" else (
                "delivery_unknown" if reservation.status in {"sending", "delivery_unknown"} else "failed"
            )
            return PhotoDeliveryReceipt(
                alert_id, release_id, snapshot_id, recipient_hash, status,
                message_id=reservation.message_id,
                error_class=None if status == "delivered" else f"delivery_guard_{reservation.status}",
                observation_id=observation_id,
            )
        try:
            result, file_id = _send_photo_brief_once(
                token=token, chat_id=chat_id, caption=caption, photo_path=photo_path,
                endpoint=endpoint, payload_to_send=payload_to_send,
                telegram_file_id=telegram_file_id,
            )
        except TelegramAttemptError as exc:
            try:
                persisted = record_result(
                    notification_key=notification_key, chat_id=chat_id,
                    attempt_id=reservation.attempt_id, status=exc.outcome,
                    retry_after_at=exc.retry_after_at,
                )
            except DeliveryGuardError:
                persisted = "delivery_unknown"
            retry_delay = (
                _guarded_retry_delay(exc.retry_after_at, deadline)
                if exc.outcome == "retryable_failed" and persisted == "retryable_failed" else None
            )
            if retry_delay is not None and guarded_attempt + 1 < MAX_GUARDED_ATTEMPTS:
                sleep(retry_delay)
                continue
            return PhotoDeliveryReceipt(
                alert_id, release_id, snapshot_id, recipient_hash,
                "delivery_unknown" if persisted == "delivery_unknown" else "failed",
                error_class=exc.outcome, observation_id=observation_id,
            )
        try:
            persisted = record_result(
                notification_key=notification_key, chat_id=chat_id,
                attempt_id=reservation.attempt_id, status="delivered", message_id=result.message_id,
            )
        except DeliveryGuardError:
            persisted = "delivery_unknown"
        if persisted != "delivered":
            return PhotoDeliveryReceipt(
                alert_id, release_id, snapshot_id, recipient_hash, "delivery_unknown",
                error_class="delivery_result_persistence_unknown", observation_id=observation_id,
            )
        return PhotoDeliveryReceipt(
            alert_id, release_id, snapshot_id, recipient_hash, "delivered",
            message_id=result.message_id, telegram_file_id=file_id,
            telegram_file_id_hash=hashlib.sha256(file_id.encode("utf-8")).hexdigest()[:12] if file_id else None,
            observation_id=observation_id,
            sent_at=result.sent_at,
        )
    return PhotoDeliveryReceipt(
        alert_id, release_id, snapshot_id, recipient_hash, "failed",
        error_class="delivery_guard_attempt_limit", observation_id=observation_id,
    )


def summarize_photo_deliveries(deliveries: tuple[PhotoDeliveryReceipt, ...] | list[PhotoDeliveryReceipt]) -> DeliverySummary:
    """Aggregate sendPhoto receipts without exposing chat IDs or file IDs."""
    failed = [item for item in deliveries if item.status != "delivered"]
    return DeliverySummary(
        delivered_count=len(deliveries) - len(failed),
        failed_count=len(failed),
        failed_recipient_hashes=tuple(item.chat_id_hash for item in failed),
    )


def send_photo_briefs(
    *, token: str, chat_ids: tuple[str, ...], caption: str, photo_path: str | Path,
    mini_app_url: str, alert_id: str, release_id: str, snapshot_id: str,
    observation_id: str = "", notification_key: str = "",
    delivery_deadline=None,
) -> tuple[PhotoDeliveryReceipt, ...]:
    """Deliver one identical photo message per recipient without fail-fast.

    Each recipient receives an independent receipt.  A blocked chat, a 429 or
    a transient transport failure is recorded and cannot prevent delivery to
    the remaining configured chats.  The function never logs identifiers or
    Telegram response bodies.
    """
    if not chat_ids:
        raise ValueError("Telegram recipient list is empty")
    receipts: list[PhotoDeliveryReceipt] = []
    shared_file_id: str | None = None
    for chat_id in chat_ids:
        recipient_hash = hashlib.sha256(chat_id.encode("utf-8")).hexdigest()[:12]
        try:
            receipt = send_photo_brief(
                token=token,
                chat_id=chat_id,
                caption=caption,
                photo_path=photo_path,
                mini_app_url=mini_app_url,
                alert_id=alert_id,
                release_id=release_id,
                snapshot_id=snapshot_id,
                telegram_file_id=shared_file_id,
                observation_id=observation_id,
                notification_key=notification_key,
                delivery_deadline=delivery_deadline,
            )
        except (TelegramError, OSError, requests.RequestException) as exc:
            receipt = PhotoDeliveryReceipt(
                alert_id, release_id, snapshot_id, recipient_hash, "failed",
                error_class=type(exc).__name__.lower(),
                observation_id=observation_id,
            )
        receipts.append(receipt)
        if receipt.status == "delivered" and receipt.telegram_file_id:
            shared_file_id = receipt.telegram_file_id
    return tuple(receipts)
