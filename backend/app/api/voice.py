"""Voice agent testing API (decision D33): upload call recordings, play clips, estimate and start voice runs."""
import json

from fastapi import APIRouter, Depends, File, Form, Response, UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session, defer

from app.api.deps import current_user
from app.core.db import get_db
from app.core.errors import bad_request, not_found
from app.models import User, VoiceCallSet, VoiceClip
from app.schemas import RunOut
from app.schemas.voice import VoiceEstimateOut, VoiceRunIn, VoiceSetOut
from app.services import runs as run_svc
from app.services import voice as svc
from app.services.access import require_project
from app.voice.audio import MAX_CLIP_BYTES, MAX_FILES, MAX_UPLOAD_BYTES, AudioError, read_archive, sample_pack

router = APIRouter(tags=["voice"])


async def _read(f: UploadFile, limit: int) -> bytes:
    data = await f.read(limit + 1)
    if len(data) > limit:
        raise bad_request(f"{f.filename}: larger than {limit // (1024 * 1024)} MB")
    return data


@router.post("/projects/{project_id}/voice-call-sets", response_model=VoiceSetOut, status_code=201)
async def upload_set(
    project_id: int,
    archive: UploadFile | None = File(None, description="ZIP with manifest.json and the audio files"),
    manifest: str | None = Form(None, description="Manifest JSON (when sending audio files individually)"),
    files: list[UploadFile] | None = File(None, description="16-bit PCM WAV files named in the manifest"),
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    """Upload calls: either one ZIP (`archive`) or a `manifest` plus the WAV `files` it names.
    Posting a manifest whose key already exists creates the set's next version."""
    project, _ = require_project(db, project_id, user, "editor")
    if archive is not None and archive.filename:
        try:
            raw_manifest, blobs = read_archive(await _read(archive, MAX_UPLOAD_BYTES))
        except AudioError as e:
            raise bad_request(str(e)) from e
    else:
        if not manifest:
            raise bad_request("Send a ZIP as `archive`, or a `manifest` with its audio `files`")
        try:
            raw_manifest = json.loads(manifest)
        except json.JSONDecodeError as e:
            raise bad_request(f"The manifest is not valid JSON: {e}") from e
        files = files or []
        if len(files) > MAX_FILES:
            raise bad_request(f"At most {MAX_FILES} files per upload")
        blobs, total = {}, 0
        for f in files:
            name = (f.filename or "").replace("\\", "/").rsplit("/", 1)[-1]
            if not name:
                continue
            if name in blobs:
                raise bad_request(f"Two files are named {name}; file names must be unique")
            blobs[name] = await _read(f, MAX_CLIP_BYTES)
            total += len(blobs[name])
            if total > MAX_UPLOAD_BYTES:
                raise bad_request(f"The upload is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
    if not isinstance(raw_manifest, dict):
        raise bad_request("The manifest must be a JSON object with `name` and `calls`")
    return svc.ingest(db, project, raw_manifest, blobs)


@router.get("/projects/{project_id}/voice-call-sets", response_model=list[VoiceSetOut])
def list_sets(project_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Latest version of each call set."""
    require_project(db, project_id, user)
    rows = db.scalars(select(VoiceCallSet).where(VoiceCallSet.project_id == project_id)
                      .order_by(VoiceCallSet.key, VoiceCallSet.version.desc())).all()
    latest: dict[str, VoiceCallSet] = {}
    for s in rows:
        latest.setdefault(s.key, s)
    return sorted(latest.values(), key=lambda s: s.id, reverse=True)


@router.delete("/voice-call-sets/{set_id}", status_code=204)
def delete_set(set_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Deletes the set and its audio. Past runs keep their scores; their recordings no longer play."""
    s = db.get(VoiceCallSet, set_id)
    if s is None:
        raise not_found("Call set")
    require_project(db, s.project_id, user, "editor")
    db.delete(s)
    db.commit()
    return Response(status_code=204)


@router.get("/voice-clips/{clip_id}", response_class=Response,
            responses={200: {"content": {"audio/wav": {}}, "description": "16-bit PCM WAV"}})
def get_clip(clip_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    meta = db.scalar(select(VoiceClip).options(defer(VoiceClip.data)).where(VoiceClip.id == clip_id))
    if meta is None:
        raise not_found("Audio clip")
    require_project(db, meta.project_id, user)
    data = db.scalar(select(VoiceClip.data).where(VoiceClip.id == clip_id))
    return Response(content=data, media_type="audio/wav", headers={
        "Cache-Control": "private, max-age=3600",
        "Content-Disposition": f'inline; filename="{meta.filename}"',
    })


@router.get("/voice/sample-pack.zip", response_class=Response,
            responses={200: {"content": {"application/zip": {}}, "description": "Sample upload"}})
def sample(user: User = Depends(current_user)):
    """A ready-to-upload ZIP (two synthetic calls) that also documents the manifest format."""
    return Response(content=sample_pack(), media_type="application/zip",
                    headers={"Content-Disposition": 'attachment; filename="testmyllm-voice-sample.zip"'})


# ------------------------------------------------------------------ runs
@router.post("/voice-runs/estimate", response_model=VoiceEstimateOut)
def estimate(body: VoiceRunIn, db: Session = Depends(get_db), user: User = Depends(current_user)):
    project, _ = require_project(db, body.project_id, user, "editor")
    return svc.estimate(db, project, body)


@router.post("/voice-runs", response_model=RunOut, status_code=201)
def create_run(body: VoiceRunIn, db: Session = Depends(get_db), user: User = Depends(current_user)):
    project, _ = require_project(db, body.project_id, user, "editor")
    run = svc.create_run(db, project, body, user)
    run_svc.enqueue_run(db, run)
    db.refresh(run)
    return run_svc.run_out(db, run)
