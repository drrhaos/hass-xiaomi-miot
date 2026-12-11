"""Support calendar entity for Xiaomi Miot."""
from homeassistant.components.calendar import DOMAIN as ENTITY_DOMAIN

from . import (
    DOMAIN,
    XIAOMI_CONFIG_SCHEMA as PLATFORM_SCHEMA,  # noqa: F401
    HassEntry,
    async_setup_config_entry,
)


async def async_setup_entry(hass, config_entry, async_add_entities):
    # The entities are added by the vacuum, see `vacuum_schedule_calendar.py`.
    HassEntry.init(hass, config_entry).new_adder(ENTITY_DOMAIN, async_add_entities)
    await async_setup_config_entry(hass, config_entry, async_setup_platform, async_add_entities, ENTITY_DOMAIN)


async def async_setup_platform(hass, config, async_add_entities, discovery_info=None):
    hass.data[DOMAIN]['add_entities'][ENTITY_DOMAIN] = async_add_entities
