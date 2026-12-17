"""Voice agent testing (D33): audio intake, the DeepEval voice metrics (real, deterministic), voice runs."""
import asyncio
import io
import json
import wave
import zipfile

import pytest

from app.evaluators import applicability, runner
from app.evaluators import voice as V
from app.evaluators.base import EvalInputs, JudgeSettings
from app.evaluators.deepeval_evaluator import DeepEvalEvaluator
from app.voice.audio import AudioError, _synth, normalize_wav, read_archive, sample_pack

API = "/api/v1"
JUDGE = JudgeSettings(model="openai/gpt-4o-mini", api_key="sk-or-v1-test", base_url="https://openrouter.ai/api/v1")


def _wav(width: int, frames: bytes, ch: int = 1, sr: int = 16000) -> bytes:
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(ch)
        w.setsampwidth(width)
        w.setframerate(sr)
        w.writeframes(frames)
    return b.getvalue()


# ------------------------------------------------------------------ intake
def test_normalize_converts_bit_depths_to_16_bit():
    c8 = normalize_wav(_wav(1, bytes([128, 255, 0]) * 100), "a.wav")
    c24 = normalize_wav(_wav(3, b"\x00\x00\x40" * 300), "b.wav")
    for c in (c8, c24):
        with wave.open(io.BytesIO(c.data)) as w:
            assert w.getsampwidth() == 2 and w.getnframes() == 300
    with wave.open(io.BytesIO(c24.data)) as w:
        assert int.from_bytes(w.readframes(1), "little", signed=True) == 0x4000  # MSBs kept
    assert c8.sample_rate == 16000 and c8.duration_s == round(300 / 16000, 3) and len(c8.sha256) == 64


@pytest.mark.parametrize("data,msg", [
    (b"ID3\x04" + b"\x00" * 100, "not a WAV"),
    (_wav(2, b""), "no audio"),
    (_wav(2, b"\x00\x00" * 30, ch=3), "channels"),
    (_wav(2, b"\x00\x00" * 30, sr=4000), "sample rate"),
])
def test_normalize_rejects_bad_audio(data, msg):
    with pytest.raises(AudioError, match=msg):
        normalize_wav(data, "x.wav")


def _zip(entries: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for k, v in entries.items():
            z.writestr(k, v)
    return out.getvalue()


def test_archive_reading_is_path_safe_and_validated():
    m, files = read_archive(_zip({"pack/manifest.json": b'{"name": "x", "calls": []}', "pack/audio/a.wav": b"1",
                                  "__MACOSX/pack/._a.wav": b"junk"}))
    assert m["name"] == "x" and set(files) == {"a.wav"}
    with pytest.raises(AudioError, match="no manifest"):
        read_archive(_zip({"a.wav": b"1"}))
    with pytest.raises(AudioError, match="unique"):
        read_archive(_zip({"manifest.json": b"{}", "x/a.wav": b"1", "y/a.wav": b"2"}))
    with pytest.raises(AudioError, match="not valid JSON"):
        read_archive(_zip({"manifest.json": b"{nope"}))
    with pytest.raises(AudioError, match="valid ZIP"):
        read_archive(b"not a zip")


# ------------------------------------------------------------------ the real DeepEval voice metrics
def test_every_voice_metric_maps_to_a_real_deepeval_class():
    import deepeval.metrics.voice as v
    from deepeval.metrics import AudioGlitchMetric  # noqa: F401 - must exist in the pinned version

    assert set(applicability.VOICE_METRICS) == set(V.CLASSES) | {"audio_glitches"}
    for name, cls in V.CLASSES.items():
        assert hasattr(v, cls), cls
        impl = applicability.METRICS[name].impl("deepeval")
        assert impl.requires == {"audio"} and impl.uses_judge is False
    assert applicability.METRICS["audio_glitches"].impl("deepeval").uses_judge is True


def _clips(monkeypatch, mapping: dict[int, bytes]):
    monkeypatch.setattr("app.voice.storage.load_clips", lambda ids: {i: mapping[i] for i in ids if i in mapping})


def _turns(*spec):
    return [{"role": r, "text": t, "clip_id": cid, "sha256": None, "start_time": st} for r, t, cid, st in spec]


GOOD = _turns(("user", "Book a table", 1, 0.0), ("assistant", "For how many?", 2, 2.2),
              ("user", "Four", 3, 4.3), ("assistant", "Booked for four.", 4, 5.9))
BROKEN = _turns(("user", "Book a table", 1, 0.0), ("assistant", "For how many?", 5, 6.8),
                ("user", "Four", 3, 9.6), ("assistant", "", None, None))


def _audio():
    return {1: _synth(1.6, 140, seed=1), 2: _synth(1.5, 205, seed=2), 3: _synth(1.0, 138, seed=3),
            4: _synth(1.8, 200, seed=4), 5: _synth(2.2, 200, amp=1.7, noise=0.2, gap_mid=0.9, flat=True, seed=6)}


def test_voice_metrics_score_real_audio_without_a_judge(monkeypatch):
    _clips(monkeypatch, _audio())
    ev = DeepEvalEvaluator(JUDGE)
    good, broken = EvalInputs(question="", voice_turns=GOOD), EvalInputs(question="", voice_turns=BROKEN)
    r = asyncio.run(ev.score("voice_reliability", good, 0.7))
    assert r.score >= 0.7 and r.cost_usd == 0.0 and r.input_tokens is None
    r = asyncio.run(ev.score("voice_reliability", broken, 0.7))
    assert r.score == 0.0 and "turn 4: audio missing (critical)" in r.reason
    r = asyncio.run(ev.score("turn_taking", broken, 0.6))
    assert "turn 1→2: gap 5.2s" in r.reason


def test_voice_metric_without_enough_audio_is_not_applicable(monkeypatch):
    _clips(monkeypatch, _audio())
    ev = DeepEvalEvaluator(JUDGE)
    n = asyncio.run(runner.run_metric(ev, "voice_consistency", EvalInputs(question="", voice_turns=BROKEN), 0.7, 0, 30))
    assert n.status == "not_applicable" and "two decodable assistant audio turns" in n.reason
    assert n.judge_model is None  # deterministic metrics are never judge-attributed
    n = asyncio.run(runner.run_metric(ev, "voice_reliability", EvalInputs(question="", voice_turns=GOOD), 0.7, 0, 30))
    assert n.status == "passed" and n.judge_model is None and n.judge_cost_usd == 0.0


def test_deleted_audio_is_not_applicable(monkeypatch):
    _clips(monkeypatch, {})
    ev = DeepEvalEvaluator(JUDGE)
    n = asyncio.run(runner.run_metric(ev, "audio_integrity", EvalInputs(question="", voice_turns=GOOD), 0.7, 0, 30))
    assert n.status == "not_applicable" and "deleted" in n.reason


def test_describe_breakdown():
    bd = {"events": [{"type": "clipping", "turn": 1, "fraction": 0.14, "critical": False},
                     {"type": "audio_missing", "turn": 3, "critical": True}],
          "transitions": [{"from_turn": 0, "to_turn": 1, "kind": "overlap", "gap_seconds": -0.4}]}
    assert V.describe(bd) == "turn 2: clipping 14%; turn 4: audio missing (critical); turn 1→2: overlap 0.4s"
    assert V.describe(None) is None and V.describe({}) is None


# ------------------------------------------------------------------ API + runs
@pytest.fixture
def real_voice(monkeypatch):
    """The fake DeepEval engine scores text metrics; voice metrics run on the real DeepEval code."""
    fake = runner.EVALUATORS["deepeval"]

    class Hybrid(fake):
        async def score(self, metric, inputs, threshold):
            if metric in applicability.VOICE_METRICS:
                return await V.score(metric, inputs, threshold, lambda: None)
            return await super().score(metric, inputs, threshold)

    monkeypatch.setitem(runner.EVALUATORS, "deepeval", Hybrid)


def _upload_sample(c, pid):
    r = c.post(f"{API}/projects/{pid}/voice-call-sets",
               files={"archive": ("sample.zip", sample_pack(), "application/zip")})
    assert r.status_code == 201, r.text
    return r.json()


def test_upload_sample_pack_and_play_clips(setup):
    c, pid = setup["client"], setup["project"]["id"]
    pack = c.get(f"{API}/voice/sample-pack.zip")
    assert pack.status_code == 200 and pack.headers["content-type"] == "application/zip"
    s = _upload_sample(c, pid)
    assert s["key"] == "sample-restaurant-booking-calls" and s["version"] == 1 and len(s["calls"]) == 2
    turn = s["calls"][0]["turns"][1]
    assert turn["role"] == "assistant" and turn["filename"] == "good_a1.wav" and turn["duration"] == 1.5
    assert s["calls"][1]["turns"][3]["clip_id"] is None  # the agent never answered
    clip = c.get(f"{API}/voice-clips/{turn['clip_id']}")
    assert clip.status_code == 200 and clip.headers["content-type"] == "audio/wav" and clip.content[:4] == b"RIFF"
    assert _upload_sample(c, pid)["version"] == 2  # same key = next version
    assert len(c.get(f"{API}/projects/{pid}/voice-call-sets").json()) == 1  # latest only


def test_upload_manifest_with_files_and_errors(setup):
    c, pid = setup["client"], setup["project"]["id"]
    manifest = {"name": "Support line", "calls": [{"name": "Refund call", "turns": [
        {"role": "user", "text": "I want a refund", "audio": "u1.wav", "start_time": 0},
        {"role": "assistant", "text": "Sure", "audio": "a1.wav", "start_time": 2}]}]}
    files = [("files", ("u1.wav", _synth(1.0, 140), "audio/wav")), ("files", ("a1.wav", _synth(1.0, 200), "audio/wav"))]
    r = c.post(f"{API}/projects/{pid}/voice-call-sets", data={"manifest": json.dumps(manifest)}, files=files)
    assert r.status_code == 201, r.text
    assert r.json()["calls"][0]["key"] == "refund-call" and r.json()["total_bytes"] > 0

    r = c.post(f"{API}/projects/{pid}/voice-call-sets", data={"manifest": json.dumps(manifest)}, files=files[:1])
    assert r.status_code == 400 and "a1.wav" in r.json()["message"]
    bad = files[:1] + [("files", ("a1.wav", b"ID3 mp3 bytes" * 10, "audio/mpeg"))]
    r = c.post(f"{API}/projects/{pid}/voice-call-sets", data={"manifest": json.dumps(manifest)}, files=bad)
    assert r.status_code == 400 and "not a WAV" in r.json()["message"]
    no_audio = {"name": "x", "calls": [{"name": "c", "turns": [{"role": "user", "text": "hi"}]}]}
    r = c.post(f"{API}/projects/{pid}/voice-call-sets", data={"manifest": json.dumps(no_audio)})
    assert r.status_code == 400 and "needs audio" in r.json()["message"]


def test_voice_run_scores_calls_end_to_end(setup, real_voice, fake_judge):
    c, pid = setup["client"], setup["project"]["id"]
    s = _upload_sample(c, pid)
    body = {"project_id": pid, "call_set_id": s["id"], "judge_config_id": setup["judge"]["id"],
            "metrics": [{"metric": "voice_reliability", "engine": "deepeval"},
                        {"metric": "turn_taking", "engine": "deepeval"},
                        {"metric": "voice_consistency", "engine": "deepeval"},
                        {"metric": "custom_criteria", "engine": "deepeval"}]}
    est = c.post(f"{API}/voice-runs/estimate", json=body).json()
    assert est["calls"] == 2 and est["audio_seconds"] > 10 and est["free_checks"] == 6 and est["judge_calls"] > 0
    r = c.post(f"{API}/voice-runs", json=body)
    assert r.status_code == 201, r.text
    run = c.get(f"{API}/test-runs/{r.json()['id']}").json()
    assert run["status"] == "completed" and run["run_type"] == "voice" and run["total_tests"] == 2

    items = c.get(f"{API}/test-runs/{run['id']}/results?page_size=10").json()["items"]
    by = {i["case"]["voice_call"]["key"]: i for i in items}
    ok, broken = by["booking-ok"], by["booking-broken"]
    assert ok["model_output"].startswith("Agent turn 1: Sure!") and ok["case"]["input"].startswith("User turn 1:")
    agg = {a["metric_name"]: a for a in ok["aggregates"]}
    assert agg["voice_reliability"]["status"] == "passed" and agg["voice_reliability"]["judge_model"] is None
    assert agg["custom_criteria"]["judge_model"] == "openai/gpt-4o-mini"  # text metric on the transcript
    agg = {a["metric_name"]: a for a in broken["aggregates"]}
    assert agg["voice_reliability"]["status"] == "failed" and "audio missing" in agg["voice_reliability"]["reason"]
    assert agg["voice_consistency"]["status"] == "not_applicable"
    assert broken["status"] == "failed"
    # both sample calls share the user script, so the results search also matches the call's name
    found = c.get(f"{API}/test-runs/{run['id']}/results", params={"q": "glitchy"}).json()["items"]
    assert [i["case"]["voice_call"]["key"] for i in found] == ["booking-broken"]
    # only the text metric reached the (fake) judge: 2 calls x custom_criteria
    assert [m for m, *_ in fake_judge.calls] == ["custom_criteria", "custom_criteria"]

    # quality gates evaluate voice runs like any other run (the CLI's `testmyllm gate --run` relies on this)
    gate = c.post(f"{API}/quality-gates", json={"project_id": pid, "name": "Voice gate", "rules": [
        {"metric": "voice_reliability", "engine": "deepeval", "min_score": 0.99}]})
    assert gate.status_code == 201, gate.text
    ev = c.post(f"{API}/quality-gates/{gate.json()['id']}/evaluate", json={"run_id": run["id"], "record": False})
    assert ev.status_code == 200, ev.text
    (rule,) = ev.json()["gate"]["rules"]
    assert not rule["passed"] and "No scored results" not in rule["checks"][0]["detail"]  # broken call drags it down

    again = c.post(f"{API}/test-runs/{run['id']}/rerun")
    assert again.status_code == 201 and again.json()["run_type"] == "voice"


def test_deleting_a_set_deletes_its_audio(setup):
    c, pid = setup["client"], setup["project"]["id"]
    s = _upload_sample(c, pid)
    clip_id = s["calls"][0]["turns"][0]["clip_id"]
    assert c.delete(f"{API}/voice-call-sets/{s['id']}").status_code == 204
    assert c.get(f"{API}/voice-clips/{clip_id}").status_code == 404
    assert c.get(f"{API}/projects/{pid}/voice-call-sets").json() == []


def test_voice_endpoints_respect_project_access(setup, client, db):
    from tests.conftest import make_user

    c, pid = setup["client"], setup["project"]["id"]
    clip_id = _upload_sample(c, pid)["calls"][0]["turns"][0]["clip_id"]
    make_user(db, "other@example.com")
    c.post(f"{API}/auth/logout")
    assert c.post(f"{API}/auth/login", json={"email": "other@example.com", "password": "pw-123456"}).status_code == 200
    assert c.get(f"{API}/voice-clips/{clip_id}").status_code in (403, 404)
    assert c.get(f"{API}/projects/{pid}/voice-call-sets").status_code in (403, 404)
