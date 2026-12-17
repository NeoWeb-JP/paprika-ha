"""The paprika.search_recipes, get_recipe, sync_recipes and trash_recipe actions."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import aiohttp

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
import voluptuous as vol

from .const import (
    DOMAIN,
    SERVICE_GET_RECIPE,
    SERVICE_SEARCH_RECIPES,
    SERVICE_SYNC_RECIPES,
    SERVICE_TRASH_RECIPE,
)
from .search import RecipeQuery, details, search, summary

if TYPE_CHECKING:
    from .data import PaprikaConfigEntry
    from .library import RecipeLibrary

ATTR_CONFIG_ENTRY_ID = "config_entry_id"
MAX_LIMIT = 50

SEARCH_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional("query", default=""): cv.string,
        vol.Optional("ingredients", default=[]): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional("category", default=""): cv.string,
        # None is allowed so a script can pass an optional time through unchanged.
        vol.Optional("max_total_minutes"): vol.Any(
            None, vol.All(vol.Coerce(int), vol.Range(min=1))
        ),
        vol.Optional("min_rating", default=0): vol.All(vol.Coerce(int), vol.Range(min=0, max=5)),
        vol.Optional("favourites_only", default=False): cv.boolean,
        vol.Optional("limit", default=10): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=MAX_LIMIT)
        ),
        vol.Optional("offset", default=0): vol.All(vol.Coerce(int), vol.Range(min=0)),
    }
)

SYNC_SCHEMA = vol.Schema({vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string})

TRASH_SCHEMA = vol.Schema(
    {vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string, vol.Required("uid"): cv.string}
)

GET_RECIPE_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
            vol.Exclusive("uid", "recipe"): cv.string,
            vol.Exclusive("name", "recipe"): cv.string,
        }
    ),
    cv.has_at_least_one_key("uid", "name"),
)


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    hass.services.async_register(
        DOMAIN,
        SERVICE_SEARCH_RECIPES,
        _async_search_recipes,
        schema=SEARCH_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_RECIPE,
        _async_get_recipe,
        schema=GET_RECIPE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SYNC_RECIPES,
        _async_sync_recipes,
        schema=SYNC_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_TRASH_RECIPE,
        _async_trash_recipe,
        schema=TRASH_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )


def _entry(call: ServiceCall) -> PaprikaConfigEntry:
    """The entry the call names, or the only loaded Paprika entry."""
    entry_id = call.data.get(ATTR_CONFIG_ENTRY_ID)
    if entry_id:
        entry = call.hass.config_entries.async_get_entry(entry_id)
        if not entry or entry.domain != DOMAIN or entry.state is not ConfigEntryState.LOADED:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="entry_not_found",
                translation_placeholders={"entry_id": entry_id},
            )
    else:
        entries = call.hass.config_entries.async_loaded_entries(DOMAIN)
        if not entries:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="no_loaded_entry"
            )
        if len(entries) > 1:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="choose_entry")
        entry = entries[0]
    return entry


def _library(call: ServiceCall) -> RecipeLibrary:
    """The library of the entry the call names, or of the only Paprika entry."""
    library = _entry(call).runtime_data.library
    if library is None:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="search_disabled")
    return library


def _library_state(library: RecipeLibrary) -> dict[str, Any]:
    return {
        "recipes": sum(not r.get("in_trash") for r in library.recipes.values()),
        # False until the first full sync: results may be missing recipes until then.
        "ready": library.ready,
        "last_synced": library.last_synced.isoformat() if library.last_synced else None,
        "syncing": library.syncing,
    }


async def _async_search_recipes(call: ServiceCall) -> dict[str, Any]:
    library = _library(call)
    query = RecipeQuery(
        text=call.data["query"],
        ingredients=call.data["ingredients"],
        category=call.data["category"],
        max_total_minutes=call.data.get("max_total_minutes"),
        min_rating=call.data["min_rating"],
        favourites_only=call.data["favourites_only"],
    )
    matches = search(library.recipes, library.categories, query)
    offset = call.data["offset"]
    return {
        "recipes": [
            _with_photo(call, summary(r, library.categories), r)
            for r in matches[offset : offset + call.data["limit"]]
        ],
        "total_matches": len(matches),
        "library": _library_state(library),
    }


async def _async_get_recipe(call: ServiceCall) -> dict[str, Any]:
    library = _library(call)
    recipes = [r for r in library.recipes.values() if not r.get("in_trash")]
    if uid := call.data.get("uid"):
        found = next((r for r in recipes if r["uid"] == uid), None)
    else:
        name = call.data["name"].strip().lower()
        found = next((r for r in recipes if (r.get("name") or "").strip().lower() == name), None)
        if found is None:
            # No exact name: take a single recipe whose name contains it, if only one does.
            partial = [r for r in recipes if name in (r.get("name") or "").lower()]
            found = partial[0] if len(partial) == 1 else None
    if found is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="recipe_not_found",
            translation_placeholders={"recipe": call.data.get("uid") or call.data["name"]},
        )
    return {
        "recipe": _with_photo(call, details(found, library.categories), found),
        "library": _library_state(library),
    }


async def _async_sync_recipes(call: ServiceCall) -> dict[str, Any]:
    """Check Paprika now and sync the library, without waiting for the next poll."""
    entry = _entry(call)
    library = entry.runtime_data.library
    if library is None:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="search_disabled")
    coordinator = entry.runtime_data.coordinator
    await coordinator.async_refresh()
    if coordinator.last_update_success:
        library.async_schedule_sync(coordinator.data.status, force=True)
    return {"library": _library_state(library)}


async def _async_trash_recipe(call: ServiceCall) -> dict[str, Any]:
    """Move one recipe to Paprika's trash. It can be restored from the Paprika app.

    Only a recipe the library holds, and not already in the trash, is sent, so a
    mistyped uid can't touch anything else.
    """
    entry = _entry(call)
    library = _library(call)
    uid = call.data["uid"]
    found = library.recipes.get(uid)
    if found is None or found.get("in_trash"):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="recipe_not_found",
            translation_placeholders={"recipe": uid},
        )
    try:
        saved = await entry.runtime_data.client.trash_recipe(uid)
    except (aiohttp.ClientError, TimeoutError) as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="trash_failed",
            translation_placeholders={"recipe": found.get("name") or uid, "error": str(err)},
        ) from err
    return {
        "trashed": {"uid": uid, "name": saved.get("name") or ""},
        "library": _library_state(library),
    }


def _with_photo(call: ServiceCall, result: dict[str, Any], recipe: Any) -> dict[str, Any]:
    """Add `photo` (a signed Home Assistant path, or None) when Recipe photos is on."""
    photos = _entry(call).runtime_data.photos
    if photos is not None:
        result["photo"] = photos.url(recipe)
    return result
