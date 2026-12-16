"""Conftest"""

import dataclasses
import importlib.util
import sys
import types
from pathlib import Path

import pytest

# Add the project root and src to Python path (scrapers.config lives under src)
project_root = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(project_root))
sys.path.insert(0, str(project_root / "src"))

from tests.accounts import ACCOUNT  # noqa: E402, I001


# Signing secret for workspace tokens in tests. The real one comes from .env.
AUTH_SECRET = "test-signing-secret"


@pytest.fixture
def auth_env(monkeypatch):
    """Configure authentication so refusals are about the token, not the setup."""
    monkeypatch.setenv("MONGODB_URI", "mongodb://localhost:27017/test")
    monkeypatch.setenv("V2_AUTH_SECRET", AUTH_SECRET)
    return AUTH_SECRET


@pytest.fixture
def access_token(auth_env):
    """Mint a workspace token, overriding any claim the test cares about."""
    from datetime import datetime, timedelta, timezone

    import jwt

    from apps.api.core import settings

    def mint(expires_in_hours: float = 1.0, **claims) -> str:
        now = datetime.now(timezone.utc)
        return jwt.encode(
            {
                "sub": ACCOUNT["id"],
                "email": ACCOUNT["email"],
                "name": ACCOUNT["name"],
                "role": settings.DEFAULT_USER_ROLE,
                "iat": now,
                "exp": now + timedelta(hours=expires_in_hours),
                **claims,
            },
            auth_env,
            algorithm=settings.JWT_ALGORITHM,
        )

    return mint


@pytest.fixture
def api_client():
    """An anonymous caller, like a visitor searching for a medicine."""
    from fastapi.testclient import TestClient

    from apps.api.app import app

    return TestClient(app)


@pytest.fixture
def workspace_client(api_client, access_token):
    """A signed-in researcher."""
    from apps.api.core import settings

    api_client.headers["Authorization"] = f"{settings.AUTH_SCHEME} {access_token()}"
    return api_client


def _load_module(module_name: str, path: Path):
    spec = importlib.util.spec_from_file_location(module_name, str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load module {module_name} from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="session")
def utils_mod():
    """
    Load src.scrapers.utils from file so tests can import even if your local
    package layout differs (as long as file exists at src/scrapers/utils.py).
    """
    path = Path("src/scrapers/utils.py")
    if not path.exists():
        # fallback for your uploaded filenames / alternate layout
        path = Path("utils.py")
    return _load_module("src.scrapers.utils", path)


@pytest.fixture(scope="session")
def nafdac_mod(utils_mod):
    """
    Load src.scrapers.nafdac with lightweight stubs for src.models and BaseScraper
    so we can test parsing methods without needing the full app wiring.
    """
    # Stub src as a package for the isolated model import.
    if "src" not in sys.modules:
        src = types.ModuleType("src")
        src.__path__ = [str(project_root / "src")]
        sys.modules["src"] = src

    models_mod = types.ModuleType("src.models")

    @dataclasses.dataclass
    class DrugAlert:
        title: str = ""

    models_mod.DrugAlert = DrugAlert
    sys.modules["src.models"] = models_mod

    # Ensure src.scrapers package exists
    scrapers_pkg = types.ModuleType("src.scrapers")
    scrapers_pkg.__path__ = []
    sys.modules["src.scrapers"] = scrapers_pkg

    # Stub BaseScraper (only needed for class inheritance)
    base_mod = types.ModuleType("src.scrapers.base")

    class BaseScraper:
        pass

    base_mod.BaseScraper = BaseScraper
    sys.modules["src.scrapers.base"] = base_mod

    path = Path("src/scrapers/nafdac.py")
    if not path.exists():
        path = Path("nafdac.py")

    return _load_module("src.scrapers.nafdac", path)


def _make_read_json_mock(monkeypatch, drugs: list):
    """Mock read_json for oncology drugs; used by scrapers that need BaseScraper."""
    from src.scrapers.utils import read_json as _real_read_json

    def _mock(path: str):
        if "nci_oncology" in path:
            return drugs
        return _real_read_json(path)

    import src.scrapers.base as base_mod

    monkeypatch.setattr(base_mod, "read_json", _mock)


@pytest.fixture
def fdausa_scraper(monkeypatch):
    """Create FDAUSAScraper with mocked oncology drugs."""
    from datetime import datetime, timezone

    _make_read_json_mock(monkeypatch, ["herceptin", "trastuzumab", "tacrolimus"])
    from src.scrapers.fdausa import FDAUSAScraper

    return FDAUSAScraper(start_date=datetime(2024, 1, 1, tzinfo=timezone.utc))


@pytest.fixture
def healthcanada_scraper(monkeypatch):
    """Create HealthCanadaScraper with mocked oncology drugs."""
    from datetime import datetime, timezone

    _make_read_json_mock(monkeypatch, ["herceptin", "trastuzumab", "tacrolimus"])
    from src.scrapers.healthcanada import HealthCanadaScraper

    return HealthCanadaScraper(start_date=datetime(2024, 1, 1, tzinfo=timezone.utc))


@pytest.fixture
def fdaghana_scraper(monkeypatch):
    """Create FDAGhanaScraper with mocked oncology drugs."""
    from datetime import datetime, timezone

    _make_read_json_mock(monkeypatch, ["herceptin", "trastuzumab", "tacrolimus"])
    from src.scrapers.fdaghana import FDAGhanaScraper

    return FDAGhanaScraper(start_date=datetime(2024, 1, 1, tzinfo=timezone.utc))


@pytest.fixture()
def nafdac_scraper(nafdac_mod):
    """
    Create a scraper instance without calling BaseScraper.__init__ (if any).
    We only need cfg + parsing methods.
    """
    Scraper = nafdac_mod.NafDacScraper
    scraper = Scraper.__new__(Scraper)

    scraper.cfg = {
        "detail_page": {
            "title_selector": "h1.entry-title",
            "body_selector": "div.entry-content",
            "publish_date_selector": "time.entry-date",
        },
        "filters": {
            "oncology_keywords": [
                "oncology",
                "oncology",
                "tumour",
                "chemotherapy",
                "immunotherapy",
            ]
        },
    }
    return scraper


@pytest.fixture
def mongo_db(monkeypatch):
    """Isolate catalogue tests in an explicitly configured local database."""
    import os
    from urllib.parse import urlsplit
    from uuid import uuid4

    from apps.api.db import mongo

    uri = os.environ.get("EDM_TEST_MONGO_URI")
    if not uri:
        pytest.skip("Set EDM_TEST_MONGO_URI to a disposable localhost Mongo server.")
    if urlsplit(uri).hostname not in {"127.0.0.1", "localhost", "::1"}:
        pytest.fail("The catalogue integration tests require a localhost Mongo server.")
    monkeypatch.setenv("MONGODB_URI", uri)
    name = "edm_catalogue_test_" + uuid4().hex
    monkeypatch.setenv("MONGODB_DATABASE", name)
    client = mongo.client()
    try:
        yield client[name]
    finally:
        client.drop_database(name)


@pytest.fixture
def seeded_catalogue(mongo_db):
    from integrations.atlas.export_snapshot import export_snapshot

    return export_snapshot()
