"""Test the integration between Home Assistant Switches and Afero devices."""

import copy

from aioafero import AferoState
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest

from custom_components.hubspace import const
from custom_components.hubspace.device import get_device_by_identifier, is_valid_mac

from .utils import create_devices_from_data, hs_raw_from_dump, modify_state

fan_zandra = create_devices_from_data("fan-ZandraFan.json")
device_light = create_devices_from_data("light-a21.json")


@pytest.fixture
async def mocked_entity(mocked_entry):
    """Initialize a device and register it within Home Assistant."""
    hass, entry, bridge = mocked_entry
    await bridge.generate_devices_from_data([fan_zandra])
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    yield hass, entry, bridge
    await bridge.close()


@pytest.mark.asyncio
async def test_async_setup_entry(mocked_entry):
    """Ensure parent devices are properly discovered and registered with Home Assistant."""
    try:
        hass, entry, bridge = mocked_entry
        await bridge.generate_devices_from_data(fan_zandra)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        device_reg = dr.async_get(hass)
        device = get_device_by_identifier(
            device_reg,
            (const.DOMAIN, "2a3572cb-3fbf-4094-846e-f2ebcb10521a"),
            entry.entry_id,
        )
        assert device is not None
        assert device.name == "friendly-device-2"
        assert device.model == "Zandra"
        assert device.manufacturer == "Hampton Bay"
        assert device.sw_version == "1.0.0"
        assert device.connections == {
            (dr.CONNECTION_NETWORK_MAC, "abbc66b9-d102-4404-9b14-f7d62fec1d2c"),
            (dr.CONNECTION_BLUETOOTH, "cb948b76-713f-4a20-8ad4-2abc97b402c8"),
        }
    finally:
        await bridge.close()


@pytest.mark.asyncio
async def test_async_setup_entry_no_sw(mocked_entry):
    """Ensure parent devices are properly discovered and registered with Home Assistant."""
    try:
        hass, entry, bridge = mocked_entry
        await bridge.generate_devices_from_data(device_light)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        device_reg = dr.async_get(hass)
        device = get_device_by_identifier(
            device_reg,
            (const.DOMAIN, "30a2df8c-109b-42c2-aed6-a6b30c565f8f"),
            entry.entry_id,
        )
        assert device is not None
        assert device.name == "friendly-device-53"
        assert device.model == "A21 Color CCT Light"
        assert device.manufacturer == "Ecosmart"
        assert device.sw_version is None
        assert device.connections == {
            (dr.CONNECTION_NETWORK_MAC, "b31d2f3f-86f6-4e7e-b91b-4fbc161d410d"),
            (dr.CONNECTION_BLUETOOTH, "9c70c759-1d54-4f61-a067-bb4294bef7ae"),
        }
    finally:
        await bridge.close()


@pytest.mark.asyncio
async def test_add_new_device(mocked_entry):
    """Ensure newly added devices are properly discovered and registered with Home Assistant."""
    hass, entry, bridge = mocked_entry
    assert len(bridge.devices.items) == 0
    # Register callbacks
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert len(bridge.devices.subscribers) > 0
    assert len(bridge.devices.subscribers["*"]) > 0
    # Now generate update event by emitting the json we've sent as incoming event
    afero_data = hs_raw_from_dump("fan-ZandraFan.json")
    await bridge.generate_events_from_data(afero_data)
    await bridge.async_block_until_done()
    await hass.async_block_till_done()
    assert len(bridge.devices.items) == 1
    await hass.async_block_till_done()
    device_reg = dr.async_get(hass)
    device = get_device_by_identifier(
        device_reg,
        (const.DOMAIN, "2a3572cb-3fbf-4094-846e-f2ebcb10521a"),
        entry.entry_id,
    )
    assert device is not None


@pytest.mark.asyncio
async def test_remove_existing_device(mocked_entry):
    """Ensure devices are properly removed from Home Assistant."""
    try:
        hass, entry, bridge = mocked_entry
        await bridge.generate_devices_from_data(fan_zandra)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        device_reg = dr.async_get(hass)
        device = get_device_by_identifier(
            device_reg,
            (const.DOMAIN, "2a3572cb-3fbf-4094-846e-f2ebcb10521a"),
            entry.entry_id,
        )
        assert device is not None
        # Poll when the device is missing
        await bridge.generate_events_from_data([])
        await bridge.async_block_until_done()
        await hass.async_block_till_done()
        assert len(bridge.devices.items) == 0
        await hass.async_block_till_done()
        device_reg = dr.async_get(hass)
        device = get_device_by_identifier(
            device_reg,
            (const.DOMAIN, "2a3572cb-3fbf-4094-846e-f2ebcb10521a"),
            entry.entry_id,
        )
        assert device is None
    finally:
        await bridge.close()


@pytest.mark.asyncio
async def test_remove_on_startup(mocked_entry):
    """Ensure previously tracked devices are properly removed from Home Assistant."""
    hass, entry, bridge = mocked_entry
    device_reg = dr.async_get(hass)
    device_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(const.DOMAIN, "cool-beans")},
        name="name",
    )
    await hass.config_entries.async_setup(entry.entry_id)
    device = get_device_by_identifier(
        device_reg, (const.DOMAIN, "cool-beans"), entry.entry_id
    )
    assert device is None


def _ble_only_lock(index: int, ble_mac: str):
    """Build a Bluetooth-only lock that reports its Wi-Fi MAC as "none"."""
    lock = copy.deepcopy(create_devices_from_data("door-lock-TBD.json")[0])
    lock.id = f"lock-{index}-child"
    lock.device_id = f"lock-{index}"
    lock.friendly_name = f"Lock {index}"
    for func_class, value in (
        ("wifi-mac-address", "none"),
        ("ble-mac-address", ble_mac),
    ):
        modify_state(
            lock,
            AferoState(functionClass=func_class, functionInstance=None, value=value),
        )
    return lock


ble_locks = [
    _ble_only_lock(1, "aa:bb:cc:dd:ee:01"),
    _ble_only_lock(2, "aa:bb:cc:dd:ee:02"),
]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, False),
        ("", False),
        ("none", False),
        ("aa:bb:cc:dd:ee:ff", True),
    ],
)
def test_is_valid_mac(value, expected):
    """Placeholder MACs are not used as connections."""
    assert is_valid_mac(value) is expected


@pytest.mark.asyncio
async def test_ble_only_devices_not_merged(mocked_entry):
    """Bluetooth-only devices reporting a Wi-Fi MAC of "none" stay separate (#285)."""
    try:
        hass, entry, bridge = mocked_entry
        await bridge.generate_devices_from_data(copy.deepcopy(ble_locks))
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        device_reg = dr.async_get(hass)
        lock_1 = get_device_by_identifier(
            device_reg, (const.DOMAIN, "lock-1"), entry.entry_id
        )
        lock_2 = get_device_by_identifier(
            device_reg, (const.DOMAIN, "lock-2"), entry.entry_id
        )
        assert lock_1 is not None
        assert lock_2 is not None
        assert lock_1.id != lock_2.id
        assert lock_1.connections == {(dr.CONNECTION_BLUETOOTH, "aa:bb:cc:dd:ee:01")}
        assert lock_2.connections == {(dr.CONNECTION_BLUETOOTH, "aa:bb:cc:dd:ee:02")}
    finally:
        await bridge.close()


@pytest.mark.asyncio
async def test_merged_devices_repaired(mocked_entry):
    """An entry merged by an older version is split, keeping its entity IDs.

    The merged entry holds both locks, named after the last one registered.
    It keeps the device it is named after, and each lock's entities end up on
    their own device.
    """
    try:
        hass, entry, bridge = mocked_entry
        device_reg = dr.async_get(hass)
        merged = device_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(const.DOMAIN, "lock-1"), (const.DOMAIN, "lock-2")},
            connections={
                (dr.CONNECTION_NETWORK_MAC, "none"),
                (dr.CONNECTION_BLUETOOTH, "aa:bb:cc:dd:ee:01"),
                (dr.CONNECTION_BLUETOOTH, "aa:bb:cc:dd:ee:02"),
            },
            name="Lock 2",
        )
        await bridge.generate_devices_from_data(copy.deepcopy(ble_locks))
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        lock_1 = get_device_by_identifier(
            device_reg, (const.DOMAIN, "lock-1"), entry.entry_id
        )
        lock_2 = get_device_by_identifier(
            device_reg, (const.DOMAIN, "lock-2"), entry.entry_id
        )
        assert lock_2.id == merged.id
        assert lock_1.id != merged.id
        assert lock_2.identifiers == {(const.DOMAIN, "lock-2")}
        assert lock_2.connections == {(dr.CONNECTION_BLUETOOTH, "aa:bb:cc:dd:ee:02")}
        assert lock_1.connections == {(dr.CONNECTION_BLUETOOTH, "aa:bb:cc:dd:ee:01")}
        entity_reg = er.async_get(hass)
        for device in (lock_1, lock_2):
            entities = er.async_entries_for_device(entity_reg, device.id)
            assert entities
            assert {e.domain for e in entities} >= {"lock"}
        assert hass.states.get("lock.lock_1") is not None
        assert hass.states.get("lock.lock_2") is not None
    finally:
        await bridge.close()
