from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock
import pytest
from src.domain.layout import FloorMapLayout
from src.domain.climate import calculate_discomfort_index
from src.adapters.echonet.client import EchonetClient
from src.adapters.switchbot.client import SwitchBotClient
from src.core.aggregator import ClimateAggregator


@pytest.fixture
def aggregator():
    layout = FloorMapLayout.model_validate_json((Path(__file__).parents[1] / "data/layout.example.json").read_text(encoding="utf-8"))
    return ClimateAggregator(layout, EchonetClient(mock_mode=True), SwitchBotClient(mock_mode=True))


async def test_example_snapshot(aggregator):
    result = await aggregator.collect_snapshot()
    assert len(result.sensors) == 3
    assert (result.temp_min, result.temp_max) == (24, 27)
    assert result.vertical_temp_diff == 2.5
    assert result.human_zone_temp == 24.5
    assert result.human_zone_humidity == 55
    assert result.human_zone_di == calculate_discomfort_index(24.5, 55)
    assert result.sensors[-1].is_human_point
    assert result.sensors[0].height_meters == 2.3
    assert result.outdoor_temperature == 30


async def test_failure_cache_and_expiry(aggregator, caplog):
    await aggregator.collect_snapshot()
    aggregator.switchbot_client.get_meter_status = Mock(side_effect=TimeoutError("offline"))
    assert len((await aggregator.collect_snapshot()).sensors) == 3
    cached = aggregator._cache["switchbot_meter_sofa"]
    aggregator._cache["switchbot_meter_sofa"] = (*cached[:4], datetime.now(timezone.utc) - timedelta(minutes=16))
    result = await aggregator.collect_snapshot()
    assert len(result.sensors) == 2
    assert result.human_zone_temp == 25.5
    assert "offline" in caplog.text


async def test_stale_input_excluded(aggregator):
    aggregator.switchbot_client.get_meter_status = Mock(return_value={"temperature": 99, "humidity": 55,
        "timestamp": datetime.now(timezone.utc) - timedelta(minutes=15)})
    assert len((await aggregator.collect_snapshot()).sensors) == 2


async def test_no_aircon_state(aggregator):
    # エアコンがオフラインでもフォールバックとして stale=True の AirconState が生成され、スナップショットが取得できること
    aggregator.echonet_client.get_aircon_state = Mock(side_effect=TimeoutError())
    snapshot = await aggregator.collect_snapshot()
    assert snapshot.aircon is not None
    assert snapshot.aircon.stale is True
    assert snapshot.aircon.is_on is False
    assert len(snapshot.sensors) == 2  # SwitchBot 2台のセンサーは正常に取得できること


async def test_no_aircon_configured(aggregator):
    # レイアウトにエアコンが1台も定義されていない場合は RuntimeError
    aggregator.layout.devices = [d for d in aggregator.layout.devices if d.type != "sharp_aircon"]
    with pytest.raises(RuntimeError, match="No aircon configured in layout"):
        await aggregator.collect_snapshot()


async def test_solar_metadata(aggregator):
    meter = aggregator.layout.devices[-1]
    meter.x, meter.y = 6, 2
    result = await aggregator.collect_snapshot()
    assert result.sensors[-1].is_solar_point


async def test_no_humidity(aggregator):
    aggregator.switchbot_client.get_meter_status = Mock(side_effect=TimeoutError())
    aggregator.echonet_client.get_air_purifier_state = Mock(side_effect=TimeoutError())
    with pytest.raises(RuntimeError, match="humidity"):
        await aggregator.collect_snapshot()


async def test_invalid_measurement_excluded(aggregator):
    aggregator.switchbot_client.get_meter_status = Mock(return_value={"temperature": float("nan"), "humidity": 55})
    assert len((await aggregator.collect_snapshot()).sensors) == 2


async def test_multiple_human_sensors(aggregator):
    aggregator.layout.devices[1].is_primary_human_point = True
    result = await aggregator.collect_snapshot()
    assert result.human_zone_temp == 24.25
    assert result.human_zone_di == calculate_discomfort_index(24.25, 55)
