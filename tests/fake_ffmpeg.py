"""Shared fake-subprocess pieces for the render tests.

``_run_ffmpeg_to`` streams long encodes through ``subprocess.Popen`` with
ffmpeg's -progress pipe; harnesses that only replace ``subprocess.run`` need
this companion so the streaming path stays testable without real ffmpeg."""

from pathlib import Path


class FakePopen:
    """Callable stand-in for subprocess.Popen.

    Each call records the command, writes a placeholder at its output path (the
    last argv entry), and returns a context-manager process whose stdout streams
    two progress lines — half-way through a 2s window, then done — so the
    fraction parser in backend.render gets exercised."""

    def __init__(self, calls: list[list[str]]):
        self._calls = calls

    def __call__(self, cmd, **kwargs):
        self.cmd = [str(c) for c in cmd]
        self._calls.append(self.cmd)
        # Materialize file inputs (lavfi color sources excluded) so downstream
        # missing-input fallbacks don't kick in.
        for i, arg in enumerate(self.cmd[:-1]):
            if arg == '-i' and not self.cmd[i + 1].startswith('color='):
                src = Path(self.cmd[i + 1])
                src.parent.mkdir(parents=True, exist_ok=True)
                src.write_bytes(b'fake')
        out = Path(self.cmd[-1])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b'fake')
        self._lines = iter(['out_time_us=500000\n', 'progress=end\n'])
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def readline(self):
        line = next(self._lines, '')
        return line

    def wait(self, timeout=None):
        return 0