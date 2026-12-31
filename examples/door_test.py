#!/usr/bin/env python3
"""Try DoorControl on one door, while you stand next to it.

Asks which door and whether to open or close it, waits long enough for you to
walk to the car, sends the command ONCE, then watches the car's reports and
prints every field that changed. Nothing is sent until you type OPEN or CLOSE.

It refuses to send unless the car says it is in Park, the door is in the
opposite position and, for opening, the car is unlocked. If the car is locked
it offers to unlock it first, and asks before doing so. Ctrl-C stops it at any
point.

Everything printed is also written to door-test.log. Your password, VIN and
the car's location are left out. Fields the library has no name for are shown as
raw numbers, since nobody knows what they hold.
"""

import asyncio
import getpass
import sys
from datetime import datetime, timedelta

from google.protobuf.unknown_fields import UnknownFieldSet
from grpc import StatusCode
from tenacity import RetryError

from lucidmotors import (
    APIError,
    DoorLocation,
    DoorState,
    GearPosition,
    LockState,
    LucidAPI,
    PowerState,
)

DOORS = {
    "1": (
        "front left",
        DoorLocation.DOOR_LOCATION_FRONT_LEFT,
        "front_left_door",
        "door_left_front_req",
    ),
    "2": (
        "front right",
        DoorLocation.DOOR_LOCATION_FRONT_RIGHT,
        "front_right_door",
        "door_right_front_req",
    ),
    "3": (
        "rear left",
        DoorLocation.DOOR_LOCATION_REAR_LEFT,
        "rear_left_door",
        "door_left_rear_req",
    ),
    "4": (
        "rear right",
        DoorLocation.DOOR_LOCATION_REAR_RIGHT,
        "rear_right_door",
        "door_right_rear_req",
    ),
}

# Lucid limits reads per account and Home Assistant is reading too: every 10 s
# ran into the limit after a minute.
POLL_SECONDS = 20
WATCH_SECONDS = 40

# The owner's manual: handles left alone go back in after two minutes.
HANDLES_IN_SECONDS = 150

# What to ask the door for. "pop" is the car's own word for a door that is
# unlatched but not open, in case a door with no motor only answers to that.
ACTIONS = {
    "open": DoorState.DOOR_STATE_OPEN,
    "close": DoorState.DOOR_STATE_CLOSED,
    "pop": DoorState.DOOR_STATE_AJAR,
}

_log = None


def say(text=""):
    print(text)
    if _log is not None:
        _log.write(f"{datetime.now():%H:%M:%S} {text}\n")
        _log.flush()


def flatten(message, prefix=""):
    """Every set field of a protobuf message as {dotted.name: value}.

    Fields the library has no name for are kept as "?<number>": if the car
    reports its door handles anywhere, that is where it would be.
    """
    out = {}
    for extra in UnknownFieldSet(message):
        name = f"{prefix}?{extra.field_number}"
        value = extra.data.hex() if isinstance(extra.data, bytes) else str(extra.data)
        out[name] = f"{out[name]},{value}" if name in out else value
    for field, value in message.ListFields():
        name = prefix + field.name
        if name == "gps":
            continue
        if field.message_type is not None and hasattr(value, "ListFields"):
            out.update(flatten(value, name + "."))
        elif field.enum_type is not None and isinstance(value, int):
            known = field.enum_type.values_by_number.get(value)
            out[name] = known.name if known else f"unnamed({value})"
        else:
            out[name] = str(value)
    return out


def show_changes(lead, old, new):
    for name in sorted(old.keys() | new.keys()):
        if name != "last_updated_ms" and new.get(name) != old.get(name):
            say(f"{lead}{name}: {old.get(name)} -> {new.get(name)}")


async def read(api):
    """A fresh reading of the first car (fetch_vehicles caches for 15 s).

    Lucid drops a connection that sat idle at a prompt, and the next call is
    what finds out, so reads try again on a new one. The door command itself
    is never repeated: a dropped reply does not prove the car missed it.
    """
    for attempt in range(5):
        try:
            if api.session_time_remaining < timedelta(seconds=60):
                await api.authentication_refresh()
            api.fetch_vehicles.cache_clear()
            return (await api.fetch_vehicles())[0]
        except RetryError as exc:
            # The library gave up on the rate limit; hand on what Lucid said.
            raise exc.last_attempt.exception() from None
        except APIError as exc:
            if exc.code != StatusCode.UNAVAILABLE or attempt == 4:
                raise
            print("  connection dropped, reconnecting...")
            await asyncio.sleep(2)


def describe(vehicle):
    body = vehicle.state.body
    say(
        f"  gear {GearPosition.Name(vehicle.state.gear_position)}"
        f", power {PowerState.Name(vehicle.state.power)}"
        f", locks {LockState.Name(body.door_locks)}"
    )
    for label, _, field, _ in DOORS.values():
        say(f"  {label:<12}{DoorState.Name(getattr(body, field))}")


def is_locked(vehicle):
    return vehicle.state.body.door_locks != LockState.LOCK_STATE_UNLOCKED


def refusal(vehicle, field, opening):
    """Why the command must not be sent now, or None."""
    if vehicle.state.gear_position != GearPosition.GEAR_PARK:
        return "the car does not say it is in Park"
    if opening and is_locked(vehicle):
        return "the car is locked (did it lock itself when the key left?)"
    now = getattr(vehicle.state.body, field)
    if opening and now != DoorState.DOOR_STATE_CLOSED:
        return f"that door is {DoorState.Name(now)}, not closed"
    if not opening and now not in (
        DoorState.DOOR_STATE_OPEN,
        DoorState.DOOR_STATE_AJAR,
    ):
        return f"that door is {DoorState.Name(now)}, not open"
    return None


async def one_test(api):
    pick = input(
        "\nWhich door? 1 front left, 2 front right, 3 rear left, 4 rear right: "
    )
    if pick.strip() not in DOORS:
        say("Not one of the four doors. Nothing sent.")
        return
    label, location, field, request_field = DOORS[pick.strip()]
    direction = input("What should it do? [open/close/pop]: ").strip().lower()
    if direction not in ACTIONS:
        say("Not open, close or pop. Nothing sent.")
        return
    opening = direction != "close"

    # Before anyone walks anywhere: a car that is asleep or locked would only
    # turn the walk into a wasted try.
    vehicle = await read(api)
    if vehicle.state.power == PowerState.POWER_STATE_SLEEP:
        say("The car is asleep. Waking it, then waiting 30 s.")
        await api.wakeup_vehicle(vehicle)
        await asyncio.sleep(30)
        vehicle = await read(api)
    least = 0
    handles_out = None
    if opening and is_locked(vehicle):
        print("\nThe car is locked. This test needs it unlocked, with the handles in.")
        print("I can unlock all doors now. The handles will pop out, and I will wait")
        print(f"{HANDLES_IN_SECONDS} s for them to go back in before sending.")
        if input("Unlock the car now? [y/N]: ").strip().lower() != "y":
            say("Left locked. Nothing sent.")
            return
        await api.doors_unlock(vehicle)
        say("Unlock sent. Keep the key by the car, or it locks itself again.")
        least = HANDLES_IN_SECONDS
        print("Reading the car while the handles are out (25 s)...")
        await asyncio.sleep(25)
        handles_out = flatten((await read(api)).state)

    wait = input("Seconds you need to get to the car [60]: ").strip() or "60"
    if not wait.isdigit() or int(wait) > 600:
        say("That is not a number of seconds up to 600. Nothing sent.")
        return
    wait = max(int(wait), least)

    print(f"\nThis will {direction} the {label.upper()} door in {wait} s.")
    print("Be at the car before then, with people, walls and other cars clear of it.")
    if input(f"Type {direction.upper()} to go: ").strip() != direction.upper():
        say("Not confirmed. Nothing sent.")
        return

    for left in range(wait, 0, -1):
        print(f"\r  sending in {left:>3} s  (Ctrl-C to cancel) ", end="", flush=True)
        await asyncio.sleep(1)
    print()

    vehicle = await read(api)
    say(f"\nBefore ({direction} {label}):")
    describe(vehicle)
    why = refusal(vehicle, field, opening)
    if why:
        say(f"NOT SENT: {why}.")
        return

    before = flatten(vehicle.state)
    if handles_out is not None:
        say("  changed since the handles were out:")
        show_changes("    ", handles_out, before)
    unnamed = [name for name in before if "?" in name]
    say(f"  fields the library has no name for: {', '.join(unnamed) or 'none'}")
    say(f"\nSending: {direction} {label}")
    try:
        await api.doors_control(vehicle, ACTIONS[direction], [location])
    except APIError as exc:
        if exc.code in (StatusCode.UNAVAILABLE, StatusCode.DEADLINE_EXCEEDED):
            say(f"CONNECTION LOST WHILE SENDING, the car may still act: {exc}")
        else:
            say(f"LUCID REFUSED IT: {exc}")
        return
    say("Lucid accepted the command. Watch the door.")

    moved = echoed = False
    seen = dict(before)
    for elapsed in range(POLL_SECONDS, WATCH_SECONDS + 1, POLL_SECONDS):
        await asyncio.sleep(POLL_SECONDS)
        try:
            vehicle = await read(api)
        except APIError as exc:
            say(f"  +{elapsed:>2} s  no reading: {exc}")
            continue
        now = flatten(vehicle.state)
        show_changes(f"  +{elapsed:>2} s  ", seen, now)
        seen = now
        reading = getattr(vehicle.state.body, field)
        if opening:
            wanted = (DoorState.DOOR_STATE_OPEN, DoorState.DOOR_STATE_AJAR)
        else:
            wanted = (DoorState.DOOR_STATE_CLOSED,)
        moved = moved or reading in wanted
        echo = f"mobile_app_request.{request_field}"
        echoed = echoed or now.get(echo) != before.get(echo)

    say("\nAfter:")
    describe(vehicle)
    state = "open" if opening else "closed"
    say(f"RESULT  car reported the door {state}: {'YES' if moved else 'no'}")
    say(f"RESULT  request showed up in the car status: {'YES' if echoed else 'no'}")
    say(
        "RESULT  what I saw: "
        + input("What moved? Which handles, or the door itself (your words): ")
    )


async def main():
    global _log
    username = input("Lucid account email: ")
    password = getpass.getpass("Lucid password (not shown): ")
    async with LucidAPI() as api:
        await api.login(username, password)
        vehicle = await read(api)
        _log = open("door-test.log", "a", encoding="utf-8")
        say(f"Car: {vehicle.config.nickname}")
        describe(vehicle)
        while True:
            try:
                await one_test(api)
            except APIError as exc:
                say(f"NOT SENT, or lost before the result: {exc}")
            if input("\nTry another door or direction? [y/N]: ").strip().lower() != "y":
                break
    print("\nDone. Paste everything above, or the file door-test.log, into the thread.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except APIError as exc:
        sys.exit(f"Could not log in or read the car: {exc}")
    except KeyboardInterrupt:
        sys.exit("\nStopped.")
