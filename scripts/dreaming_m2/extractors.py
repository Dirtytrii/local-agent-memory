"""Pluggable extraction adapters, verbatim quote verification, and bidirectional anti-echo."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from .adapters import CanonicalSession
from .admission import digest
from .budget import ModelPricing
from .prefilter import CleanedAnchor, estimate_tokens

ALLOWED_KINDS = frozenset({"intent", "taste", "boundary", "fact", "workaround"})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
NEGATION_OR_CORRECTION_RE = re.compile(
    r"(?i)(例外|除外|不对|不是|不要|别再|改成|改为|取消|不再|纠正|推翻|exception|except|instead|don't|do not|stop using|actually)"
)


def normalize_for_fingerprint(text: str) -> str:
    """Normalize whitespace and punctuation for deterministic echo fingerprint matching."""
    return re.sub(r"[\s\W_]+", "", (text or "").casefold())


def compute_text_fingerprint(text: str) -> str:
    return digest(normalize_for_fingerprint(text).encode("utf-8"))


@dataclass(frozen=True)
class ExtractionRequest:
    source_id: str
    session_id: str
    scope: str
    anchors: tuple[CleanedAnchor, ...]
    baseline_summaries: tuple[str, ...] = ()
    max_output_tokens: int = 1024


@dataclass(frozen=True)
class ExtractionResult:
    proposals: tuple[dict[str, Any], ...]
    input_tokens: int
    output_tokens: int
    model: str
    provider: str
    escalated: bool = False


class BaseExtractor:
    """Common interface for offline stub, local Ollama, and explicit cloud extractors."""

    provider_kind: str = "stub"
    provider_name: str = "base"
    model_name: str = "base"
    pricing: ModelPricing = ModelPricing(0.0, 0.0)

    def estimate_input_tokens(self, req: ExtractionRequest) -> int:
        joined = "\n".join(a.cleaned_text for a in req.anchors)
        base = "\n".join(req.baseline_summaries)
        return estimate_tokens(joined) + estimate_tokens(base) + 64

    def extract(self, req: ExtractionRequest) -> ExtractionResult:
        raise NotImplementedError


class DeterministicStubExtractor(BaseExtractor):
    """Offline deterministic extractor used in tests and synthetic replays."""

    def __init__(
        self,
        callback: Callable[[ExtractionRequest], ExtractionResult | Sequence[dict[str, Any]]] | None = None,
        *,
        provider_kind: str = "stub",
        provider_name: str = "stub",
        model_name: str = "stub-v1",
        pricing: ModelPricing = ModelPricing(0.0, 0.0),
        raise_exc: BaseException | None = None,
    ) -> None:
        self.callback = callback
        self.provider_kind = provider_kind
        self.provider_name = provider_name
        self.model_name = model_name
        self.pricing = pricing
        self.raise_exc = raise_exc
        self.call_count = 0

    def extract(self, req: ExtractionRequest) -> ExtractionResult:
        self.call_count += 1
        if self.raise_exc is not None:
            raise self.raise_exc
        if self.callback is not None:
            out = self.callback(req)
            if isinstance(out, ExtractionResult):
                return out
            in_tok = self.estimate_input_tokens(req)
            out_tok = max(1, estimate_tokens(json.dumps(list(out), ensure_ascii=False)))
            return ExtractionResult(
                proposals=tuple(out),
                input_tokens=in_tok,
                output_tokens=out_tok,
                model=self.model_name,
                provider=self.provider_name,
            )
        proposals: list[dict[str, Any]] = []
        for idx, anchor in enumerate(req.anchors):
            proposals.append(
                {
                    "anchor_index": idx,
                    "event_id": anchor.event_id,
                    "quote": anchor.cleaned_text,
                    "scope": req.scope,
                    "kind": "taste",
                    "topic_key": "general",
                    "condition": "default",
                    "rule": anchor.cleaned_text.strip()[:120],
                    "exception": "",
                    "is_correction": False,
                    "new_exception": False,
                    "permanent": False,
                }
            )
        in_tok = self.estimate_input_tokens(req)
        out_tok = max(1, estimate_tokens(json.dumps(proposals, ensure_ascii=False)))
        return ExtractionResult(
            proposals=tuple(proposals),
            input_tokens=in_tok,
            output_tokens=out_tok,
            model=self.model_name,
            provider=self.provider_name,
        )


def _assert_loopback_endpoint(endpoint: str) -> None:
    parsed = urllib.parse.urlparse(endpoint)
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme not in {"http", "https"} or host not in LOOPBACK_HOSTS:
        raise ValueError("ollama_non_loopback_blocked")


class OllamaExtractor(BaseExtractor):
    """Local loopback-only Ollama JSON extractor (zero cloud cost, never falls back to cloud)."""

    provider_kind = "local_ollama"
    provider_name = "ollama"
    pricing = ModelPricing(0.0, 0.0)

    def __init__(
        self,
        *,
        endpoint: str = "http://127.0.0.1:11434/api/chat",
        model_name: str = "qwen2.5:7b",
        timeout_sec: int = 120,
    ) -> None:
        _assert_loopback_endpoint(endpoint)
        self.endpoint = endpoint
        self.model_name = model_name
        self.timeout_sec = timeout_sec

    def extract(self, req: ExtractionRequest) -> ExtractionResult:
        _assert_loopback_endpoint(self.endpoint)
        payload = {
            "model": self.model_name,
            "stream": False,
            "format": "json",
            "options": {"num_predict": req.max_output_tokens},
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Return JSON object {\"proposals\": [...]} extracting durable user intent/taste/boundary/fact "
                        "rules with exact quote verbatim from the provided user anchors."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "scope": req.scope,
                            "baselines": list(req.baseline_summaries),
                            "anchors": [
                                {"anchor_index": i, "event_id": a.event_id, "text": a.cleaned_text}
                                for i, a in enumerate(req.anchors)
                            ],
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.endpoint,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=self.timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = ((data.get("message") or {}).get("content")) or "{}"
        parsed = json.loads(content)
        items = parsed.get("proposals") if isinstance(parsed, dict) else []
        if not isinstance(items, list):
            items = []
        in_tok = int(data.get("prompt_eval_count") or self.estimate_input_tokens(req))
        out_tok = int(data.get("eval_count") or estimate_tokens(content))
        return ExtractionResult(
            proposals=tuple(items),
            input_tokens=in_tok,
            output_tokens=out_tok,
            model=self.model_name,
            provider=self.provider_name,
        )


class CloudExtractor(BaseExtractor):
    """Explicit cloud OpenAI-compatible JSON extractor with optional escalation model."""

    provider_kind = "cloud"

    def __init__(
        self,
        *,
        endpoint: str,
        api_key: str,
        model_name: str,
        pricing: ModelPricing,
        provider_name: str = "cloud",
        timeout_sec: int = 120,
        escalation_extractor: BaseExtractor | None = None,
    ) -> None:
        if not endpoint or not api_key or not model_name:
            raise ValueError("cloud_config_incomplete")
        self.endpoint = endpoint
        self.api_key = api_key
        self.model_name = model_name
        self.pricing = pricing
        self.provider_name = provider_name
        self.timeout_sec = timeout_sec
        self.escalation_extractor = escalation_extractor

    def extract(self, req: ExtractionRequest) -> ExtractionResult:
        payload = {
            "model": self.model_name,
            "max_tokens": req.max_output_tokens,
            "response_format": {"type": "json_object"},
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Return JSON object {\"proposals\": [...], \"needs_escalation\": false}. "
                        "Quotes must match the provided anchors verbatim."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "scope": req.scope,
                            "baselines": list(req.baseline_summaries),
                            "anchors": [
                                {"anchor_index": i, "event_id": a.event_id, "text": a.cleaned_text}
                                for i, a in enumerate(req.anchors)
                            ],
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.endpoint,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=self.timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        choices = data.get("choices") or []
        content = (((choices[0].get("message") or {}).get("content")) if choices else "{}") or "{}"
        parsed = json.loads(content)
        if (
            isinstance(parsed, dict)
            and parsed.get("needs_escalation") is True
            and self.escalation_extractor is not None
        ):
            esc = self.escalation_extractor.extract(req)
            usage = data.get("usage") or {}
            in_tok = int(usage.get("prompt_tokens") or self.estimate_input_tokens(req)) + esc.input_tokens
            out_tok = int(usage.get("completion_tokens") or estimate_tokens(content)) + esc.output_tokens
            return ExtractionResult(
                proposals=esc.proposals,
                input_tokens=in_tok,
                output_tokens=out_tok,
                model=esc.model,
                provider=esc.provider,
                escalated=True,
            )
        items = parsed.get("proposals") if isinstance(parsed, dict) else []
        if not isinstance(items, list):
            items = []
        usage = data.get("usage") or {}
        in_tok = int(usage.get("prompt_tokens") or self.estimate_input_tokens(req))
        out_tok = int(usage.get("completion_tokens") or estimate_tokens(content))
        return ExtractionResult(
            proposals=tuple(items),
            input_tokens=in_tok,
            output_tokens=out_tok,
            model=self.model_name,
            provider=self.provider_name,
        )


def _has_correction_signal(item: dict[str, Any], quote: str, *, matches_capsule: bool) -> bool:
    if item.get("is_correction") is True or item.get("new_exception") is True:
        return True
    # Verbatim capsule or post-read repeats often contain words like "不要"/"don't"
    # from the original rule itself; never let that waive echo suppression.
    if matches_capsule:
        return False
    return False


def verify_proposals(
    proposals: Sequence[dict[str, Any]],
    *,
    session: CanonicalSession,
    anchors: Sequence[CleanedAnchor],
    reads: Sequence[dict[str, Any]],
    capsule_fingerprints: Sequence[str] = (),
    slice_index: int = 0,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Verify model proposals against verbatim UTF-8 user events and suppress echoes."""
    anchor_by_idx = {i: a for i, a in enumerate(anchors)}
    anchor_by_eid = {a.event_id: a for a in anchors}
    fp_set = set(capsule_fingerprints)

    verified: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    for raw_item in proposals:
        if not isinstance(raw_item, dict):
            rejected.append({"reason": "invalid_proposal_shape"})
            continue

        anchor: CleanedAnchor | None = None
        if isinstance(raw_item.get("anchor_index"), int):
            anchor = anchor_by_idx.get(raw_item["anchor_index"])
        elif raw_item.get("event_id"):
            anchor = anchor_by_eid.get(str(raw_item["event_id"]))
        if anchor is None:
            rejected.append({"reason": "missing_anchor"})
            continue

        event = session.events[anchor.event_index]
        if event.role != "user" or not event.occurred_at:
            rejected.append({"reason": "invalid_source_event"})
            continue

        quote = str(raw_item.get("quote") or "").strip()
        if not quote:
            rejected.append({"reason": "missing_quote"})
            continue
        raw_bytes = event.text.encode("utf-8")
        if quote.encode("utf-8") not in raw_bytes or digest(raw_bytes) != anchor.raw_text_sha256:
            rejected.append({"reason": "quote_mismatch"})
            continue

        scope = str(raw_item.get("scope") or "")
        if scope != session.scope:
            rejected.append({"reason": "scope_mismatch"})
            continue

        kind = str(raw_item.get("kind") or "")
        if kind not in ALLOWED_KINDS:
            rejected.append({"reason": "invalid_kind"})
            continue

        topic_key = str(raw_item.get("topic_key") or "").strip()
        condition = str(raw_item.get("condition") or "").strip()
        rule = str(raw_item.get("rule") or "").strip()
        exception = str(raw_item.get("exception") or "").strip()
        if not topic_key or not condition or not rule:
            rejected.append({"reason": "missing_required_fields"})
            continue

        if kind == "workaround" and raw_item.get("permanent") is True:
            rejected.append({"reason": "workaround_cannot_be_permanent"})
            continue

        # Forward echo: prior bm_read in same session without explicit correction/exception.
        has_prior_read = any(int(r.get("event_index", -1)) < anchor.event_index for r in reads)
        # Reverse echo: exported capsule/handoff text re-imported without correction delta.
        raw_fp = compute_text_fingerprint(event.text)
        quote_fp = compute_text_fingerprint(quote)
        matches_capsule = (raw_fp in fp_set) or (quote_fp in fp_set)
        is_corr = _has_correction_signal(raw_item, quote, matches_capsule=matches_capsule)

        echo_reason = ""
        if has_prior_read and not is_corr:
            echo_reason = "forward_bm_read_echo"
        elif matches_capsule and not is_corr:
            echo_reason = "reverse_capsule_echo"

        echo_suppressed = bool(echo_reason)
        origin = (
            [event.parent_source_id, event.parent_event_id]
            if event.parent_source_id and event.parent_event_id
            else [session.source_id, event.event_id]
        )
        candidate_id = digest([scope, topic_key, condition, rule, exception])
        verified.append(
            {
                "candidate_id": candidate_id,
                "scope": scope,
                "kind": kind,
                "topic_key": topic_key,
                "condition": condition,
                "rule": rule,
                "exception": exception,
                "quote": quote,
                "occurred_at": event.occurred_at,
                "source_id": session.source_id,
                "session_id": session.session_id,
                "event_id": event.event_id,
                "origin": origin,
                "raw_text_sha256": anchor.raw_text_sha256,
                "slice_index": slice_index,
                "contradicts": bool(raw_item.get("contradicts", False)),
                "conflict_hint": bool(raw_item.get("conflict_hint", False)),
                "echo_suppressed": echo_suppressed,
                "echo_reason": echo_reason,
                "votes": 0 if echo_suppressed else 1,
                "review_state": "pending",
                "destination": "episode_or_short_l2" if kind == "workaround" else "domain_card",
            }
        )
    return verified, rejected
