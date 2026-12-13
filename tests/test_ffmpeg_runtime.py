import io

import pytest

from automadin import runtime, runtime_components


def test_corrupt_ffmpeg_repair_keeps_existing_decoder(tmp_path, monkeypatch):
    target = runtime.managed_ffmpeg_path(tmp_path)
    target.parent.mkdir(parents=True)
    target.write_bytes(b"existing")
    response = io.BytesIO(b"corrupt")
    response.headers = {}
    monkeypatch.setattr(runtime_components.urllib.request, "urlopen", lambda *a, **k: response)
    with pytest.raises(RuntimeError, match="checksum"):
        runtime_components.install_ffmpeg(tmp_path, progress=lambda *_: None)
    assert target.read_bytes() == b"existing"
    assert runtime.resolve_ffmpeg(tmp_path) == str(target)
