"""A failed or empty poll must not be published as car data.

Regression tests for spurious "unlocked" states. A single failed poll used to
build a fresh Vehicle whose defaults (unlocked, odometer 0, position 0,0) went
to Home Assistant as if the car had reported them, then flipped back on the
next poll.
"""
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.volvooncall_cn import VolvoCoordinator
from custom_components.volvooncall_cn.volvooncall_cn import (
    Vehicle,
    VolvoEmptyResponseError,
    first_message,
)
from custom_components.volvooncall_cn.proto.availability_pb2 import (
    AvailabilityData,
    AvailabilityReason,
    AvailabilityStatus,
    GetAvailabilityResp,
)
from custom_components.volvooncall_cn.proto.car_preferences_pb2 import GetPreferencesResp, Preference
from custom_components.volvooncall_cn.proto.dtlinternet_pb2 import StreamLastKnownLocationsResp
from custom_components.volvooncall_cn.proto.exterior_pb2 import (
    ExteriorStatus,
    GetExteriorResp,
    LockStatus,
    OpenStatus,
)
from custom_components.volvooncall_cn.proto.fuel_pb2 import FuelData, GetFuelResp
from custom_components.volvooncall_cn.proto.health_pb2 import GetHealthResp, HealthStatus
from custom_components.volvooncall_cn.proto.odometer_pb2 import GetOdometerResp, odometerData

VIN = "TEST_VIN_12345678"
CLOSED = OpenStatus.OPEN_STATUS_CLOSED


def good_responses():
    """One complete, plausible poll of a locked, parked car."""
    return {
        "get_exterior": GetExteriorResp(vin=VIN, data=ExteriorStatus(
            central_lock=LockStatus.LOCK_STATUS_LOCKED,
            front_left_door=CLOSED, front_right_door=CLOSED,
            rear_left_door=CLOSED, rear_right_door=CLOSED,
            front_left_window=CLOSED, front_right_window=CLOSED,
            rear_left_window=CLOSED, rear_right_window=CLOSED,
            hood=CLOSED, tailgate=CLOSED, tank_lid=CLOSED, sunroof=CLOSED,
        )),
        "get_odometer": GetOdometerResp(vin=VIN, data=odometerData(odometerMeters=12345678)),
        "get_fuel_status": GetFuelResp(vin=VIN, data=FuelData(
            fuelAmount=40.0, distanceToEmptyKm=500, TMFuelAvgConsum=9.5)),
        "get_availability": GetAvailabilityResp(vin=VIN, data=AvailabilityData(
            availableStatus=AvailabilityStatus.Available,
            unavailableReason=AvailabilityReason.Unspecified1)),
        "get_location": StreamLastKnownLocationsResp(vin=VIN, latitude=31.25, longitude=121.5),
        "get_health": GetHealthResp(vin=VIN, data=HealthStatus(service_warning=1)),
        "get_car_preferences": GetPreferencesResp(preference=Preference(nickName="S90")),
    }


class FakeApi:
    """Stands in for VehicleAPI. Set an entry of `responses` to an exception to fail that call."""

    def __init__(self):
        self.responses = good_responses()
        self.login = AsyncMock()
        self.update_token = AsyncMock()
        self.get_channel = AsyncMock()
        self.get_vehicles_vins = AsyncMock(return_value={VIN: {"modelYear": "2020"}})
        self.get_vehicles = AsyncMock(return_value=[
            {"vinCode": VIN, "seriesName": "S90", "modelName": "T5"}])

    def fail_all(self, error=None):
        for name in self.responses:
            self.responses[name] = error or Exception("StatusCode.UNAVAILABLE")

    def __getattr__(self, name):
        responses = self.__dict__.get("responses", {})
        if name not in responses:
            raise AttributeError(name)

        async def call(vin):
            response = responses[name]
            if isinstance(response, BaseException):
                raise response
            return response

        return call


def assert_last_known(vehicle):
    assert vehicle.car_locked is True
    assert vehicle.odo_meter == pytest.approx(12345.678)
    assert vehicle.fuel_amount == 40.0
    assert vehicle.distance_to_empty == 500
    assert vehicle.position == {"latitude": 31.25, "longitude": 121.5}


# =============================================================================
# Vehicle
# =============================================================================

async def test_failed_poll_keeps_last_known_values():
    api = FakeApi()
    vehicle = Vehicle(VIN, api, isAaos=False)
    await vehicle.update()
    assert_last_known(vehicle)

    api.fail_all()
    await vehicle.update()

    assert_last_known(vehicle)


@pytest.mark.parametrize(
    ("call", "empty_response"),
    [
        ("get_exterior", GetExteriorResp(vin=VIN)),
        ("get_exterior", GetExteriorResp(vin=VIN, data=ExteriorStatus())),
        ("get_odometer", GetOdometerResp(vin=VIN)),
        ("get_odometer", GetOdometerResp(vin=VIN, data=odometerData(odometerMeters=0))),
        ("get_fuel_status", GetFuelResp(vin=VIN)),
        ("get_location", StreamLastKnownLocationsResp(vin=VIN)),
        ("get_location", VolvoEmptyResponseError("StreamLastKnownLocations: empty response stream")),
    ],
)
async def test_empty_response_is_not_taken_as_data(call, empty_response):
    api = FakeApi()
    vehicle = Vehicle(VIN, api, isAaos=False)
    await vehicle.update()

    api.responses[call] = empty_response
    await vehicle.update()

    assert_last_known(vehicle)


async def test_first_failed_read_leaves_lock_and_odometer_unknown():
    api = FakeApi()
    api.fail_all()
    vehicle = Vehicle(VIN, api, isAaos=False)

    await vehicle.update()

    assert vehicle.car_locked is None
    assert vehicle.odo_meter is None


async def test_lock_turns_unknown_once_cache_expires():
    api = FakeApi()
    vehicle = Vehicle(VIN, api, isAaos=False)
    await vehicle.update()
    vehicle._cache_timestamp["exterior"] -= timedelta(hours=2)

    api.fail_all()
    await vehicle.update()

    assert vehicle.car_locked is None


async def test_connection_status_reports_failed_polls():
    api = FakeApi()
    vehicle = Vehicle(VIN, api, isAaos=False)
    await vehicle.update()
    assert vehicle.connection_status == "Connected"

    api.fail_all()
    await vehicle.update()
    assert vehicle.connection_status == "Degraded (6 sources failed)"
    await vehicle.update()
    await vehicle.update()
    assert vehicle.connection_status == "Disconnected (3 failures)"

    api.responses = good_responses()
    await vehicle.update()
    assert vehicle.connection_status == "Connected"


def test_first_message_returns_first_and_rejects_empty_stream():
    assert first_message(iter(["a", "b"]), "Test") == "a"
    with pytest.raises(VolvoEmptyResponseError):
        first_message(iter([]), "Test")


# =============================================================================
# Coordinator
# =============================================================================

@pytest.fixture
def store_cls():
    store_cls = MagicMock()
    store_cls.return_value.load_create_data = AsyncMock(return_value={})
    with patch("custom_components.volvooncall_cn.VolvoStore", store_cls):
        yield store_cls


async def test_coordinator_keeps_vehicle_across_failed_poll(hass, store_cls):
    api = FakeApi()
    coordinator = VolvoCoordinator(hass, api, 300)
    first = await coordinator._async_update_data()
    coordinator.data = first

    api.fail_all()
    second = await coordinator._async_update_data()

    assert second[0] is first[0]
    assert_last_known(second[0])
    assert store_cls.call_count == 1
    assert len(coordinator.store_datas) == 1


async def test_coordinator_keeps_vehicles_when_list_comes_back_empty(hass, store_cls):
    api = FakeApi()
    coordinator = VolvoCoordinator(hass, api, 300)
    first = await coordinator._async_update_data()
    coordinator.data = first

    api.get_vehicles_vins.return_value = {}
    second = await coordinator._async_update_data()

    assert second is first


async def test_coordinator_moves_vehicles_to_replaced_api(hass, store_cls):
    coordinator = VolvoCoordinator(hass, FakeApi(), 300)
    first = await coordinator._async_update_data()
    coordinator.data = first

    new_api = FakeApi()
    coordinator.volvo_api = new_api
    second = await coordinator._async_update_data()

    assert second[0] is first[0]
    assert second[0]._api is new_api
