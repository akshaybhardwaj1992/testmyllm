"""Voice agent testing service (D33): call-set upload, estimates and run creation.

A voice run is an ordinary run (run_type 'voice'): each uploaded call becomes an ad-hoc test case (the call with its
clip ids in metadata; the user turns' transcript as the input) and one test result whose "output" is the agent's
transcript, already known at upload. Voice metrics read the audio; text metrics (custom criteria, answer
relevancy, ...) read the transcript. Repeats, budget cap, gates, history, exports and re-run work unchanged.
"""
from __future__ import annotations

from decimal import Decimal

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import ApiError, bad_request, not_found
from app.evaluators.applicability import check, uses_judge
from app.evaluators.base import EvalInputs
from app.evaluators.runner import engine_versions
from app.models import JudgeConfig, Project, TestCase, TestResult, TestRun, User, VoiceCallSet, VoiceClip
from app.providers import openrouter
from app.schemas import CostLine
from app.schemas.voice import VoiceEstimateOut, VoiceManifest, VoiceRunIn
from app.services import estimate as est
from app.services.runs import ephemeral_expiry
from app.voice.audio import MAX_UPLOAD_BYTES, AudioError, Clip, normalize_wav

SOURCE_LABEL = "uploaded audio"


def _validation_message(e: ValidationError) -> str:
    out = []
    for err in e.errors()[:6]:
        loc = ".".join(str(x) for x in err["loc"])
        out.append(f"{loc}: {err['msg']}" if loc else err["msg"])
    return "Invalid manifest: " + "; ".join(out)


def _find(files: dict[str, bytes], name: str) -> str | None:
    if name in files:
        return name
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    if base in files:
        return base
    low = {k.lower(): k for k in files}
    return low.get(base.lower())


def ingest(db: Session, project: Project, manifest_raw: dict, files: dict[str, bytes]) -> VoiceCallSet:
    try:
        m = VoiceManifest.model_validate(manifest_raw)
    except ValidationError as e:
        raise bad_request(_validation_message(e)) from e
    wanted = [t.audio for c in m.calls for t in c.turns if t.audio]
    missing = sorted({n for n in wanted if _find(files, n) is None})
    if missing:
        more = f" (+{len(missing) - 8} more)" if len(missing) > 8 else ""
        raise bad_request(f"Audio file(s) named in the manifest were not uploaded: {', '.join(missing[:8])}{more}")
    clips: dict[str, Clip] = {}
    total = 0
    for n in wanted:
        key = _find(files, n)
        if key in clips:
            continue
        try:
            clips[key] = normalize_wav(files[key], key)
        except AudioError as e:
            raise bad_request(str(e)) from e
        total += len(clips[key].data)
        if total > MAX_UPLOAD_BYTES:
            raise bad_request(f"The audio is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB in total")

    prev = db.scalars(select(VoiceCallSet.version).where(
        VoiceCallSet.project_id == project.id, VoiceCallSet.key == m.key)).all()
    s = VoiceCallSet(project_id=project.id, key=m.key, name=m.name.strip(), description=m.description,
                     version=max(prev, default=0) + 1, calls=[], total_bytes=total)
    db.add(s)
    db.flush()
    rows: dict[str, VoiceClip] = {}
    for key, c in clips.items():
        row = VoiceClip(project_id=project.id, call_set_id=s.id, filename=c.filename[:255], sha256=c.sha256,
                        size_bytes=len(c.data), duration_s=c.duration_s, sample_rate=c.sample_rate,
                        channels=c.channels, data=c.data)
        db.add(row)
        rows[key] = row
    db.flush()
    calls = []
    for c in m.calls:
        turns = []
        for t in c.turns:
            row = rows[_find(files, t.audio)] if t.audio else None
            turns.append({"role": t.role, "text": t.text, "start_time": t.start_time,
                          "clip_id": row.id if row else None, "sha256": row.sha256 if row else None,
                          "duration": row.duration_s if row else None, "filename": row.filename if row else None})
        calls.append({"key": c.key, "name": c.name, "criteria": c.criteria, "reference": c.reference,
                      "tags": c.tags, "turns": turns})
    s.calls = calls
    db.commit()
    return s


# ------------------------------------------------------------------ transcripts → text-metric inputs
def _join(call: dict, role: str) -> str:
    texts = [t["text"].strip() for t in call["turns"] if t["role"] == role and (t.get("text") or "").strip()]
    if len(texts) <= 1:
        return texts[0] if texts else ""
    label = "User" if role == "user" else "Agent"
    return "\n".join(f"{label} turn {i + 1}: {x}" for i, x in enumerate(texts))


def user_transcript(call: dict) -> str:
    """The user turns' text ('' when the call has no transcript: question-based text metrics are then N/A)."""
    return _join(call, "user")


def case_input(call: dict) -> str:
    return _join(call, "user") or f"Call: {call['name']}"


def agent_transcript(call: dict) -> str | None:
    return _join(call, "assistant") or None


def call_inputs(call: dict) -> EvalInputs:
    return EvalInputs(
        question=user_transcript(call),
        response=agent_transcript(call), reference=call.get("reference"), criteria=call.get("criteria"),
        voice_turns=[{"role": t["role"], "text": t.get("text") or "", "clip_id": t.get("clip_id"),
                      "sha256": t.get("sha256"), "start_time": t.get("start_time")} for t in call["turns"]],
    )


# ------------------------------------------------------------------ runs
def _plan(db: Session, project: Project, body: VoiceRunIn) -> tuple[VoiceCallSet, JudgeConfig]:
    s = db.get(VoiceCallSet, body.call_set_id)
    if s is None or s.project_id != project.id:
        raise not_found("Call set")
    judge = db.get(JudgeConfig, body.judge_config_id)
    if judge is None or judge.project_id != project.id:
        raise not_found("Judge config")
    return s, judge


def estimate(db: Session, project: Project, body: VoiceRunIn) -> VoiceEstimateOut:
    s, judge = _plan(db, project, body)
    pairs = [(m.metric, m.engine) for m in body.metrics]
    inputs = [call_inputs(c) for c in s.calls]
    j, notes = est.estimate_judge([p for p in pairs if uses_judge(*p)], inputs, body.repeats)
    free_pairs = [p for p in pairs if not uses_judge(*p)]
    free_est, free_notes = est.estimate_judge(free_pairs, inputs, body.repeats)
    price = openrouter.model_price(judge.model)
    judge_usd = est.usd(j.input_tokens, j.output_tokens, price) if j.calls else 0.0
    warnings = []
    if j.calls and price is None:
        warnings.append(f"No price known for judge {judge.model}.")
    notes += [n for n in free_notes if n not in notes]
    if notes:
        warnings.append(f"{len(notes)} metric/input combination(s) will be recorded as N/A.")
    if any(p == ("audio_glitches", "deepeval") for p in pairs):
        warnings.append("Audio glitches calls the judge only for calls where it finds glitches; the estimate assumes all.")
    secs = sum((t.get("duration") or 0) for c in s.calls for t in c["turns"])
    return VoiceEstimateOut(
        calls=len(s.calls), audio_seconds=round(secs, 1),
        judge=CostLine(usd=judge_usd, input_tokens=j.input_tokens, output_tokens=j.output_tokens),
        total_usd=judge_usd, judge_calls=j.calls, free_checks=free_est.applicable, not_applicable=notes[:50],
        warnings=warnings,
    )


def create_run(db: Session, project: Project, body: VoiceRunIn, user: User) -> TestRun:
    s, judge = _plan(db, project, body)
    pairs = [(m.metric, m.engine) for m in body.metrics]
    if not any(check(m, e, call_inputs(c))[0] for c in s.calls for m, e in pairs):
        raise ApiError(400, "no_applicable_metrics", "None of the selected metrics can run on these calls")
    e = estimate(db, project, body)
    label = body.output_label.strip()
    outputs = [{"label": label, "source": "voice", "model": SOURCE_LABEL}]
    expires_at = ephemeral_expiry(project)
    snapshot = {
        "source": "voice",
        "call_set": {"id": s.id, "key": s.key, "version": s.version, "name": s.name},
        "case_count": len(s.calls),
        "metrics": [m.model_dump() for m in body.metrics],
        "outputs": outputs,
        "repeats": body.repeats, "use_cache": body.use_cache and expires_at is None, "budget_usd": body.budget_usd,
        "judge": {"id": judge.id, "name": judge.name, "provider_id": judge.provider_id, "model": judge.model,
                  "temperature": judge.temperature, "embedding_model": judge.embedding_model},
        "warnings": [],
        "ephemeral": expires_at is not None,
    }
    run = TestRun(
        project_id=project.id, expires_at=expires_at, run_type="voice", judge_config_id=judge.id,
        run_name=(body.run_name or "").strip() or f"{s.name} v{s.version} · {label}",
        repeats=body.repeats, use_cache=snapshot["use_cache"],
        budget_usd=Decimal(str(body.budget_usd)) if body.budget_usd else None,
        estimated_cost_usd=Decimal(str(round(e.total_usd, 6))) if e.total_usd is not None else None,
        status="queued", total_tests=len(s.calls), config_snapshot=snapshot,
        engine_versions=engine_versions(), created_by=user.id,
    )
    db.add(run)
    db.flush()
    for i, c in enumerate(s.calls):
        case = TestCase(project_id=project.id, dataset_version_id=None, position=i, input=case_input(c),
                        expected_output=c.get("reference"), criteria=c.get("criteria"), tags=c.get("tags") or [],
                        case_metadata={"origin": "voice", "call": c, "set": f"{s.key}@{s.version}"})
        db.add(case)
        db.flush()
        db.add(TestResult(run_id=run.id, test_case_id=case.id, output_label=label, source_model=SOURCE_LABEL,
                          output_source="voice", model_output=agent_transcript(c), status="pending"))
    db.commit()
    return run


def rerun_body(run: TestRun) -> VoiceRunIn:
    snap = run.config_snapshot
    if run.judge_config_id is None:
        raise ApiError(409, "judge_deleted", "The judge used by this run was deleted; start a new run instead")
    return VoiceRunIn(project_id=run.project_id, call_set_id=snap["call_set"]["id"], metrics=snap["metrics"],
                      judge_config_id=run.judge_config_id, repeats=snap["repeats"],
                      use_cache=snap.get("use_cache", True), budget_usd=snap.get("budget_usd"),
                      run_name=run.run_name, output_label=snap["outputs"][0]["label"])
