from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from requests import Timeout

from apps.api.routers.product import router
from apps.api.services import countries, product


def test_open_country_catalog_excludes_aggregates_and_is_cached():
    upstream = Mock()
    upstream.json.return_value = [{"pages": 1}, [
        {"iso2Code": "RW", "name": "Rwanda", "region": {"id": "SSF"}},
        {"iso2Code": "BR", "name": "Brazil", "region": {"id": "LCN"}},
        {"iso2Code": "1W", "name": "World", "region": {"id": "NA"}},
    ]]
    countries._catalog.cache_clear()
    app = FastAPI()
    app.include_router(router)

    try:
        with TestClient(app) as client, patch.object(countries.requests, "get", return_value=upstream) as get:
            first = client.get("/api/countries")
            second = client.get("/api/countries")
            assert first.json() == second.json() == {
                "countries": [{"code": "BR", "name": "Brazil"}, {"code": "RW", "name": "Rwanda"}],
            }
            assert "max-age=3600" in first.headers["cache-control"]
            get.assert_called_once()
        with patch.object(countries.requests, "get", side_effect=Timeout):
            assert countries._catalog(-1) == ()
    finally:
        countries._catalog.cache_clear()


def test_regulator_resources_use_iso_codes_separately_from_catalog():
    markets = {market["name"]: market["code"] for market in product.market_resources()["markets"]}
    assert markets["Rwanda"] == "RW"
    assert markets["United Kingdom"] == "GB"
    assert "Brazil" not in markets
