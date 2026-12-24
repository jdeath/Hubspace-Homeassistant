"""End-to-end check that no value from the cloud breaks Home Assistant.

Every state in the device dumps gets values its function does not document: once
for a device that is already set up, and once when the device is discovered. That
may not log an error, and one normal poll later every entity has to be back.
"""

import copy
import logging
import re
from typing import Any, NamedTuple

from aioafero.v1.controllers.base import BaseResourcesController
import pytest

from .test_entities_e2e import (
    DUMPS,
    describe_entities,
    load_entities,
    online_raw,
    poll,
    setup_dump,
)

ABSENT = object()
UNKNOWN = "zz-unknown"
# These decide what a light or thermostat offers, which is read when it is loaded.
READ_ONCE = {"brightness-presets", "color-sequence", "system-type"}


class Case(NamedTuple):
    """One state of a dump with a value the cloud is not expected to send."""

    title: str
    device: int
    state: int
    value: Any


def odd_values(value: Any) -> dict[str, Any]:
    """Return values to try in place of a value, by name."""
    odd = {"null": None, "absent": ABSENT, "unknown": UNKNOWN}
    if isinstance(value, dict):
        odd["empty"] = {}
    elif isinstance(value, int | float) and not isinstance(value, bool):
        odd["text"] = str(value)
    return odd


def odd_cases() -> dict[str, list[Case]]:
    """Return the cases of every dump, each kind of state once."""
    cases: dict[str, list[Case]] = {}
    seen = set()
    for dump in DUMPS:
        for dev_index, device in enumerate(online_raw(dump)):
            device_class = device["description"]["device"]["deviceClass"]
            for index, state in enumerate(device["state"]["values"]):
                name = f"{state['functionClass']}|{state['functionInstance']}"
                for kind, value in odd_values(state["value"]).items():
                    # Numbered functions, such as sensor-1 to sensor-30, are alike
                    key = (device_class, re.sub(r"\d+", "N", name), kind)
                    if key not in seen:
                        seen.add(key)
                        title = f"{device_class} {name} {kind}"
                        cases.setdefault(dump, []).append(
                            Case(title, dev_index, index, value)
                        )
    return cases


ODD_CASES = odd_cases()


def with_value(raw: list[dict], case: Case) -> list[dict]:
    """Return a payload with the value of a case."""
    raw = copy.deepcopy(raw)
    states = raw[case.device]["state"]["values"]
    if case.value is ABSENT:
        del states[case.state]
    else:
        states[case.state]["value"] = case.value
    return raw


def pop_errors(caplog) -> list[str]:
    """Return the errors since the last call, except the one aioafero gives."""
    errors = [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.ERROR
        and not record.getMessage().startswith("Unable to ")
    ]
    caplog.clear()
    return errors


@pytest.mark.skipif(
    not hasattr(BaseResourcesController, "_should_load_again"),
    reason="aioafero 9.5.0 does not try a device again that it could not load",
)
@pytest.mark.parametrize("dump", sorted(ODD_CASES))
@pytest.mark.parametrize("known", [True, False], ids=["known", "discovered"])
async def test_odd_value(known, dump, mocked_entry, caplog):
    """An odd value does no harm, and is forgotten after a normal poll."""
    hass, entry, bridge, raw = await setup_dump(mocked_entry, dump)
    problems = []
    for case in ODD_CASES[dump]:
        if case.value is ABSENT:
            # Tested below. Nothing can be made of a state that was never there.
            continue
        if not known:
            function_class = raw[case.device]["state"]["values"][case.state][
                "functionClass"
            ]
            if function_class in READ_ONCE:
                continue
            await poll(hass, bridge, [])
        caplog.clear()
        await poll(hass, bridge, with_value(raw, case))
        errors = pop_errors(caplog)
        await poll(hass, bridge, raw)
        errors += pop_errors(caplog)
        if errors or describe_entities(hass, entry) != load_entities(dump):
            problems.append((case.title, errors))
            # Start the next case afresh
            await poll(hass, bridge, [])
            await poll(hass, bridge, raw)
    assert problems == []


@pytest.mark.parametrize("dump", sorted(ODD_CASES))
async def test_state_missing_from_one_poll(dump, mocked_entry):
    """Entities keep working when a poll leaves out one of their states."""
    hass, entry, bridge, raw = await setup_dump(mocked_entry, dump)
    expected = load_entities(dump)
    problems = []
    for case in ODD_CASES[dump]:
        if case.value is not ABSENT:
            continue
        await poll(hass, bridge, with_value(raw, case))
        await poll(hass, bridge, raw)
        after = describe_entities(hass, entry)
        if {entity_id: after.get(entity_id) for entity_id in expected} != expected:
            problems.append(case.title)
            await poll(hass, bridge, [])
            await poll(hass, bridge, raw)
    assert problems == []


@pytest.mark.parametrize(
    ("dump", "missing", "switched", "entity_id"),
    [
        (
            "light-with-speaker.json",
            ("toggle", "speaker-power"),
            ("toggle", "speaker-power"),
            "switch.office_bathroom_light_speaker_power",
        ),
        (
            "light-with-trim.json",
            ("brightness", "trim"),
            ("power", "trim"),
            "light.dining_room_light_1_trim",
        ),
    ],
)
async def test_part_that_returns_is_followed(
    dump, missing, switched, entity_id, mocked_entry
):
    """A zone or toggle that was gone for one poll does not freeze its entity."""
    hass, _, bridge, raw = await setup_dump(mocked_entry, dump)
    assert hass.states.get(entity_id).state == "off"

    def function(state: dict) -> tuple[str, str | None]:
        return state["functionClass"], state["functionInstance"]

    gone = copy.deepcopy(raw)
    for device in gone:
        states = device["state"]["values"]
        states[:] = [state for state in states if function(state) != missing]
    await poll(hass, bridge, gone)

    for value in ("on", "off"):
        for device in raw:
            for state in device["state"]["values"]:
                if function(state) == switched:
                    state["value"] = value
        await poll(hass, bridge, raw)
        assert hass.states.get(entity_id).state == value
