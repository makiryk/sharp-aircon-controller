import pytest

from src.adapters.weather import client as weather_client


@pytest.fixture(autouse=True)
def isolated_weather_cache():
    """The weather cache and today's high are module-level; keep tests independent of each other."""
    weather_client.clear_cache()
    yield
    weather_client.clear_cache()
