"""The recipe library behind recipe search: every recipe, kept current and saved."""

from __future__ import annotations

import asyncio
from datetime import datetime
import logging
from typing import TYPE_CHECKING, Any

import aiohttp
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .api import Category, PaprikaApi, Recipe, RecipeID
    from .data import PaprikaConfigEntry
    from .photos import RecipePhotos

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1

# Seconds between recipe requests while syncing the library: about 60 a minute, well
# under the ~300 a minute that got a commenter on the community API notes blocked.
FETCH_PAUSE = 1.0

# The fields saved to disk: what search, get_recipe and calendar recipes use.
# Photos and nutrition are left out to keep the file small.
SAVED_FIELDS = (
    "uid",
    "hash",
    "name",
    "description",
    "ingredients",
    "directions",
    "notes",
    "servings",
    "prep_time",
    "cook_time",
    "total_time",
    "prep_minutes",
    "cook_minutes",
    "total_minutes",
    "source",
    "source_url",
    "categories",
    "rating",
    "in_trash",
    "on_favorites",
)


def library_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.recipes")


class RecipeLibrary:
    """Every recipe in the account, for the search actions.

    The first sync fetches each recipe once, in the background so setup isn't held
    up. It is saved to Home Assistant's storage, so after a restart only recipes
    that changed are fetched. A sync runs when the `recipes` or `categories`
    sync/status counter has moved since the last complete one.
    """

    def __init__(self, hass: HomeAssistant, entry: PaprikaConfigEntry, client: PaprikaApi) -> None:
        self._hass = hass
        self._entry = entry
        self._client = client
        self._store = library_store(hass, entry.entry_id)
        self.categories: list[Category] = []
        self.ready = False
        self._synced_at: dict[str, int] | None = None
        # When the last complete sync finished (UTC), or None before the first one.
        self.last_synced: datetime | None = None
        self._task: asyncio.Task | None = None
        # Set when Recipe photos is on: stale photos are removed after each sync.
        self.photos: RecipePhotos | None = None

    @property
    def recipes(self) -> dict[RecipeID, Recipe]:
        return self._client.library

    @property
    def syncing(self) -> bool:
        return self._task is not None and not self._task.done()

    async def async_load(self) -> None:
        """Start from the saved library, if there is one."""
        try:
            saved = await self._store.async_load()
        except Exception:
            _LOGGER.exception("Could not read the saved recipe library, fetching it again")
            return
        if not saved:
            return
        self._client.seed_library(saved.get("recipes") or {})
        self.categories = saved.get("categories") or []
        self._synced_at = saved.get("synced_at")
        self.last_synced = dt_util.parse_datetime(saved.get("last_synced") or "")
        self.ready = True

    def async_schedule_sync(self, status: dict[str, int], force: bool = False) -> None:
        """Sync in the background if recipes or categories changed since the last sync.

        `force` syncs even when the counters haven't moved (the sync_recipes action).
        Only recipes whose hash changed are fetched either way.
        """
        counters = {key: status.get(key) for key in ("recipes", "categories")}
        if self.syncing or (counters == self._synced_at and not force):
            return
        self._task = self._entry.async_create_background_task(
            self._hass, self._async_sync(counters), name=f"{DOMAIN} recipe library sync"
        )

    async def _async_sync(self, counters: dict[str, Any]) -> None:
        try:
            categories = _valid_categories(await self._client.get_categories())
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.warning("Could not fetch recipe categories, keeping the last ones: %s", err)
            categories, complete = self.categories, False
        else:
            complete = True
        try:
            _, recipes_complete = await self._client.get_library(pause=FETCH_PAUSE)
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.warning("Could not update the recipe library: %s", err)
            return
        self.categories = categories
        if not (complete and recipes_complete):
            # Left unrecorded, so the next poll tries again.
            return
        self._synced_at = counters
        self.last_synced = dt_util.utcnow()
        self.ready = True
        _LOGGER.debug("Recipe library synced: %s recipes", len(self.recipes))
        await self._store.async_save(
            {
                "synced_at": counters,
                "last_synced": self.last_synced.isoformat(),
                "categories": self.categories,
                "recipes": {
                    uid: {k: recipe.get(k) for k in SAVED_FIELDS}
                    for uid, recipe in self.recipes.items()
                },
            }
        )
        if self.photos is not None:
            await self.photos.async_prune()


def _valid_categories(categories: list[Any]) -> list[Category]:
    """Categories with a uid and name. Unverified: the category shape isn't documented,
    so a record without them is skipped rather than breaking search.
    """
    valid = []
    for category in categories:
        if isinstance(category, dict) and category.get("uid") and category.get("name"):
            valid.append(category)
        else:
            _LOGGER.warning("Skipping recipe category without a uid and name: %s", category)
    return valid
