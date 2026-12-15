"""Shared pytest fixtures and helpers.

Makes `src` importable (the project has no package install) and provides a
helper to turn a fixture HTML file into a file:// URL for Playwright.
"""
from __future__ import annotations

import pathlib
import sys

import pytest

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
FIXTURES_DIR = pathlib.Path(__file__).resolve().parent / "fixtures"

# Ensure `import src.*` works regardless of where pytest is launched from.
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


@pytest.fixture(scope="session")
def fixtures_dir() -> pathlib.Path:
    return FIXTURES_DIR


@pytest.fixture(scope="session")
def fixture_url():
    """Return a function mapping a fixture filename -> its file:// URL."""
    def _url(name: str) -> str:
        path = FIXTURES_DIR / name
        if not path.exists():
            raise FileNotFoundError(path)
        return path.as_uri()
    return _url
