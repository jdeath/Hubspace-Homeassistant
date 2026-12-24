r"""End-to-end check of what the devices are for: lights, locks, fans, climate, ...

``tests/data/actions/`` lists, for each device dump,

* ``cloud``: how the main entities change when the cloud reports another state,
* ``call``: what a Home Assistant action sends to the cloud, and what changes after it.

Sensors, numbers, selects and settings are covered by ``test_entities_e2e.py``.

After an intended change, regenerate the files and review the diff::

    UPDATE_ENTITIES=1 uv run tox -e <pyXXX-haYYYYMM> -- \
        tests/test_entity_actions_e2e.py::test_actions
"""

from collections.abc import Awaitable, Iterator
import copy
import json
from pathlib import Path
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
import pytest

from .test_entities_e2e import (
    DUMPS,
    UPDATE,
    describe_entities,
    load_entities,
    plain,
    poll,
    setup_dump,
)
from .utils import accept_states, dataclass_to_afero

ACTIONS_DIR = Path(__file__).parent / "data" / "actions"
MAIN_PLATFORMS = (
    "alarm_control_panel",
    "climate",
    "cover",
    "fan",
    "humidifier",
    "light",
    "lock",
    "switch",
    "valve",
)
OPPOSITES = {
    "turn_on": "turn_off",
    "turn_off": "turn_on",
    "open_valve": "close_valve",
    "close_valve": "open_valve",
}
# Enough to see that options are told apart without listing every effect
MAX_OPTIONS = 8

type Call = tuple[str, dict[str, Any]]


def main_entities(hass, entry) -> list[str]:
    """Return the entities that are the point of a device, not its settings."""
    return sorted(
        item.entity_id
        for item in er.async_entries_for_config_entry(
            er.async_get(hass), entry.entry_id
        )
        if item.domain in MAIN_PLATFORMS and ".(" not in item.unique_id
    )


def light_calls(attributes: dict) -> Iterator[Call]:
    """Yield the actions a light supports."""
    modes = attributes["supported_color_modes"]
    if modes != ["onoff"]:
        yield "turn_on", {"brightness": 100}
    if "color_temp" in modes:
        yield "turn_on", {"color_temp_kelvin": attributes["min_color_temp_kelvin"]}
        yield "turn_on", {"color_temp_kelvin": attributes["max_color_temp_kelvin"]}
    if "rgb" in modes:
        yield "turn_on", {"rgb_color": [10, 20, 30]}
        yield "turn_on", {"rgb_color": [10, 20, 30], "brightness": 100}
    if "white" in modes:
        yield "turn_on", {"white": 100}
    for effect in (attributes.get("effect_list") or [])[:MAX_OPTIONS]:
        yield "turn_on", {"effect": effect}


def climate_calls(attributes: dict) -> Iterator[Call]:
    """Yield the actions a climate entity supports."""
    for mode in attributes["hvac_modes"]:
        yield "set_hvac_mode", {"hvac_mode": mode}
    for mode in attributes.get("fan_modes") or []:
        yield "set_fan_mode", {"fan_mode": mode}
    fahrenheit = (attributes.get("max_temp") or 0) > 50
    yield "set_temperature", {"temperature": 70 if fahrenheit else 21}


def fan_calls(attributes: dict) -> Iterator[Call]:
    """Yield the actions a fan supports."""
    if attributes.get("percentage_step"):
        for percentage in (0, 34, 100):
            yield "set_percentage", {"percentage": percentage}
        yield "turn_on", {"percentage": 50}
    if "direction" in attributes:
        for direction in ("forward", "reverse"):
            yield "set_direction", {"direction": direction}
    for preset in attributes.get("preset_modes") or []:
        yield "set_preset_mode", {"preset_mode": preset}


def calls(platform: str, attributes: dict) -> Iterator[Call]:
    """Yield the actions to run on an entity."""
    if platform in ("fan", "humidifier", "light", "switch"):
        yield "turn_on", {}
        yield "turn_off", {}
    if platform == "light":
        yield from light_calls(attributes)
    elif platform == "climate":
        yield from climate_calls(attributes)
    elif platform == "fan":
        yield from fan_calls(attributes)
    elif platform == "humidifier":
        for mode in attributes["available_modes"]:
            yield "set_mode", {"mode": mode}
        yield "set_humidity", {"humidity": 45}
    elif platform == "lock":
        yield "lock", {}
        yield "unlock", {}
    elif platform == "cover":
        for service in ("open_cover", "close_cover", "stop_cover"):
            yield service, {}
        yield "set_cover_position", {"position": 42}
    elif platform == "valve":
        yield "open_valve", {}
        yield "close_valve", {}
    elif platform == "alarm_control_panel":
        for service in ("alarm_arm_home", "alarm_arm_away", "alarm_trigger"):
            yield service, {}
        yield "alarm_disarm", {"code": "1234"}


def other_states(definition: dict, current: Any) -> list[Any]:
    """Return other states the dump says a function can have."""
    values = definition.get("values") or []
    if definition["type"] == "category":
        names = [value["name"] for value in values if value["name"] != current]
        return names[:MAX_OPTIONS]
    if definition["type"] == "boolean":
        return [not current]
    if definition["type"] == "numeric" and values:
        limits = values[0].get("range") or {}
        return [
            limit
            for limit in (limits.get("min"), limits.get("max"))
            if limit not in (None, current)
        ]
    if definition["functionClass"] == "color-rgb":
        return [{"color-rgb": {"r": 10, "g": 20, "b": 30}}]
    return []


class Recorder:
    """Run actions against a set up dump and describe what they do."""

    def __init__(self, hass, entry, bridge, raw, mocker) -> None:
        """Answer writes like the cloud."""
        self.hass, self.bridge, self.raw = hass, bridge, raw
        self.sent: list[str] = []
        self.status = 200
        # Use the real write path instead of the shortcut in the shared fixture.
        mocker.patch(
            "aioafero.v1.controllers.base.dataclass_to_afero", new=dataclass_to_afero
        )
        mocker.patch("aioafero.v1.controllers.security_system.UPDATE_TIME", 0)
        mocker.patch.object(bridge, "request", side_effect=self.cloud)
        mocker.patch.object(bridge, "fetch_device_states", side_effect=self.states_of)
        self.entities = main_entities(hass, entry)
        self.initial = self.describe()

    async def cloud(self, method: str, url: str, **kwargs: Any) -> Any:
        """Record a write."""
        target = url.partition("/metadevices/")[2]
        for state in kwargs["json"]["values"]:
            name = state["functionClass"]
            if state["functionInstance"]:
                name += f"|{state['functionInstance']}"
            value = json.dumps(state["value"], sort_keys=True)
            self.sent.append(f"sent {method} {target} {name}={value}")
        response = await accept_states(method, url, **kwargs)
        response.status = self.status
        return response

    async def states_of(self, device_id: str) -> list:
        """Return the states the cloud has for a device."""
        return copy.deepcopy(self.bridge.get_afero_device(device_id).states)

    def describe(self) -> dict[str, dict[str, Any]]:
        """Return the state and attributes of the main entities."""
        states = {name: self.hass.states.get(name) for name in self.entities}
        return {
            name: {"state": state.state} | plain(dict(state.attributes))
            for name, state in states.items()
        }

    def changes(self) -> list[str]:
        """Return what differs from the state after setup."""
        return [
            f"{name} {key}: {json.dumps(old.get(key))} -> {json.dumps(new.get(key))}"
            for name, new in self.describe().items()
            for old in [self.initial[name]]
            # An entity that is unavailable has no attributes
            for key in (
                ["state"]
                if new["state"] == STATE_UNAVAILABLE
                else sorted(old.keys() | new.keys())
            )
            if old.get(key) != new.get(key)
        ]

    async def settle(self) -> None:
        """Wait for the library and Home Assistant."""
        await self.bridge.async_block_until_done()
        await self.hass.async_block_till_done()

    async def run(self, action: Awaitable) -> list[str]:
        """Return what an action sent, raised and changed, then undo it."""
        self.sent.clear()
        raised = []
        try:
            await action
        except (HomeAssistantError, ValueError) as err:
            raised.append(f"raised {type(err).__name__}: {err}")
            # A failed event stays in the list and would raise again
            self.bridge._adhoc_tasks.clear()  # noqa: SLF001
        await self.settle()
        outcome = [*self.sent, *raised, *self.changes()]
        await poll(self.hass, self.bridge, self.raw)
        assert self.changes() == [], "The next poll restores the state in the cloud"
        return outcome

    def all_calls(self) -> Iterator[tuple[str, str, dict]]:
        """Yield every entity with every action it supports."""
        for name in self.entities:
            for service, data in calls(name.partition(".")[0], self.initial[name]):
                yield name, service, data

    def call(self, name: str, service: str, data: dict) -> Awaitable:
        """Run an action the way an automation does."""
        return self.hass.services.async_call(
            name.partition(".")[0],
            service,
            {ATTR_ENTITY_ID: name} | data,
            blocking=True,
        )


def cloud_changes(raw: list[dict]) -> Iterator[tuple[str, list[dict]]]:
    """Yield a payload with each device offline, and for every other state."""
    for index, device in enumerate(raw):
        changed = copy.deepcopy(raw)
        for state in changed[index]["state"]["values"]:
            if state["functionClass"] == "available":
                state["value"] = False
        yield f"cloud {device['id']} available=false", changed
        for place, state in enumerate(device["state"]["values"]):
            function = (state["functionClass"], state["functionInstance"])
            for definition in device["description"]["functions"]:
                if (
                    definition["functionClass"],
                    definition.get("functionInstance"),
                ) != function:
                    continue
                for value in other_states(definition, state["value"]):
                    changed = copy.deepcopy(raw)
                    changed[index]["state"]["values"][place]["value"] = value
                    name = "|".join(filter(None, function))
                    yield f"cloud {device['id']} {name}={json.dumps(value)}", changed


@pytest.mark.parametrize("dump", DUMPS)
async def test_actions(dump, mocked_entry, mocker, request):
    """Cloud updates and Home Assistant actions do what is committed."""
    if dump in ("fan-ZandraFan.json", "fan-ceiling-52133.json", "hs_data.json"):
        request.applymarker(
            pytest.mark.xfail(
                raises=ValueError,
                reason="aioafero 9.5.0 cannot read a fan speed of zero",
            )
        )
    hass, entry, bridge, raw = await setup_dump(mocked_entry, dump)
    recorder = Recorder(hass, entry, bridge, raw, mocker)
    steps = [
        (title, await recorder.run(poll(hass, bridge, changed)))
        for title, changed in cloud_changes(raw)
    ]
    # Most functions belong to a sensor or setting instead
    lines = [line for title, outcome in steps if outcome for line in (title, *outcome)]
    for name, service, data in recorder.all_calls():
        outcome = await recorder.run(recorder.call(name, service, data))
        lines.append(f"call {name} {service} {json.dumps(data)}")
        lines += outcome or ["nothing"]
        if not outcome and not data and service in OPPOSITES:
            # It is already in that state, so start from the other one
            lines.append(f"call {name} {service} after {OPPOSITES[service]}")
            await recorder.call(name, OPPOSITES[service], {})
            await recorder.settle()
            lines += await recorder.run(recorder.call(name, service, {}))
    actual = [
        line if line.startswith(("cloud ", "call ")) else f"  {line}" for line in lines
    ]
    path = (ACTIONS_DIR / dump).with_suffix(".txt")
    if UPDATE:
        ACTIONS_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(f"{line}\n" for line in actual))
        return
    assert actual == path.read_text().splitlines()


def test_every_dump_is_recorded():
    """A new dump needs a recording, and a removed one leaves none."""
    assert {path.stem for path in ACTIONS_DIR.glob("*.txt")} == {
        dump.removesuffix(".json") for dump in DUMPS
    }


@pytest.mark.parametrize("dump", DUMPS)
async def test_refused_action_changes_nothing(dump, mocked_entry, mocker):
    """An entity does not pretend that the cloud took a command."""
    hass, entry, bridge, raw = await setup_dump(mocked_entry, dump)
    recorder = Recorder(hass, entry, bridge, raw, mocker)
    recorder.status = 400
    for name, service, data in recorder.all_calls():
        outcome = await recorder.run(recorder.call(name, service, data))
        assert [
            line for line in outcome if not line.startswith(("sent", "raised"))
        ] == []


@pytest.mark.parametrize("dump", ["light-a21.json", "door-lock-TBD.json"])
async def test_connection_error_is_reported(dump, mocked_entry, mocker):
    """The user sees that an action did not get through."""
    hass, entry, bridge, raw = await setup_dump(mocked_entry, dump)
    recorder = Recorder(hass, entry, bridge, raw, mocker)
    mocker.patch.object(bridge, "request", side_effect=aiohttp.ClientError("offline"))
    name = recorder.entities[0]
    service = {"light": "turn_off", "lock": "unlock"}[name.partition(".")[0]]
    with pytest.raises(HomeAssistantError, match="offline"):
        await recorder.call(name, service, {})
    assert recorder.changes() == []


@pytest.mark.parametrize("dump", DUMPS)
async def test_restart(dump, mocked_entry):
    """Unloading and setting up again gives the same entities."""
    hass, entry, bridge, _ = await setup_dump(mocked_entry, dump)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert not any(ctrl.subscribers["*"] for ctrl in bridge.controllers)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert describe_entities(hass, entry) == load_entities(dump)


@pytest.mark.parametrize("dump", DUMPS)
async def test_device_leaves_and_returns(dump, mocked_entry):
    """A device removed from the account goes away, and comes back complete."""
    hass, entry, bridge, raw = await setup_dump(mocked_entry, dump)
    await poll(hass, bridge, [])
    left = describe_entities(hass, entry)
    assert {name.partition(".")[0] for name in left} == {"button"}
    await poll(hass, bridge, raw)
    assert describe_entities(hass, entry) == load_entities(dump)
