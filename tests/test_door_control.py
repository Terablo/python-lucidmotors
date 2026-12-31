"""doors_open/doors_close name the doors and the direction, and never default to all."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

import lucidmotors
from lucidmotors import DoorLocation, DoorState
from lucidmotors.gen import vehicle_state_service_pb2 as pb


def _api():
    api = lucidmotors.LucidAPI.__new__(lucidmotors.LucidAPI)
    api._auto_wake = False
    api._vehicle_service = MagicMock(
        DoorControl=AsyncMock(return_value=pb.DoorControlResponse())
    )
    return api


def test_open_and_close_send_the_named_doors():
    api = _api()
    vehicle = pb.Vehicle(vehicle_id="vehicle-alpha")
    front_left = DoorLocation.DOOR_LOCATION_FRONT_LEFT
    rear_right = DoorLocation.DOOR_LOCATION_REAR_RIGHT
    asyncio.run(api.doors_open(vehicle, [front_left]))
    asyncio.run(api.doors_close(vehicle, [front_left, rear_right]))
    sent = [c.args[0] for c in api._vehicle_service.DoorControl.call_args_list]
    assert [(list(r.door_location), r.closure_state) for r in sent] == [
        ([front_left], DoorState.DOOR_STATE_OPEN),
        ([front_left, rear_right], DoorState.DOOR_STATE_CLOSED),
    ]
    assert all(r.vehicle_id == "vehicle-alpha" for r in sent)


def test_no_doors_is_refused_before_anything_is_sent():
    api = _api()
    with pytest.raises(ValueError):
        asyncio.run(api.doors_open(pb.Vehicle(vehicle_id="vehicle-alpha"), []))
    api._vehicle_service.DoorControl.assert_not_called()
