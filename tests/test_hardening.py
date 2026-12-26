"""Regression tests for the deep-review hardening fixes."""

import logging
import socket

import pytest
import requests
from prometheus_client import REGISTRY

from weather_service import openweathermap
from weather_service import weathergov
from tests.conftest import FakeResponse, FakeSource

SECRET = "super-secret-owm-key"
GATE = {"X-Api-Key": "testkey"}


def _forecast_count(code):
    return (
        REGISTRY.get_sample_value(
            "weatherService_forecast_response_total",
            {"code": str(code), "host": socket.gethostname().lower()},
        )
        or 0
    )


class TestUpstreamTimeout:
    def test_openweathermap_passes_timeout(self, monkeypatch):
        seen = {}

        def fake_get(url, params=None, **kwargs):
            seen.update(kwargs)
            return FakeResponse(404, {})

        monkeypatch.setattr(openweathermap.requests, "get", fake_get)
        openweathermap.OpenWeatherMap().get_forecast("1", "2", {"apikey": SECRET})
        assert seen["timeout"]

    def test_weathergov_passes_timeout(self, monkeypatch):
        seen = []

        def fake_get(url, **kwargs):
            seen.append(kwargs)
            return FakeResponse(404, {})

        monkeypatch.setattr(weathergov.requests, "get", fake_get)
        weathergov.WeatherGov().get_forecast("1", "2", {})
        assert seen[0]["timeout"]


class TestAuthGateInput:
    def test_non_ascii_gate_key_is_401_not_500(self, client):
        resp = client.get("/forecast/40.71/-74.01?source=x", headers={"X-Api-Key": "é"})
        assert resp.status_code == 401


class TestKeyNotLeakedByUpstreamErrors:
    def test_connection_error_text_is_not_logged(
        self, client, server_module, monkeypatch, caplog
    ):
        server_module.sources["openweathermap"] = openweathermap.OpenWeatherMap()

        def fake_get(url, params=None, **kwargs):
            # requests puts the full URL, query string included, in the message
            raise requests.ConnectionError(
                f"Max retries with url: /onecall?appid={SECRET}"
            )

        monkeypatch.setattr(openweathermap.requests, "get", fake_get)
        client.application.config["PROPAGATE_EXCEPTIONS"] = False
        client.application.config["TESTING"] = False
        with caplog.at_level(logging.ERROR):
            resp = client.get(
                "/forecast/40.71/-74.01?source=openweathermap",
                headers={**GATE, "X-OpenWeatherMap-Key": SECRET},
            )
        client.application.config["TESTING"] = True
        assert resp.status_code == 500
        assert SECRET not in caplog.text


class TestResponseMetricCode:
    def test_unhandled_exception_is_counted_as_500(self, client, server_module):
        class Boom(FakeSource):
            def get_forecast(self, latitude, longitude, parameters):
                raise RuntimeError("boom")

        server_module.sources["boom"] = Boom()
        client.application.config["PROPAGATE_EXCEPTIONS"] = False
        client.application.config["TESTING"] = False
        before_500 = _forecast_count(500)
        before_200 = _forecast_count(200)
        resp = client.get("/forecast/40.71/-74.01?source=boom", headers=GATE)
        client.application.config["TESTING"] = True
        assert resp.status_code == 500
        assert _forecast_count(500) == before_500 + 1
        assert _forecast_count(200) == before_200

    @pytest.mark.parametrize("source,code", [("ok", 200), ("bogus", 400)])
    def test_handled_codes_unchanged(self, client, server_module, source, code):
        server_module.sources["ok"] = FakeSource()
        before = _forecast_count(code)
        resp = client.get(f"/forecast/40.71/-74.01?source={source}", headers=GATE)
        assert resp.status_code == code
        assert _forecast_count(code) == before + 1


class TestMetricHelp:
    def test_response_counter_has_help(self, client, server_module):
        server_module.sources["ok"] = FakeSource()
        client.get("/forecast/40.71/-74.01?source=ok", headers=GATE)
        families = {m.name: m for m in REGISTRY.collect()}
        assert families["weatherService_forecast_response"].documentation
