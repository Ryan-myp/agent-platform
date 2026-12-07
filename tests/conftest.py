from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def isolated_working_directory(tmp_path, monkeypatch):
    """Keep test-generated files out of the repository root.

    Some ffmpeg test doubles treat the last CLI token as an output path. Real
    ffmpeg legitimately uses "-" for stdout/null output, which previously made
    those doubles create a file literally named "-" in the project root.
    """
    monkeypatch.chdir(tmp_path)
    return tmp_path
