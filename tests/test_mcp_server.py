"""MCP tools for the Keyframe timeline — the same editing operations as the
REST API, exposed to AI clients (OpenClaw, Claude Desktop, ...).

The @mcp.tool() decorator returns the original function, so most tests call
the tools directly against a temp project folder. One end-to-end test serves
the mounted streamable-HTTP app under uvicorn and talks real MCP to it, which
exercises the lifespan wiring (the session manager's task group) too."""

import asyncio
import json
import socket
import threading
from pathlib import Path

import pytest

from backend import storage
from backend.beats import _audio_strip_key, _CACHE_VERSION
from backend.mcp_server import (delete_segment, duplicate_segment, fill_track,
                                get_beats, get_project_state, insert_segment,
                                mount_mcp, update_segment)
from backend.models import Segment, Track


@pytest.fixture()
def project(tmp_path):
    """A fresh temp project folder as the open project."""
    storage.set_active_folder(str(tmp_path), persist=False)
    return tmp_path


def _add_audio_clip(name="song.mp3", duration_s=10.0):
    """A fake rendered audio clip plus a done segment on an audio track —
    enough for audio_items_from_plan / the beat cache to see it."""
    clip = storage.project_dir() / "clips" / name
    clip.write_bytes(b"fake-audio")
    plan = storage.load_plan()
    plan.tracks.append(Track(kind="audio", segments=[
        Segment(duration_frames=int(duration_s * 24), status="done",
                output_path=str(clip))]))
    storage.save_plan(plan)


def _write_beat_cache(beats, bpm=120.0):
    """Write renders/beats.json (+ sidecar key) as if the analysis had run."""
    from backend.beats import audio_items_from_plan
    items = audio_items_from_plan(storage.load_plan())
    base = storage.project_dir()
    result = {"bpm": bpm, "beats": beats, "energy": None, "structure": None}
    (base / "renders" / "beats.json").write_text(
        json.dumps({"v": _CACHE_VERSION, "result": result}))
    (base / "renders" / "beats.key").write_text(_audio_strip_key(items))


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------
def test_get_project_state(project):
    state = get_project_state()
    assert state["path"] == str(project)
    assert len(state["plan"]["tracks"]) >= 1


def test_get_project_state_no_folder(monkeypatch):
    monkeypatch.setattr(storage, "active_folder", lambda: None)
    assert get_project_state() == {"path": None, "plan": None}


def test_get_beats_returns_cached_analysis(project):
    _add_audio_clip()
    _write_beat_cache([i * 0.5 for i in range(1, 41)])
    out = get_beats()
    assert out["result"]["bpm"] == 120.0
    assert len(out["result"]["beats"]) == 40


def test_get_beats_analyze_without_audio_raises(project):
    with pytest.raises(RuntimeError, match="no rendered audio"):
        get_beats(analyze=True)


# ---------------------------------------------------------------------------
# Edits
# ---------------------------------------------------------------------------
def test_insert_segment_with_clip_one_call(project, tmp_path):
    src = tmp_path / "clip.mp4"
    src.write_bytes(b"fake-video")
    seg = insert_segment(0, clip=str(src))
    assert seg["status"] == "done"
    assert (storage.project_dir() / "clips" / Path(seg["output_path"]).name).exists()
    # Persisted to timeline.json.
    plan = storage.load_plan()
    assert plan.find(seg["id"]) is not None


def test_insert_segment_missing_clip_raises(project):
    with pytest.raises(RuntimeError, match="not found"):
        insert_segment(0, clip="/nonexistent/file.mp4")


def test_insert_segment_snaps_to_cached_beats(project):
    _add_audio_clip()
    _write_beat_cache([i * 0.5 for i in range(1, 41)])  # 120 BPM grid
    plan = storage.load_plan()
    plan.snap_to_beats = True
    storage.save_plan(plan)
    seg = insert_segment(0)
    assert abs(seg["duration_seconds"] - 2.0) < 0.05  # 4 beats at 120 BPM


def test_insert_segment_explicit_duration_wins(project):
    _add_audio_clip()
    _write_beat_cache([i * 0.5 for i in range(1, 41)])
    plan = storage.load_plan()
    plan.snap_to_beats = True
    storage.save_plan(plan)
    seg = insert_segment(0, duration=3.7)
    assert seg["duration_frames"] == round(3.7 * 24)


def test_insert_segment_duration_beats(project):
    """duration_beats converts with the beat analysis: 8 beats at 120 BPM (grid
    from t=0) is a 4 s segment ending on the detected beat."""
    _add_audio_clip()
    _write_beat_cache([i * 0.5 for i in range(0, 41)])
    seg = insert_segment(0, duration_beats=8)
    assert abs(seg["duration_seconds"] - 4.0) < 0.05


def test_insert_segment_duration_beats_wins_over_seconds(project):
    _add_audio_clip()
    _write_beat_cache([i * 0.5 for i in range(0, 41)])
    seg = insert_segment(0, duration=3.0, duration_beats=8)
    assert abs(seg["duration_seconds"] - 4.0) < 0.05


def test_insert_segment_duration_beats_without_analysis_raises(project):
    with pytest.raises(RuntimeError, match="beat analysis"):
        insert_segment(0, duration_beats=4)


def test_fill_track_appends_and_trims(project):
    insert_segment(0, duration=3.0)
    out = fill_track(0, target_end=10.0)
    assert out["count"] == 2  # 5 s + trimmed 2 s
    assert abs(out["track_duration"] - 10.0) < 0.05


def test_update_segment_fields(project):
    seg = insert_segment(0, duration=3.0)
    updated = update_segment(seg["id"], duration=2.5, prompt="drone shot",
                             mirror=True)
    assert updated["duration_frames"] == 60
    assert updated["prompt"] == "drone shot"
    assert updated["mirror"] is True


def test_update_segment_duration_beats(project):
    """Resizing by beats: a segment starting at t=0 resized to 4 beats on the
    120 BPM grid ends on the beat at 2.0 s."""
    _add_audio_clip()
    _write_beat_cache([i * 0.5 for i in range(0, 41)])
    seg = insert_segment(0, duration=3.0)
    updated = update_segment(seg["id"], duration_beats=4)
    assert abs(updated["duration_seconds"] - 2.0) < 0.05


def test_update_segment_duration_beats_without_analysis_raises(project):
    seg = insert_segment(0, duration=3.0)
    with pytest.raises(RuntimeError, match="beat analysis"):
        update_segment(seg["id"], duration_beats=4)


def test_update_segment_assigns_clip_by_name(project):
    src = project / "clips" / "stored.mp4"
    src.parent.mkdir(exist_ok=True)
    src.write_bytes(b"x")
    seg = insert_segment(0)
    updated = update_segment(seg["id"], clip="stored.mp4")
    assert updated["status"] == "done"
    # Stored content-addressed in clips/, like insert_segment's clip.
    stored = storage.project_dir() / "clips" / Path(updated["output_path"]).name
    assert stored.exists() and stored.read_bytes() == b"x"


def test_update_segment_assigns_clip_by_path(project, tmp_path):
    """Like insert_segment's clip: any filesystem path is copied into clips/."""
    src = tmp_path / "raw-take.mp4"
    src.write_bytes(b"x")
    seg = insert_segment(0)
    updated = update_segment(seg["id"], clip=str(src))
    assert updated["status"] == "done"
    stored = storage.project_dir() / "clips" / Path(updated["output_path"]).name
    assert stored.exists()


def test_delete_and_duplicate(project):
    a = insert_segment(0, duration=2.0)
    b = insert_segment(0, duration=2.0)
    assert delete_segment(a["id"]) == {"removed_index": 0}
    copy = duplicate_segment(b["id"])
    assert copy["duration_frames"] == round(2.0 * 24)
    plan = storage.load_plan()
    assert [s.id for s in plan.tracks[0].segments] == [b["id"], copy["id"]]


def test_unknown_segment_raises(project):
    with pytest.raises(RuntimeError, match="No segment"):
        delete_segment("segdeadbeef")


# ---------------------------------------------------------------------------
# End-to-end over streamable HTTP (mount + lifespan wiring)
# ---------------------------------------------------------------------------
def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_mcp_http_end_to_end(project):
    import uvicorn
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    from fastapi import FastAPI
    app = FastAPI()
    mount_mcp(app)

    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            import time
            time.sleep(0.05)
        assert server.started

        async def drive():
            async with streamable_http_client(
                    f"http://127.0.0.1:{port}/mcp") as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    names = {t.name for t in tools.tools}
                    assert {"insert_segment", "fill_track", "get_beats"} <= names

                    result = await session.call_tool(
                        "get_project_state", arguments={})
                    state = json.loads(result.content[0].text)
                    assert state["path"] == str(project)

                    src = project / "e2e.mp4"
                    src.write_bytes(b"fake-video")
                    result = await session.call_tool(
                        "insert_segment", arguments={"track_idx": 0,
                                                     "clip": str(src)})
                    seg = json.loads(result.content[0].text)
                    assert seg["status"] == "done"
                    return seg

        seg = asyncio.run(drive())
        # The edit went through the shared in-memory plan and was saved.
        assert storage.load_plan().find(seg["id"]) is not None
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_mcp_http_end_to_end_on_nicegui_app(project, monkeypatch):
    """The real deployment mounts on NiceGUI's app, which brings its own custom
    lifespan — the session manager must still start (this is what broke when
    the hooks were registered on router.on_startup instead)."""
    import time
    import uvicorn
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    import nicegui.nicegui as ng
    from nicegui import app as nicegui_app

    async def _noop():
        pass

    # Skip NiceGUI's own startup (it demands ui.run() and starts socket.io).
    monkeypatch.setattr(ng, "_startup", _noop)
    monkeypatch.setattr(ng, "_shutdown", _noop)

    mount_mcp(nicegui_app)
    port = _free_port()
    config = uvicorn.Config(nicegui_app, host="127.0.0.1", port=port,
                            log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started

        async def drive():
            async with streamable_http_client(
                    f"http://127.0.0.1:{port}/mcp") as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    result = await session.call_tool("get_project_state",
                                                     arguments={})
                    return json.loads(result.content[0].text)

        state = asyncio.run(drive())
        assert state["path"] == str(project)
    finally:
        server.should_exit = True
        thread.join(timeout=5)