"""DeepEval voice metrics (deepeval==4.3.5, decision D33), called by the DeepEval adapter.

The acoustic metrics are deterministic signal analysis (numpy): no judge call, no cost. AudioGlitchMetric's
detection is deterministic too, but it asks the judge to explain what it found. A metric that lacks the audio it
needs (e.g. voice consistency with one agent clip) reports "skipped"; that becomes N/A with DeepEval's reason.
"""
from __future__ import annotations

import asyncio
from typing import Any

from app.evaluators.base import EngineScore, EvalInputs, NotApplicableError

CLASSES = {
    "voice_reliability": "VoiceReliabilityMetric",
    "agent_responsiveness": "AgentResponsivenessMetric",
    "audio_integrity": "AudioIntegrityMetric",
    "turn_taking": "TurnTakingNaturalnessMetric",
    "voice_naturalness": "VoiceNaturalnessMetric",
    "speech_intelligibility": "SpeechIntelligibilityMetric",
    "voice_consistency": "VoiceConsistencyMetric",
}
NO_TRANSCRIPT = "[no transcript]"


def build_case(inputs: EvalInputs, clips: dict[int, bytes]):
    from deepeval.test_case import Audio, ConversationalTestCase, Turn

    turns = []
    for t in inputs.voice_turns or []:
        audio = None
        if t.get("clip_id"):
            data = clips.get(t["clip_id"])
            if data is None:
                raise NotApplicableError("This call's audio was deleted (its call set was removed)")
            audio = Audio.from_bytes(data, "audio/wav", start_time=t.get("start_time"))
        turns.append(Turn(role=t["role"], content=(t.get("text") or "").strip() or NO_TRANSCRIPT, audio=audio))
    return ConversationalTestCase(turns=turns)


def _pct(x: Any) -> str:
    return f"{float(x) * 100:.0f}%"


def _events(bd: dict) -> list[dict]:
    ev = list(bd.get("events") or [])
    for k in ("responsiveness", "audio_integrity"):
        ev += (bd.get(k) or {}).get("events") or []
    seen, out = set(), []
    for e in ev:
        key = (e.get("type"), e.get("turn"))
        if key not in seen:
            seen.add(key)
            out.append(e)
    return out


def describe(breakdown: Any) -> str | None:
    """A short human-readable line from DeepEval's score breakdown (turns are shown 1-based)."""
    if not isinstance(breakdown, dict):
        return None
    parts: list[str] = []
    for e in _events(breakdown)[:8]:
        what = str(e.get("type", "event")).replace("_", " ")
        if e.get("fraction") is not None:
            what += f" {_pct(e['fraction'])}"
        if e.get("critical"):
            what += " (critical)"
        parts.append(f"turn {int(e['turn']) + 1}: {what}" if e.get("turn") is not None else what)
    for tr in (breakdown.get("transitions") or [])[:8]:
        gap = tr.get("gap_seconds")
        if gap is not None:
            kind = "overlap" if tr.get("kind") == "overlap" else "gap"
            parts.append(f"turn {tr['from_turn'] + 1}→{tr['to_turn'] + 1}: {kind} {abs(float(gap)):.1f}s")
    for t in (breakdown.get("turns") or [])[:8]:
        if not isinstance(t, dict) or t.get("turn") is None or t.get("score") is None:
            continue
        bits = []
        if t.get("clipping_fraction"):
            bits.append(f"clipping {_pct(t['clipping_fraction'])}")
        if t.get("dropout_events"):
            bits.append(f"{t['dropout_events']} dropout(s)")
        if t.get("silence_fraction"):
            bits.append(f"silence {_pct(t['silence_fraction'])}")
        if t.get("estimated_snr_db") is not None and float(t["estimated_snr_db"]) < 20:
            bits.append(f"SNR {float(t['estimated_snr_db']):.0f} dB")
        parts.append(f"turn {int(t['turn']) + 1}: {float(t['score']):.2f}" + (f" ({', '.join(bits)})" if bits else ""))
    return "; ".join(parts) or None


async def score(metric: str, inputs: EvalInputs, threshold: float | None, judge_model) -> EngineScore:
    from app.voice.storage import load_clips

    ids = [t["clip_id"] for t in inputs.voice_turns or [] if t.get("clip_id")]
    clips = await asyncio.to_thread(load_clips, ids)
    case = build_case(inputs, clips)
    kw: dict[str, Any] = {"include_reason": True}
    if threshold is not None:
        kw["threshold"] = threshold
    if metric == "audio_glitches":
        from deepeval.metrics import AudioGlitchMetric

        m = AudioGlitchMetric(model=judge_model(), async_mode=True, **kw)
        await m.a_measure(case, _show_indicator=False)
    else:
        import deepeval.metrics.voice as v

        m = getattr(v, CLASSES[metric])(**kw)
        await asyncio.to_thread(m.measure, case, _show_indicator=False)  # CPU-bound signal analysis
    if getattr(m, "error", None):
        raise RuntimeError(str(m.error))
    reason = getattr(m, "reason", None)
    if m.score is None:
        raise NotApplicableError(reason or "DeepEval could not score this call's audio")
    detail = describe(getattr(m, "score_breakdown", None))
    if detail:
        reason = f"{reason or ''} Details: {detail}.".strip()
    cost = getattr(m, "evaluation_cost", None) if metric == "audio_glitches" else 0.0
    in_tok = getattr(m, "input_tokens", None) if metric == "audio_glitches" else None
    out_tok = getattr(m, "output_tokens", None) if metric == "audio_glitches" else None
    return EngineScore(score=float(m.score), reason=reason[:4000] if reason else None, input_tokens=in_tok or None,
                       output_tokens=out_tok or None, cost_usd=float(cost) if cost is not None else None)
