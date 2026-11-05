from datetime import datetime, timezone
from src.domain.layout import FloorMapLayout, HouseholdProfile, DeviceItem
from src.domain.climate import AirconState
from src.core.aggregator import ClimateAggregator


def test_legacy_layout_household_defaults_are_independent():
    first = FloorMapLayout.model_validate({"room": {}})
    second = FloorMapLayout()
    assert first.household == HouseholdProfile()
    first.household.has_baby = True
    assert not second.household.has_baby


def test_household_roundtrip():
    layout = FloorMapLayout(household=HouseholdProfile(
        has_baby=True, has_pets=True, has_elderly=True, notes="????"))
    assert FloorMapLayout.model_validate_json(layout.model_dump_json()).household == layout.household


def test_aggregator_carries_household_to_zone_snapshot():
    layout = FloorMapLayout(household=HouseholdProfile(has_baby=True))
    device = DeviceItem(id="meter", type="switchbot_meter", name="meter", x=0, y=0, zone="living")
    aircon = AirconState(True, "cool", 26, "low", "horizontal", 25)
    aggregator = ClimateAggregator(layout, None, None)
    result = aggregator._build([(device, {}, 25, 50, datetime.now(timezone.utc))], aircon, [aircon], "living")
    assert result.household == layout.household
    layout.household.has_baby = False
    assert result.household.has_baby
