"""The ASGI module also constructs a default app at import time."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    folder = TemporaryDirectory(prefix="c-pytest-")
    env = pytest.MonkeyPatch()
    env.setenv("MOCK_DB", str(Path(folder.name) / "import.sqlite"))
    config.add_cleanup(folder.cleanup)
    config.add_cleanup(env.undo)
