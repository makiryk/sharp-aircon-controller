"""Two aircons (e.g. 192.168.100.103 / .104), each judged from the sensors in its own zone."""
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest
from src.core.write_result import WriteResult

from src.adapters.echonet.client import EchonetClient
from src.adapters.switchbot.client import SwitchBotClient
from src.core.aggregator import ClimateAggregator
from src.core.ai_engine import GeminiDecisionEngine
from src.core.interface_service import InterfaceService
from src.core.safety_guard import SafetyGuard
from src.core.scheduler import AutoAirconController
from src.domain.aircon import AirconControlCommand
from src.domain.climate import AirconState
from src.domain.layout import DeviceItem, FloorMapLayout
from tests.test_ai_engine import snapshot
from tests.test_safety_guard import decision


def layout(zone_b_meter=True):
    devices = [
        DeviceItem(id="ac_a", type="sharp_aircon", name="A", x=0, y=0, ip_address="10.9.0.3", zone="a"),
        DeviceItem(id="ac_b", type="sharp_aircon", name="B", x=5, y=0, ip_address="10.9.0.4", zone="b"),
        DeviceItem(id="meter_a", type="switchbot_meter", name="mA", x=1, y=1, zone="a", is_primary_human_point=True),
    ]
    if zone_b_meter:
        devices.append(DeviceItem(id="meter_b", type="switchbot_meter", name="mB", x=4, y=1, zone="b",
                                  is_primary_human_point=True))
    return FloorMapLayout(devices=devices)


def aggregator(zone_b_meter=True):
    echonet = Mock(spec=EchonetClient)
    echonet.get_aircon_state.side_effect = lambda ip: AirconState(
        True, "cool", 26 if ip.endswith(".3") else None, "auto", None, 27, 18, ip)
    switchbot = Mock(spec=SwitchBotClient)
    switchbot.get_meter_status.side_effect = lambda device_id: {
        "temperature": 24.0 if device_id == "meter_a" else 29.0, "humidity": 50.0}
    return ClimateAggregator(layout(zone_b_meter), echonet, switchbot)


async def test_one_snapshot_per_aircon_from_its_zone():
    snaps = await aggregator().collect_snapshots()
    assert [s.aircon.device_id for s in snaps] == ["ac_a", "ac_b"]
    assert [s.zone for s in snaps] == ["a", "b"]
    assert [s.human_zone_temp for s in snaps] == [24.0, 29.0]
    assert {d.device_id for d in snaps[0].sensors} == {"ac_a", "meter_a"}
    assert all(len(s.aircons) == 2 for s in snaps)


async def test_whole_home_snapshot_lists_every_aircon():
    snap = await aggregator().collect_snapshot()
    assert snap.zone is None
    assert [a.device_id for a in snap.aircons] == ["ac_a", "ac_b"]
    assert snap.aircon.device_id == "ac_a"


async def test_zone_without_humidity_is_skipped_not_fatal():
    # Zone b has only the aircon (no humidity source), so only ac_a can be judged.
    snaps = await aggregator(zone_b_meter=False).collect_snapshots()
    assert [s.aircon.device_id for s in snaps] == ["ac_a"]


def two_unit_controller():
    a, b = snapshot(23), snapshot(23)
    a.aircon = replace(a.aircon, device_id="ac_a", ip_address="10.9.0.3")
    b.aircon = replace(b.aircon, device_id="ac_b", ip_address="10.9.0.4")
    a.aircons = b.aircons = [a.aircon, b.aircon]
    client = Mock(spec=EchonetClient)
    client.set_aircon_state = Mock(wraps=EchonetClient(mock_mode=True).set_aircon_state)
    agg = AsyncMock(collect_snapshots=AsyncMock(return_value=[a, b]), collect_snapshot=AsyncMock(return_value=a))
    agg.layout = layout()
    ctl = AutoAirconController(agg, GeminiDecisionEngine(mock_mode=True), SafetyGuard(), client)
    ctl.ai_engine.evaluate_climate = AsyncMock(side_effect=lambda _: decision(air_volume="low"))
    return ctl


async def test_each_unit_written_with_its_own_interval():
    ctl = two_unit_controller()
    results = await ctl.run_all()
    assert [d.should_change for _, d in results] == [True, True]
    assert [c.args[0] for c in ctl.echonet_client.set_aircon_state.call_args_list] == ["10.9.0.3", "10.9.0.4"]
    assert set(ctl.last_change_times) == {"ac_a", "ac_b"}
    # Only ac_b's interval is reset: ac_a may change again, ac_b must wait.
    ctl.last_change_times["ac_a"] = ctl.last_change_times["ac_a"].replace(year=2000)
    results = await ctl.run_all()
    assert [d.should_change for _, d in results] == [True, False]


async def test_one_failing_unit_does_not_block_the_other():
    ctl = two_unit_controller()
    ctl.echonet_client.set_aircon_state.side_effect = lambda ip, **_: (
        WriteResult(applied=["temp"]) if ip != "10.9.0.3" else WriteResult(failed=["temp"]))
    with pytest.raises(RuntimeError):
        await ctl.run_all()
    assert set(ctl.last_change_times) == {"ac_b"}


async def test_manual_control_requires_device_id_with_two_units():
    ctl = two_unit_controller()
    service = InterfaceService(ctl)
    with pytest.raises(ValueError, match="device_id"):
        await service.control(AirconControlCommand(power="off"))
    result = await service.control(AirconControlCommand(power="off"), device_id="ac_b")
    assert result["device_id"] == "ac_b"
    ctl.echonet_client.set_aircon_state.assert_called_once_with(
        "10.9.0.4", power="off", mode=None, temp=None, volume=None, direction=None)
    with pytest.raises(ValueError, match="見つかりません"):
        await service.control(AirconControlCommand(power="off"), device_id="nope")


async def test_device_id_required_by_configuration_even_if_one_unit_is_down():
    ctl = two_unit_controller()
    only_a = (await ctl.aggregator.collect_snapshots())[0]
    only_a.aircons = [only_a.aircon]
    ctl.aggregator.collect_snapshot = AsyncMock(return_value=only_a)
    service = InterfaceService(ctl)
    with pytest.raises(ValueError, match="device_id"):
        await service.control(AirconControlCommand(power="off"))
    with pytest.raises(ValueError, match="状態を取得できません"):
        await service.control(AirconControlCommand(power="off"), device_id="ac_b")
    ctl.echonet_client.set_aircon_state.assert_not_called()


async def test_cached_state_is_never_used_for_writes():
    ctl = two_unit_controller()
    a, b = await ctl.aggregator.collect_snapshots()
    a.aircon = replace(a.aircon, stale=True)
    results = await ctl.run_all()
    assert [d.should_change for _, d in results] == [False, True]
    assert "最新状態を取得できない" in results[0][1].reasoning
    assert [c.args[0] for c in ctl.echonet_client.set_aircon_state.call_args_list] == ["10.9.0.4"]
    a.aircons = [a.aircon, b.aircon]
    ctl.aggregator.collect_snapshot = AsyncMock(return_value=a)
    with pytest.raises(ValueError, match="最新状態"):
        await InterfaceService(ctl).control(AirconControlCommand(power="off"), device_id="ac_a")


async def test_shared_purifier_change_does_not_block_the_other_aircon():
    ctl = two_unit_controller()
    ctl.echonet_client.set_air_purifier_state.return_value = WriteResult(applied=["volume"])
    ctl.ai_engine.evaluate_climate = AsyncMock(side_effect=[decision(air_purifier_airflow="med"),
                                                            decision(air_volume="low", air_purifier_airflow="high")])
    results = await ctl.run_all()
    # A changed the purifier; B still changes its own aircon, only B's purifier request waits.
    assert results[1][1].should_change and results[1][1].commands.air_volume == "low"
    assert results[1][1].commands.air_purifier_airflow is None
    ctl.echonet_client.set_air_purifier_state.assert_called_once()
    assert [c.args[0] for c in ctl.echonet_client.set_aircon_state.call_args_list] == ["10.9.0.4"]


async def test_aircon_interval_does_not_block_the_purifier():
    ctl = two_unit_controller()
    ctl.echonet_client.set_air_purifier_state.return_value = WriteResult(applied=["volume"])
    ctl.record_change("ac_a")  # ac_a was just changed, the purifier was not
    ctl.ai_engine.evaluate_climate = AsyncMock(side_effect=[decision(air_volume="low", air_purifier_airflow="med"),
                                                            decision()])
    results = await ctl.run_all()
    a = results[0][1]
    assert a.should_change and a.commands.air_volume is None and a.commands.air_purifier_airflow == "med"
    assert "チャタリング防止インターバル待機中" in a.reasoning
    ctl.echonet_client.set_air_purifier_state.assert_called_once()
    ctl.echonet_client.set_aircon_state.assert_not_called()


async def test_deadband_baseline_only_moves_on_successful_writes():
    ctl = two_unit_controller()
    ctl.echonet_client.set_aircon_state.return_value = WriteResult(failed=["power"])
    with pytest.raises(RuntimeError):
        await ctl.run_all()
    assert ctl._last_control_snapshots == {}


def test_cached_aircon_reading_is_marked_stale():
    agg = aggregator()
    import asyncio
    asyncio.run(agg.collect_snapshots())
    agg.echonet_client.get_aircon_state.side_effect = OSError("timeout")
    snaps = asyncio.run(agg.collect_snapshots())
    assert all(s.aircon.stale for s in snaps)
