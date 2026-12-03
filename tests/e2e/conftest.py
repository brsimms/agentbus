import os

import pytest


@pytest.fixture(scope="module")
def browser():
    """The installed Google Chrome, through Playwright (no browser download). Without it the test
    is skipped, unless REQUIRE_BROWSER is set, where a skip would hide lost coverage."""
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch(channel="chrome")
        except Exception as e:
            if os.environ.get("REQUIRE_BROWSER"):
                raise
            pytest.skip(f"Chrome not available for Playwright: {e}")
        yield b
        b.close()
