"""The Paprika integration."""

from __future__ import annotations

import logging
from datetime import timedelta

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .api import PaprikaApi
from .const import (
    CONF_RECIPE_PHOTOS,
    CONF_RECIPE_SEARCH,
    DEFAULT_RECIPE_PHOTOS,
    DEFAULT_RECIPE_SEARCH,
    DOMAIN,
)
from .coordinator import PaprikaCoordinator
from .data import PaprikaConfigEntry, PaprikaRuntimeData
from .library import RecipeLibrary, library_store
from .photos import PaprikaPhotoView, RecipePhotos, async_remove_photos
from .services import async_setup_services

_PLATFORMS: list[Platform] = [Platform.CALENDAR, Platform.TODO]


LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the integration's actions."""
    async_setup_services(hass)
    hass.http.register_view(PaprikaPhotoView())
    return True


async def async_setup_entry(hass: HomeAssistant, entry: PaprikaConfigEntry) -> bool:
    """Set up Paprika from a config entry."""

    coordinator = PaprikaCoordinator(
        hass=hass,
        logger=LOGGER,
        name=DOMAIN,
        update_interval=timedelta(minutes=15),
    )

    token = entry.data["token"]
    client = PaprikaApi(token)
    library = None
    photos = None
    if entry.options.get(CONF_RECIPE_SEARCH, DEFAULT_RECIPE_SEARCH):
        library = RecipeLibrary(hass, entry, client)
        await library.async_load()
    else:
        # Search was turned off (or never on): don't leave a saved library behind.
        await library_store(hass, entry.entry_id).async_remove()
    if library is not None and entry.options.get(CONF_RECIPE_PHOTOS, DEFAULT_RECIPE_PHOTOS):
        photos = RecipePhotos(hass, entry.entry_id, client, library)
        await photos.async_load()
        library.photos = photos
    else:
        await async_remove_photos(hass, entry.entry_id)
    entry.runtime_data = PaprikaRuntimeData(
        client=client, coordinator=coordinator, library=library, photos=photos
    )

    # https://developers.home-assistant.io/docs/integration_fetching_data#coordinated-single-api-poll-for-data-for-all-entities
    await coordinator.async_config_entry_first_refresh()

    await hass.config_entries.async_forward_entry_setups(entry, _PLATFORMS)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: PaprikaConfigEntry) -> bool:
    """Unload a config entry."""
    await entry.runtime_data.client.async_close()
    return await hass.config_entries.async_unload_platforms(entry, _PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: PaprikaConfigEntry) -> None:
    """Delete the saved recipe library and photos along with the entry."""
    await library_store(hass, entry.entry_id).async_remove()
    await async_remove_photos(hass, entry.entry_id)
