from fastapi import APIRouter, HTTPException, UploadFile
from fastapi.responses import FileResponse

from backend.models import OpenProjectRequest, RenderPlan, Segment
from backend.queue import render_queue
from backend.render import concat_segments
from backend.storage import active_folder, load_plan, project_dir, save_clip, save_image, save_plan, set_active_folder

router = APIRouter()


# ---------------------------------------------------------------------------
# Projects / plans
# ---------------------------------------------------------------------------
@router.get("/projects/state")
def project_state() -> dict:
    """Return the currently active project (folder path + plan) or null if none is open."""
    folder = active_folder()
    if folder is None:
        return {"path": None, "plan": None}
    return {"path": str(folder), "plan": load_plan()}


@router.post("/projects/open")
def open_project(req: OpenProjectRequest) -> dict:
    """Point the app at a project folder (creating it if needed) and load
    its timeline into the in-memory session state so the UI can restore
    the canvas. Returns the resolved folder path plus the plan."""
    folder = set_active_folder(req.path)
    return {"path": str(folder), "plan": load_plan()}


@router.post("/projects")
def save_project(plan: RenderPlan) -> RenderPlan:
    save_plan(plan)
    return plan


@router.get("/projects")
def get_project() -> RenderPlan:
    return load_plan()


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------
@router.post("/projects/images")
async def upload_image(file: UploadFile) -> dict:
    data = await file.read()
    dest = save_image(file.filename, data)
    # dest.name is the content-addressed (deduplicated) filename.
    return {"path": str(dest), "url": f"/api/projects/images/{dest.name}"}


@router.get("/projects/images/{filename}")
def get_image(filename: str) -> FileResponse:
    path = project_dir() / "images" / filename
    if not path.exists():
        raise HTTPException(404, "Image not found")
    return FileResponse(path)


# ---------------------------------------------------------------------------
# Rendered clips — content-addressed (<sha256>.mp4) files written by
# backend/generate.py into clips/, played in the preview window once a
# segment's status is "done".
# ---------------------------------------------------------------------------
@router.post("/projects/files")
async def upload_project_file(file: UploadFile) -> dict:
    """Store a file dropped from the OS (Finder) into clips/ under its
    content-addressed name. Returns the stored filename so the client can emit
    'filedrop' and Python can assign it to the target segment."""
    if not active_folder():
        raise HTTPException(400, "No project folder open")
    data = await file.read()
    # Write to a temp file, then save_clip content-addresses it.
    import tempfile
    from pathlib import Path
    suffix = Path(file.filename or '').suffix.lower() or '.mp4'
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(data)
        tmp_path = Path(tmp.name)
    try:
        dest = save_clip(tmp_path)
        return {"name": dest.name}
    finally:
        tmp_path.unlink(missing_ok=True)


@router.post("/projects/files/from-path")
async def upload_project_file_from_path(req: dict) -> dict:
    """Store a file from an absolute filesystem path (sent by apps like XnViewMP
    that drag with text/uri-list instead of File objects). The path is read
    directly and stored content-addressed in clips/."""
    if not active_folder():
        raise HTTPException(400, "No project folder open")
    path_str = req.get('path')
    if not path_str:
        raise HTTPException(400, "Missing 'path' in request body")
    from pathlib import Path
    src_path = Path(path_str)
    if not src_path.is_file():
        raise HTTPException(404, f"File not found: {path_str}")
    dest = save_clip(src_path)
    return {"name": dest.name}


@router.get("/projects/clips/{filename}")
def get_clip(filename: str) -> FileResponse:
    path = project_dir() / "clips" / filename
    if not path.exists():
        raise HTTPException(404, "Clip not found")
    return FileResponse(path)


# ---------------------------------------------------------------------------
# Derived renders — artifacts rendered from project media (composite.mp4,
# tracks/track-<n>.mp4 + pieces/, composite/<chunk>.mp4, audio.m4a), kept in
# renders/ so they never mix with the raw clips/ folder. Fixed-name files carry
# a .key sidecar recording the content key they were rendered from; pieces and
# chunks are content-addressed by their own keys.
# ---------------------------------------------------------------------------
@router.get("/projects/renders/{filename}")
def get_render(filename: str) -> FileResponse:
    path = project_dir() / "renders" / filename
    if not path.exists():
        raise HTTPException(404, "Render not found")
    return FileResponse(path)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------
@router.post("/projects/segments/{segment_id}/render")
def render_segment(segment_id: str) -> dict:
    plan = load_plan()
    segment = plan.find(segment_id)
    if not segment:
        raise HTTPException(404, f"No segment {segment_id} in the open project")

    segment.status = "queued"
    save_plan(plan)
    render_queue.enqueue(segment_id)
    return {"status": "queued", "segment_id": segment_id}


@router.get("/projects/segments/{segment_id}/status")
def segment_status(segment_id: str) -> Segment:
    plan = load_plan()
    segment = plan.find(segment_id)
    if not segment:
        raise HTTPException(404, f"No segment {segment_id} in the open project")
    return segment


@router.post("/projects/concat")
def concat_project() -> dict:
    plan = load_plan()
    missing = [s.id for t in plan.tracks for s in t.segments if s.status != "done"]
    if missing:
        raise HTTPException(400, f"Segments not yet rendered: {missing}")
    if not any(t.segments for t in plan.video_tracks):
        # An audio-only project has no picture to mux onto.
        raise HTTPException(400, "The video tracks have no segments")
    final_path = concat_segments(plan)
    return {"output_path": str(final_path)}


@router.get("/health")
def health() -> dict:
    return {"status": "ok"}
