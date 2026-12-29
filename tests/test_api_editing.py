"""REST API editing endpoints — the operations an AI client drives: insert,
fill, patch, delete, duplicate segments and read the beat analysis.

Each test points the app at a fresh temp project folder; the routes mutate the
shared in-memory plan (backend.storage) exactly like the UI's handlers do."""

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import storage
from backend.api import router
from backend.beats import _audio_strip_key, _CACHE_VERSION
from backend.models import RenderPlan, Segment


@pytest.fixture()
def client(tmp_path):
    storage.set_active_folder(str(tmp_path), persist=False)
    app = FastAPI()
    app.include_router(router, prefix='/api')
    return TestClient(app)


def _plan(client: TestClient) -> RenderPlan:
    return RenderPlan.model_validate_json(
        (storage.project_dir() / "timeline.json").read_text())


def _add_audio_clip(tmp_path, name="song.mp3", duration_s=10.0):
    """A fake rendered audio clip in clips/ plus a done segment on the audio
    track pointing at it — enough for audio_items_from_plan to see it."""
    clip = storage.project_dir() / "clips" / name
    clip.write_bytes(b"fake-audio")
    plan = storage.load_plan()
    from backend.models import Track
    plan.tracks.append(Track(kind="audio", segments=[
        Segment(duration_frames=int(duration_s * 24), status="done",
                output_path=str(clip))]))
    storage.save_plan(plan)
    return clip, duration_s


def _write_beat_cache(beats, bpm=120.0):
    """Write renders/beats.json (+ sidecar key) as if the analysis had run."""
    plan = storage.load_plan()
    from backend.beats import audio_items_from_plan
    items = audio_items_from_plan(plan)
    base = storage.project_dir()
    result = {"bpm": bpm, "beats": beats, "energy": None, "structure": None}
    (base / "renders" / "beats.json").write_text(
        json.dumps({"v": _CACHE_VERSION, "result": result}))
    (base / "renders" / "beats.key").write_text(_audio_strip_key(items))
    return result


# ---------------------------------------------------------------------------
# Insert
# ---------------------------------------------------------------------------
def test_insert_appends_default_duration(client):
    r = client.post("/api/projects/tracks/0/segments", json={})
    assert r.status_code == 200
    seg = r.json()["segment"]
    assert seg["duration_frames"] == 120  # 5 s at the default 24 fps
    plan = _plan(client)
    assert len(plan.tracks[0].segments) == 1


def test_insert_before_id_places_segment(client):
    first = client.post("/api/projects/tracks/0/segments",
                        json={"duration": 3.0}).json()["segment"]
    second = client.post("/api/projects/tracks/0/segments",
                         json={"duration": 4.0}).json()["segment"]
    r = client.post("/api/projects/tracks/0/segments",
                    json={"before_id": second["id"], "duration": 2.0})
    inserted = r.json()["segment"]
    plan = _plan(client)
    ids = [s.id for s in plan.tracks[0].segments]
    assert ids == [first["id"], inserted["id"], second["id"]]


def test_insert_unknown_before_id_404(client):
    r = client.post("/api/projects/tracks/0/segments", json={"before_id": "segdeadbeef"})
    assert r.status_code == 404


def test_insert_out_of_range_track_404(client):
    assert client.post("/api/projects/tracks/7/segments", json={}).status_code == 404


def test_insert_with_clip_one_call(client, tmp_path):
    """Insert a segment and assign its clip in one request — the file is stored
    content-addressed and wired up without a second PATCH."""
    # Create a fake video file to upload.
    src = tmp_path / "test-clip.mp4"
    src.write_bytes(b"fake-video-content")

    r = client.post("/api/projects/tracks/0/segments",
                    json={"clip": str(src)})
    assert r.status_code == 200
    seg = r.json()["segment"]
    assert seg["status"] == "done"
    assert seg["output_path"] is not None
    # The clip was stored content-addressed in clips/.
    clip_name = Path(seg["output_path"]).name
    assert (storage.project_dir() / "clips" / clip_name).exists()


def test_insert_with_clip_missing_file_404(client):
    r = client.post("/api/projects/tracks/0/segments",
                    json={"clip": "/nonexistent/file.mp4"})
    assert r.status_code == 404
    assert "not found" in r.json()["detail"].lower()


def test_insert_snaps_to_beats_when_enabled(client, tmp_path):
    _add_audio_clip(tmp_path)
    beats = [i * 0.5 for i in range(1, 41)]  # 120 BPM grid from t=0.5s
    _write_beat_cache(beats)
    plan = storage.load_plan()
    plan.snap_to_beats = True
    storage.save_plan(plan)

    r = client.post("/api/projects/tracks/0/segments", json={})
    seg = r.json()["segment"]
    # Starts at t=0, spans 4 beats (2 s) ending on the beat at 2.0s.
    assert abs(seg["duration_seconds"] - 2.0) < 1e-6


def test_insert_explicit_duration_wins_over_snap(client, tmp_path):
    _add_audio_clip(tmp_path)
    _write_beat_cache([i * 0.5 for i in range(1, 41)])
    plan = storage.load_plan()
    plan.snap_to_beats = True
    storage.save_plan(plan)

    r = client.post("/api/projects/tracks/0/segments", json={"duration": 3.7})
    assert r.json()["segment"]["duration_frames"] == round(3.7 * 24)


def test_insert_duration_beats(client, tmp_path):
    """duration_beats converts with the beat analysis: 8 beats at 120 BPM (grid
    from t=0) is a 4 s segment ending on the detected beat."""
    _add_audio_clip(tmp_path)
    _write_beat_cache([i * 0.5 for i in range(0, 41)])

    r = client.post("/api/projects/tracks/0/segments", json={"duration_beats": 8})
    assert r.status_code == 200
    seg = r.json()["segment"]
    assert abs(seg["duration_seconds"] - 4.0) < 1e-6


def test_insert_duration_beats_wins_over_duration(client, tmp_path):
    _add_audio_clip(tmp_path)
    _write_beat_cache([i * 0.5 for i in range(0, 41)])

    r = client.post("/api/projects/tracks/0/segments",
                    json={"duration": 3.0, "duration_beats": 8})
    assert abs(r.json()["segment"]["duration_seconds"] - 4.0) < 1e-6


def test_insert_duration_beats_without_analysis_400(client):
    r = client.post("/api/projects/tracks/0/segments", json={"duration_beats": 4})
    assert r.status_code == 400
    assert "beat analysis" in r.json()["detail"]


# ---------------------------------------------------------------------------
# Fill
# ---------------------------------------------------------------------------
def test_fill_appends_until_target(client):
    client.post("/api/projects/tracks/0/segments", json={"duration": 2.0})
    r = client.post("/api/projects/tracks/0/fill", json={"target_end": 12.0})
    body = r.json()
    assert body["count"] == 2  # two 5 s segments fill the remaining 10 s
    plan = _plan(client)
    assert abs(plan.tracks[0].duration - 12.0) < 0.05


def test_fill_trims_last_segment_to_target(client):
    client.post("/api/projects/tracks/0/segments", json={"duration": 3.0})
    r = client.post("/api/projects/tracks/0/fill", json={"target_end": 10.0})
    assert r.json()["count"] == 2  # 5 s + trimmed 2 s
    plan = _plan(client)
    assert abs(plan.tracks[0].duration - 10.0) < 0.05


def test_fill_noop_when_already_long_enough(client):
    client.post("/api/projects/tracks/0/segments", json={"duration": 8.0})
    r = client.post("/api/projects/tracks/0/fill", json={"target_end": 5.0})
    assert r.json()["count"] == 0


def test_fill_uses_beat_spans_when_snapping(client, tmp_path):
    _add_audio_clip(tmp_path)
    beats = [i * 0.5 for i in range(1, 81)]  # 40 s of 120 BPM grid
    _write_beat_cache(beats)
    r = client.post("/api/projects/tracks/0/fill",
                    json={"target_end": 9.0, "snap_to_beats": True})
    # Four 4-beat (2 s) segments fill 8 s; the last is trimmed to land on 9 s.
    assert r.json()["count"] == 5
    plan = _plan(client)
    assert abs(plan.tracks[0].duration - 9.0) < 0.05


# ---------------------------------------------------------------------------
# Patch / delete / duplicate
# ---------------------------------------------------------------------------
def test_patch_duration_prompt_mirror(client):
    seg = client.post("/api/projects/tracks/0/segments", json={}).json()["segment"]
    r = client.patch(f"/api/projects/segments/{seg['id']}",
                     json={"duration": 2.5, "prompt": "a drone shot", "mirror": True})
    updated = r.json()["segment"]
    assert updated["duration_frames"] == 60
    assert updated["prompt"] == "a drone shot"
    assert updated["mirror"] is True
    # Persisted too.
    assert _plan(client).find(seg["id"]).prompt == "a drone shot"


def test_patch_duration_beats(client, tmp_path):
    """Resizing by beats: a segment starting at t=0 resized to 4 beats on the
    120 BPM grid ends on the beat at 2.0 s."""
    _add_audio_clip(tmp_path)
    _write_beat_cache([i * 0.5 for i in range(0, 41)])
    seg = client.post("/api/projects/tracks/0/segments",
                      json={"duration": 3.0}).json()["segment"]
    r = client.patch(f"/api/projects/segments/{seg['id']}",
                     json={"duration_beats": 4})
    assert r.status_code == 200
    updated = r.json()["segment"]
    assert abs(updated["duration_seconds"] - 2.0) < 1e-6


def test_patch_duration_beats_without_analysis_400(client):
    seg = client.post("/api/projects/tracks/0/segments", json={}).json()["segment"]
    r = client.patch(f"/api/projects/segments/{seg['id']}",
                     json={"duration_beats": 4})
    assert r.status_code == 400
    assert "beat analysis" in r.json()["detail"]


def test_patch_clip_by_path_copies_into_clips(client, tmp_path):
    """PATCH's clip accepts any filesystem path (not just clips/ filenames) and
    stores it content-addressed, like the insert endpoint."""
    src = tmp_path / "raw-take.mp4"
    src.write_bytes(b"fake-video-content")
    seg = client.post("/api/projects/tracks/0/segments", json={}).json()["segment"]
    r = client.patch(f"/api/projects/segments/{seg['id']}", json={"clip": str(src)})
    assert r.status_code == 200
    updated = r.json()["segment"]
    assert updated["status"] == "done"
    clip_name = Path(updated["output_path"]).name
    assert (storage.project_dir() / "clips" / clip_name).exists()


def test_patch_clip_missing_404(client):
    seg = client.post("/api/projects/tracks/0/segments", json={}).json()["segment"]
    r = client.patch(f"/api/projects/segments/{seg['id']}",
                     json={"clip": "/nonexistent/file.mp4"})
    assert r.status_code == 404


def test_patch_unknown_segment_404(client):
    assert client.patch("/api/projects/segments/segdeadbeef",
                        json={"duration": 1.0}).status_code == 404


def test_delete_segment(client):
    a = client.post("/api/projects/tracks/0/segments", json={}).json()["segment"]
    b = client.post("/api/projects/tracks/0/segments", json={}).json()["segment"]
    r = client.delete(f"/api/projects/segments/{a['id']}")
    assert r.json()["removed_index"] == 0
    plan = _plan(client)
    assert [s.id for s in plan.tracks[0].segments] == [b["id"]]


def test_delete_unknown_segment_404(client):
    assert client.delete("/api/projects/segments/segdeadbeef").status_code == 404


def test_duplicate_segment(client):
    seg = client.post("/api/projects/tracks/0/segments",
                      json={"duration": 3.0}).json()["segment"]
    r = client.post(f"/api/projects/segments/{seg['id']}/duplicate")
    copy = r.json()["segment"]
    assert copy["id"] != seg["id"]
    plan = _plan(client)
    ids = [s.id for s in plan.tracks[0].segments]
    assert ids == [seg["id"], copy["id"]]


# ---------------------------------------------------------------------------
# Beats endpoint
# ---------------------------------------------------------------------------
def test_beats_returns_cached_result(client, tmp_path):
    _add_audio_clip(tmp_path)
    cached = _write_beat_cache([0.5, 1.0, 1.5])
    r = client.get("/api/projects/beats")
    assert r.status_code == 200
    body = r.json()
    assert body["result"]["beats"] == cached["beats"]
    assert body["onset"] is None


def test_beats_null_without_analysis(client, tmp_path):
    _add_audio_clip(tmp_path)
    assert client.get("/api/projects/beats").json()["result"] is None


def test_beats_analyze_requires_audio(client):
    r = client.post("/api/projects/tracks/0/segments", json={})  # video only
    assert r.status_code == 200
    assert client.get("/api/projects/beats", params={"analyze": "true"}).status_code == 400


# ---------------------------------------------------------------------------
# No project open
# ---------------------------------------------------------------------------
def test_editing_without_project_400(tmp_path):
    storage._active_folder = None
    app = FastAPI()
    app.include_router(router, prefix='/api')
    c = TestClient(app)
    assert c.post("/api/projects/tracks/0/segments", json={}).status_code == 400
    assert c.get("/api/projects/beats").status_code == 400