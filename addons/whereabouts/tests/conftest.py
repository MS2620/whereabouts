from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
import pytest_asyncio

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Point the integration adapters at deterministic fakes before backend modules load.
os.environ.setdefault("WHEREABOUTS_MATCHING_MODULE", "tests.fakes.fakematching")
os.environ.setdefault("WHEREABOUTS_HA_MODULE", "tests.fakes.fakeha")

from backend.config import Options, Settings  # noqa: E402
from backend.db import run_migrations  # noqa: E402
from backend.runtime import Runtime  # noqa: E402


@pytest.fixture()
def tmp_settings(tmp_path):
    db_path = str(tmp_path / "whereabouts.db")
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("<html>ui</html>", encoding="utf-8")
    pmtiles = tmp_path / "gb.pmtiles"
    pmtiles.write_bytes(bytes(range(256)) * 64)
    settings = Settings(
        data_dir=str(tmp_path),
        db_path=db_path,
        static_dir=str(static_dir),
        options=Options(pmtiles_path=str(pmtiles), catalog_url="", worker_url=""),
    )
    return settings


@pytest_asyncio.fixture()
async def runtime(tmp_settings):
    run_migrations(tmp_settings.db_path)
    rt = Runtime(tmp_settings)
    rt.zones = await rt.sync_zones()
    yield rt
    await rt.close()


@pytest_asyncio.fixture()
async def client(runtime):
    import httpx

    from backend.ingest_api import create_ingest_app
    from backend.ui_api import create_ui_app

    ui = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_ui_app(runtime)), base_url="http://ui"
    )
    ingest = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_ingest_app(runtime)), base_url="http://ingest"
    )
    yield {"ui": ui, "ingest": ingest, "rt": runtime}
    await ui.aclose()
    await ingest.aclose()
