"""Generic Hubspace Entity Model."""

from __future__ import annotations

from typing import Any

from aioafero.v1 import AferoController, AferoModelResource
from aioafero.v1.controllers.event import EventType
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity

from .bridge import HubspaceBridge
from .const import DOMAIN


def as_number(value: Any) -> float | None:
    """Return a value as a number, or None if it is something else.

    Home Assistant refuses an entity that should show a number but does not.
    """
    if isinstance(value, int | float):
        return value
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class HubspaceBaseEntity(Entity):  # pylint: disable=hass-enforce-class-module
    """Generic Entity Class for a Hubspace resource."""

    _attr_should_poll = False

    def __init__(
        self,
        bridge: HubspaceBridge,
        controller: AferoController,
        resource: AferoModelResource,
        instance: str | None | bool = False,
    ) -> None:
        """Initialize a generic Hubspace resource entity."""
        self.bridge = bridge
        self.controller = controller
        self.resource = resource
        self.logger = bridge.logger.getChild(resource.type.value)

        # Entity class attributes
        unique_id = f"{resource.id}.{instance}" if instance else resource.id
        self._attr_unique_id = unique_id or resource.id
        self._attr_has_entity_name = bool(self.resource.device_information.name)

        if instance is not False:
            self._attr_name = instance if instance else type(self.resource).__name__
        elif getattr(self.resource, "split", None) is not None:
            self._attr_name = self.resource.instance
        else:
            self._attr_name = None

        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self.resource.device_information.parent_id)},
        )

    async def async_added_to_hass(self) -> None:
        """Call when an entity is added."""
        self.async_on_remove(
            self.controller.subscribe(
                self.handle_event,
                id_filter=self.resource.id,
                event_filter=(EventType.RESOURCE_ADDED, EventType.RESOURCE_UPDATED),
            )
        )

    @property
    def available(self) -> bool:
        """Return entity availability."""
        # entities without a device attached should be always available
        if self.resource is None:
            return True
        return self.resource.available

    @callback
    def on_update(self) -> None:
        """Call on update event."""
        # a subclass can override this is required, but its probably
        # not needed

    @callback
    def handle_event(self, event_type: EventType, resource) -> None:
        """Handle status event for this resource (or it's parent)."""
        self.logger.debug("Received status update for %s", self.entity_id)
        # A part of a device that was gone for a while returns as a new object
        self.resource = resource
        self.on_update()
        self.async_write_ha_state()
