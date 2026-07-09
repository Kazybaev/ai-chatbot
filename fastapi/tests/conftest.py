import os
import sys
from pathlib import Path

import pytest

# Make project root importable when pytest runs from fastapi/.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("DIFY_BASE_URL", "http://dify.test/v1")
    monkeypatch.setenv("DIFY_API_KEY", "test-key")
    monkeypatch.setenv("CHATWOOT_BASE_URL", "http://chatwoot.test")
    monkeypatch.setenv("CHATWOOT_ACCOUNT_ID", "1")
    monkeypatch.setenv("CHATWOOT_API_TOKEN", "test-token")
    monkeypatch.setenv("BOT_HMAC_TOKEN", "test-hmac-secret")
    # Tests target the auth-on path; the default is off to match Chatwoot reality.
    monkeypatch.setenv("REQUIRE_BOT_AUTH", "true")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "state.sqlite"))
    # start == end disables the off-hours window for tests.
    monkeypatch.setenv("OFF_HOURS_START", "00:00")
    monkeypatch.setenv("OFF_HOURS_END", "00:00")
    # Tiny debounce window so tests don't sleep for seconds; helpers wait ~200ms.
    monkeypatch.setenv("DEBOUNCE_MS", "50")
    # Reset cached settings between tests.
    from config import get_settings
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
