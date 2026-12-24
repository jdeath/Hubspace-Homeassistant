"""Replay what device owners did, in the order they reported it.

``tests/data/sequences/`` holds series of dumps of one device, taken by its owner
while changing things: arming the alarm, removing a sensor and adding it again,
switching a thermostat from heat to fan. Each step lists what differs from the
device in a committed dump. The files are copies of those in aioafero.
"""

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from .test_entities_e2e import describe_entities, online_raw, poll, setup_dump

SEQUENCES = sorted(
    path.stem for path in (Path(__file__).parent / "data" / "sequences").glob("*.json")
)


def load_sequence(name: str) -> dict[str, Any]:
    """Return a sequence."""
    path = Path(__file__).parent / "data" / "sequences" / f"{name}.json"
    return json.loads(path.read_text())


def payloads(sequence: dict[str, Any]) -> list[list[dict]]:
    """Return the discovery payload of every step."""
    result = []
    for step in sequence["steps"]:
        raw = online_raw(sequence["dump"])
        replaced = {tuple(function) for function in step["missing"]} | {
            (change["functionClass"], change["functionInstance"])
            for change in step["changes"]
        }
        states = raw[sequence["device"]]["state"]["values"]
        states[:] = [
            state
            for state in states
            if (state["functionClass"], state["functionInstance"]) not in replaced
        ] + [{"lastUpdateTime": 0, **change} for change in step["changes"]]
        result.append(raw)
    return result


def shown(hass, entry) -> dict[str, dict[str, Any]]:
    """Return what a user sees, without what depends on the past by design."""
    entities = describe_entities(hass, entry)
    for entity_id, entity in list(entities.items()):
        if entity["unique_id"].endswith(".disarmed-by"):
            # The panel leaves this out at times. The sensor keeps its last value,
            # and only exists if it was there when the panel was found.
            del entities[entity_id]
        elif entity["state"] == "fan_only":
            # A thermostat that only runs its fan shows the target of the mode it
            # had before, if that is known.
            for attribute in ("temperature", "min_temp", "max_temp"):
                entity["attributes"].pop(attribute, None)
    return entities


@pytest.mark.parametrize("name", SEQUENCES)
async def test_sequence(name, mocked_entry):
    """A state reached step by step looks the same as a device found in it."""
    sequence = load_sequence(name)
    steps = payloads(sequence)
    hass, entry, bridge, _ = await setup_dump(mocked_entry, sequence["dump"])
    found = []
    for raw in steps:
        await poll(hass, bridge, [])
        await poll(hass, bridge, raw)
        found.append(copy.deepcopy(shown(hass, entry)))
    for start in range(len(steps)):
        await poll(hass, bridge, [])
        await poll(hass, bridge, steps[start])
        for step in [*range(start + 1, len(steps)), *range(start + 1)]:
            await poll(hass, bridge, steps[step])
            assert shown(hass, entry) == found[step], f"from step {start} to {step}"
