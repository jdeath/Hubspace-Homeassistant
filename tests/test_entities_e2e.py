r"""End-to-end check of every entity, from the cloud payload to Home Assistant.

``tests/data/entities/`` holds the entities each device dump produces: registry
entry, state and attributes. The tests compare a real setup with those files and
then push a new value through every sensor, binary sensor, number and select.

After an intended change, regenerate the files and review the diff. Every changed
line is something users can see::

    UPDATE_ENTITIES=1 uv run tox -e <pyXXX-haYYYYMM> -- \
        tests/test_entities_e2e.py::test_entities
"""

import ast
import copy
from functools import lru_cache
import json
import os
from pathlib import Path
from typing import Any, NamedTuple

from aioafero.v1.controllers import security_system
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.helpers import entity_registry as er
import pytest

from .utils import dataclass_to_afero, hs_raw_from_dump

DUMPS_DIR = Path(__file__).parent / "device_dumps"
ENTITIES_DIR = Path(__file__).parent / "data" / "entities"
DUMPS = sorted(path.name for path in DUMPS_DIR.glob("*.json"))
UPDATE = bool(os.environ.get("UPDATE_ENTITIES"))
# These platforms render one library feature each.
FEATURE_PLATFORMS = ("binary_sensor", "number", "select", "sensor")
PANEL_SENSOR_KEYS = {"chirpMode", "triggerType", "bypassType", "tampered", "triggered"}


class Case(NamedTuple):
    """One entity that renders one cloud function."""

    dump: str
    entity_id: str
    metadevice: str
    function: tuple[str, str | None]

    @property
    def platform(self) -> str:
        """Return the entity platform."""
        return self.entity_id.partition(".")[0]


@lru_cache
def load_entities(dump: str) -> dict[str, dict[str, Any]]:
    """Return the committed entities of a dump. Shared: do not modify it."""
    path = ENTITIES_DIR / dump
    return json.loads(path.read_text()) if path.exists() else {}


def plain(value: Any) -> Any:
    """Convert attributes to JSON data that does not depend on set ordering."""
    if isinstance(value, dict):
        return {str(key): plain(val) for key, val in sorted(value.items())}
    if isinstance(value, list | tuple | set | frozenset):
        return sorted((plain(item) for item in value), key=str)
    return json.loads(json.dumps(value, default=str))


def describe_entities(hass, entry) -> dict[str, dict[str, Any]]:
    """Return what a user sees of every entity of the config entry."""
    registry = er.async_get(hass)
    described = {}
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        state = hass.states.get(item.entity_id)
        described[item.entity_id] = {
            "unique_id": item.unique_id,
            "entity_category": plain(item.entity_category),
            "disabled_by": plain(item.disabled_by),
            "state": state.state if state else None,
            "attributes": plain(dict(state.attributes)) if state else None,
        }
    return dict(sorted(described.items()))


def split_unique_id(platform: str, unique_id: str) -> tuple[str, tuple]:
    """Return the resource id and (functionClass, functionInstance) of an entity."""
    resource_id, _, key = unique_id.partition(".")
    if platform in ("number", "select"):
        return resource_id, ast.literal_eval(key)
    function_class, _, instance = key.partition("|")
    return resource_id, (
        function_class,
        None if instance in ("", "None") else instance,
    )


def feature_cases(*platforms: str) -> list[Case]:
    """Return the committed entities whose value is one state in the dump."""
    cases = []
    for dump in DUMPS:
        for entity_id, entity in load_entities(dump).items():
            platform = entity_id.partition(".")[0]
            if platform not in platforms:
                continue
            resource_id, function = split_unique_id(platform, entity["unique_id"])
            # Panel sensors are built from one object, see test_security_sensor_*.
            if "-sensor-" in resource_id or function[0] in PANEL_SENSOR_KEYS:
                continue
            # Metadevice ids are UUIDs; split clones append to them.
            cases.append(Case(dump, entity_id, resource_id[:36], function))
    return cases


def case_id(case: Case) -> str:
    """Return a readable test id."""
    return f"{case.dump.removesuffix('.json')}-{case.entity_id}"


def raw_device(raw: list[dict], case: Case) -> dict:
    """Return the discovery entry that feeds an entity."""
    return next(device for device in raw if device["id"] == case.metadevice)


def raw_state(device: dict, function: tuple[str, str | None]) -> dict:
    """Return the state of one function in a discovery entry."""
    return next(
        state
        for state in device["state"]["values"]
        if (state["functionClass"], state["functionInstance"]) == function
    )


def other_value(device: dict, function: tuple[str, str | None]) -> Any:
    """Return a different value the dump says the function can take."""
    current = raw_state(device, function)["value"]
    definition = next(
        (
            func
            for func in device["description"]["functions"]
            if (func["functionClass"], func.get("functionInstance")) == function
        ),
        None,
    )
    if definition is None:
        # System states have no function definition.
        return current - 7 if function[0] == "wifi-rssi" else "not-connected"
    if definition["type"] == "numeric":
        limits = definition["values"][0]["range"]
        return limits["min"] if current != limits["min"] else limits["max"]
    return next(
        option["name"] for option in definition["values"] if option["name"] != current
    )


def online_raw(dump: str) -> list[dict]:
    """Return a dump as a discovery payload with every device online.

    Some dumps were captured offline, which would hide their values.
    """
    raw = hs_raw_from_dump(dump)
    set_available(raw, available=True)
    return raw


def set_available(raw: list[dict], *, available: bool) -> None:
    """Report every device in a payload as online or offline."""
    for device in raw:
        states = device["state"]["values"]
        # A few dumps lack the state entirely.
        states[:] = [s for s in states if s["functionClass"] != "available"]
        states.append(
            {
                "functionClass": "available",
                "functionInstance": None,
                "lastUpdateTime": 0,
                "value": available,
            }
        )


def has_unknown_bypass(raw: list[dict]) -> bool:
    """Tell if a sensor has a bypass type that aioafero 9.5.0 does not know."""
    return any(
        state["functionClass"] == "sensor-config"
        and state["value"]
        and state["value"]["security-sensor-config-v2"]["bypassType"] == 3
        for device in raw
        for state in device["state"]["values"]
    )


async def poll(hass, bridge, raw: list[dict]) -> None:
    """Process one REST poll and let Home Assistant settle."""
    if not hasattr(security_system, "mode_name") and has_unknown_bypass(raw):
        pytest.xfail("aioafero 9.5.0 drops every device of the account")
    await bridge.events.generate_events_from_data(copy.deepcopy(raw))
    await bridge.async_block_until_done()
    await hass.async_block_till_done()


async def setup(hass, entry) -> None:
    """Set up the integration."""
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def setup_dump(mocked_entry, dump: str):
    """Set up the integration with the devices of a dump."""
    hass, entry, bridge = mocked_entry
    # Controllers register their split callbacks in background jobs.
    await bridge.async_block_until_done()
    raw = online_raw(dump)
    await poll(hass, bridge, raw)
    await setup(hass, entry)
    return hass, entry, bridge, raw


def assert_shown(hass, case: Case, value: Any) -> None:
    """Check an entity shows a cloud value and is otherwise unchanged."""
    committed = load_entities(case.dump)[case.entity_id]
    state = hass.states.get(case.entity_id)
    if case.platform == "binary_sensor":
        # Every binary sensor in the dumps has two values, so a change flips it.
        assert state.state == {"on": "off", "off": "on"}[committed["state"]]
    elif case.platform == "number":
        assert float(state.state) == value
    elif case.function[0] == "output-voltage-switch":
        assert f"{state.state}V" == value
    else:
        assert state.state == str(value)
    assert plain(dict(state.attributes)) == committed["attributes"]


def test_every_dump_is_recorded():
    """A new dump needs committed entities, and a removed one leaves none."""
    assert {path.name for path in ENTITIES_DIR.glob("*.json")} == set(DUMPS)


@pytest.mark.parametrize("dump", DUMPS)
async def test_entities(dump, mocked_entry):
    """Setup creates exactly the committed entities."""
    hass, entry, _, _ = await setup_dump(mocked_entry, dump)
    actual = describe_entities(hass, entry)
    if UPDATE:
        ENTITIES_DIR.mkdir(parents=True, exist_ok=True)
        (ENTITIES_DIR / dump).write_text(json.dumps(actual, indent=2) + "\n")
        return
    expected = load_entities(dump)
    assert set(actual) == set(expected)
    for entity_id, entity in expected.items():
        assert actual[entity_id] == entity, f"{entity_id} changed"


@pytest.mark.parametrize("dump", DUMPS)
async def test_entities_added_after_setup(dump, mocked_entry):
    """Devices found after setup get the same entities as devices found before."""
    hass, entry, bridge = mocked_entry
    await setup(hass, entry)
    await poll(hass, bridge, online_raw(dump))
    assert describe_entities(hass, entry) == load_entities(dump)


@pytest.mark.parametrize("dump", DUMPS)
async def test_offline_device(dump, mocked_entry):
    """Every entity of an offline device is unavailable until it returns."""
    hass, entry, bridge, raw = await setup_dump(mocked_entry, dump)
    set_available(raw, available=False)
    await poll(hass, bridge, raw)
    states = {
        entity_id: entity["state"]
        for entity_id, entity in describe_entities(hass, entry).items()
        # Debug buttons have no device. Panel sensors report their own
        # availability and keep it when the panel goes offline.
        if not entity_id.startswith("button.") and "-sensor-" not in entity["unique_id"]
    }
    assert states == dict.fromkeys(states, "unavailable")
    set_available(raw, available=True)
    await poll(hass, bridge, raw)
    assert describe_entities(hass, entry) == load_entities(dump)


@pytest.mark.parametrize("case", feature_cases(*FEATURE_PLATFORMS), ids=case_id)
async def test_cloud_update_reaches_entity(case, mocked_entry, request):
    """A new value in a poll shows up on the entity."""
    if case.dump == "thermostat.json" and case.platform == "binary_sensor":
        request.applymarker(
            pytest.mark.xfail(
                reason="aioafero's ThermostatController never updates binary sensors"
            )
        )
    hass, _, bridge, raw = await setup_dump(mocked_entry, case.dump)
    device = raw_device(raw, case)
    value = other_value(device, case.function)
    raw_state(device, case.function)["value"] = value
    await poll(hass, bridge, raw)
    assert_shown(hass, case, value)


@pytest.mark.parametrize("case", feature_cases("number", "select"), ids=case_id)
async def test_service_call_reaches_cloud(case, mocked_entry, mocker):
    """Setting an entity sends one state to the cloud and updates the entity."""
    hass, _, bridge, raw = await setup_dump(mocked_entry, case.dump)
    value = other_value(raw_device(raw, case), case.function)
    sent = []

    async def cloud(method, url, **kwargs):
        assert method == "put"
        sent.extend(
            (url, state["functionClass"], state["functionInstance"], state["value"])
            for state in kwargs["json"]["values"]
        )
        response = mocker.AsyncMock()
        response.status = 200
        response.json.return_value = copy.deepcopy(kwargs["json"])
        return response

    # Use the real write path instead of the shortcut in the shared fixture.
    mocker.patch(
        "aioafero.v1.controllers.base.dataclass_to_afero", new=dataclass_to_afero
    )
    mocker.patch.object(bridge, "request", side_effect=cloud)
    service, field = {
        "number": ("set_value", "value"),
        "select": ("select_option", "option"),
    }[case.platform]
    await hass.services.async_call(
        case.platform,
        service,
        {ATTR_ENTITY_ID: case.entity_id, field: value},
        blocking=True,
    )
    await bridge.async_block_until_done()
    await hass.async_block_till_done()
    url = (
        "https://api2.afero.net/v1/accounts/mocked-account-id/"
        f"metadevices/{case.metadevice}/state"
    )
    assert sent == [(url, *case.function, value)]
    assert_shown(hass, case, value)
