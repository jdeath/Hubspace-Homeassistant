"""Handles Hubspace top-level `device` mapping to Home Assistant device."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

from aioafero import EventType
from aioafero.v1 import AferoBridgeV1, DeviceController
from aioafero.v1.models import Device
from homeassistant.const import CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr

from .const import DOMAIN

if TYPE_CHECKING:
    from .bridge import HubspaceBridge  # pragma: nocover

_MAC_CONNECTION_TYPES = frozenset({dr.CONNECTION_NETWORK_MAC, dr.CONNECTION_BLUETOOTH})


def is_valid_mac(value: str | None) -> bool:
    """Return True if the value can identify a device's radio.

    Bluetooth-only devices, such as Defiant keypad deadbolts, report their
    ``wifi-mac-address`` as "none". Home Assistant matches devices on shared
    connections, so registering it would merge every such device into one
    entry (#285).
    """
    return bool(value) and value != "none"


def get_connections(hs_device: Device) -> set[tuple[str, str]]:
    """Build the device registry connections for a Hubspace device."""
    connections = set()
    if is_valid_mac(hs_device.device_information.wifi_mac):
        connections.add(
            (
                dr.CONNECTION_NETWORK_MAC,
                dr.format_mac(hs_device.device_information.wifi_mac),
            )
        )
    if is_valid_mac(hs_device.device_information.ble_mac):
        connections.add((dr.CONNECTION_BLUETOOTH, hs_device.device_information.ble_mac))
    return connections


@callback
def repair_merged_devices(
    dev_reg: dr.DeviceRegistry,
    config_entry_id: str,
    hs_devices: list[Device],
) -> None:
    """Undo merges caused by placeholder MAC connections.

    A merged entry carries the identifiers of several Hubspace devices. Keep
    the one whose name matches the entry (else the first), and drop the
    others, along with the placeholder connections and the dropped devices' own
    addresses, which would otherwise match them back to this entry. The next
    registration then creates a separate entry for each dropped device, and
    its entities move there when they are added. Entity IDs are tied to unique
    IDs and are kept. Run before devices are registered.
    """
    by_id = {
        hs_device.device_information.parent_id: hs_device for hs_device in hs_devices
    }
    for device in dr.async_entries_for_config_entry(dev_reg, config_entry_id):
        bad_connections = {
            conn
            for conn in device.connections
            if conn[0] in _MAC_CONNECTION_TYPES and not is_valid_mac(conn[1])
        }
        ours = sorted(
            ident
            for ident in device.identifiers
            if ident[0] == DOMAIN and ident[1] in by_id
        )
        if not bad_connections and len(ours) <= 1:
            continue
        drop: set[tuple[str, str]] = set()
        if len(ours) > 1:
            keep = next(
                (
                    ident
                    for ident in ours
                    if by_id[ident[1]].device_information.name == device.name
                ),
                ours[0],
            )
            drop = set(ours) - {keep}
            for ident in drop:
                bad_connections |= get_connections(by_id[ident[1]])
        dev_reg.async_update_device(
            device.id,
            new_identifiers=device.identifiers - drop,
            new_connections=device.connections - bad_connections,
        )


def get_device_by_identifier(
    device_reg: dr.DeviceRegistry,
    identifier: tuple[str, str],
    config_entry_id: str,
) -> dr.DeviceEntry | None:
    """Look up a device by identifier, scoped to a config entry when supported.

    Home Assistant 2026.8+ deprecates ``async_get_device`` because identifiers
    are only unique per config entry. Prefer the scoped lookup; fall back on
    2026.7 which does not yet expose ``async_get_device_by_identifier``.
    """
    getter = getattr(device_reg, "async_get_device_by_identifier", None)
    if getter is not None:
        return getter(identifier, config_entry_id)
    return device_reg.async_get_device(identifiers={identifier})


async def async_setup_devices(bridge: HubspaceBridge):
    """Manage setup of devices."""
    entry = bridge.config_entry
    hass = bridge.hass
    api: AferoBridgeV1 = bridge.api
    dev_reg = dr.async_get(hass)
    dev_controller: DeviceController = api.devices

    @callback
    def add_device(hs_device: Device) -> dr.DeviceEntry:
        """Register a Hubspace device in device registry."""
        return dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, hs_device.device_information.parent_id)},
            name=hs_device.device_information.name,
            model=hs_device.device_information.model
            or hs_device.device_information.default_name,
            manufacturer=hs_device.device_information.manufacturer,
            connections=get_connections(hs_device),
            sw_version=hs_device.device_information.version_data.get(
                "applicationVersionString"
            )
            if hs_device.device_information.version_data
            else None,
        )

    @callback
    def remove_device(device_id: str) -> None:
        """Remove device from registry."""
        if device := get_device_by_identifier(
            dev_reg, (DOMAIN, device_id), entry.entry_id
        ):
            # note: removal of any underlying entities is handled by core
            dev_reg.async_remove_device(device.id)

    @callback
    def handle_device_event(evt_type: EventType, hs_device: Device) -> None:
        """Handle event from Device controller."""
        if evt_type == EventType.RESOURCE_DELETED:
            with contextlib.suppress(KeyError, AttributeError):
                remove_device(hs_device.device_information.parent_id)
        elif evt_type == EventType.RESOURCE_ADDED:
            add_device(hs_device)

    repair_merged_devices(dev_reg, entry.entry_id, list(dev_controller))

    # create/update all current devices found in controllers
    known_devices = [add_device(hs_device) for hs_device in dev_controller]

    # Create the hub device
    hub_device = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, bridge.config_entry.data[CONF_USERNAME])},
        name=f"Hubspace API - {bridge.config_entry.data[CONF_USERNAME]}",
        model="cloud",
        manufacturer="Hubspace",
    )
    known_devices.append(hub_device)

    # Check for nodes that no longer exist and remove them
    for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        if device not in known_devices:
            dev_reg.async_remove_device(device.id)

    # add listener for updates on Hubspace controllers
    entry.async_on_unload(dev_controller.subscribe(handle_device_event))
