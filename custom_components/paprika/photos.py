"""Recipe photos, kept in Home Assistant and served to its own pages.

Opt-in with the Recipe photos option (needs Recipe search). A recipe's photo is
fetched the first time something asks for it: the recipe is fetched fresh from
Paprika for its current `photo_url` (we don't rely on an old link still working),
the picture is downloaded once and saved under `<config>/paprika_photos/<entry_id>/`,
named after the recipe's uid and hash. A changed recipe gets a new file; files for
recipes that changed or were deleted are removed after each library sync.

Fetches go one at a time with `FETCH_PAUSE` between them, like the library sync,
so a page full of thumbnails can't make a burst of Paprika requests.

Action responses carry each recipe's `photo` as a signed Home Assistant path
(`/api/paprika/photo/<entry_id>/<uid>?authSig=...`, valid for `SIGN_HOURS`), so an
<img> on a Home Assistant page can load it without an auth header.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from http import HTTPStatus
import logging
from pathlib import Path
import re
import shutil
import time
from typing import TYPE_CHECKING

import aiohttp
from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.auth import async_sign_path
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .api import PaprikaApi, Recipe
    from .library import RecipeLibrary

_LOGGER = logging.getLogger(__name__)

PHOTO_URL = "/api/paprika/photo/{entry_id}/{uid}"
SIGN_HOURS = 24
FETCH_PAUSE = 1.0
MAX_BYTES = 10 * 1024 * 1024
DOWNLOAD_TIMEOUT = 20
NO_PHOTO = "none"
_UID = re.compile(r"[A-Za-z0-9-]{1,64}")
_FILE = re.compile(
    r"(?P<uid>[A-Za-z0-9-]{1,64})-(?P<hash>[A-Za-z0-9]{1,128})\.(?P<kind>jpg|png|webp|gif|none)"
)
_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}
_CONTENT = {kind: content for content, kind in _TYPES.items()}


def photos_folder(hass: HomeAssistant, entry_id: str) -> Path:
    return Path(hass.config.path("paprika_photos", entry_id))


async def async_remove_photos(hass: HomeAssistant, entry_id: str) -> None:
    """Delete an entry's saved photos (photos turned off, or the entry removed)."""
    await hass.async_add_executor_job(shutil.rmtree, photos_folder(hass, entry_id), True)


class RecipePhotos:
    """One account's saved photos."""

    def __init__(
        self, hass: HomeAssistant, entry_id: str, client: PaprikaApi, library: RecipeLibrary
    ) -> None:
        self._hass = hass
        self._entry_id = entry_id
        self._client = client
        self._library = library
        self._folder = photos_folder(hass, entry_id)
        # (uid, recipe hash) -> file kind ("jpg"..., or "none" for a recipe without a photo)
        self._known: dict[tuple[str, str], str] = {}
        self._lock = asyncio.Lock()
        self._last_fetch = 0.0

    async def async_load(self) -> None:
        self._known = await self._hass.async_add_executor_job(self._scan)

    def _scan(self) -> dict[tuple[str, str], str]:
        known = {}
        if self._folder.is_dir():
            for file in self._folder.iterdir():
                if found := _FILE.fullmatch(file.name):
                    known[(found["uid"], found["hash"])] = found["kind"]
        return known

    def _key(self, recipe: Recipe) -> tuple[str, str] | None:
        recipe_hash = re.sub(r"[^A-Za-z0-9]", "", str(recipe.get("hash") or ""))[:128]
        return (recipe["uid"], recipe_hash) if recipe_hash else None

    def url(self, recipe: Recipe) -> str | None:
        """The signed path for a recipe's photo, or None when it's known to have none."""
        key = self._key(recipe)
        if key is None or self._known.get(key) == NO_PHOTO:
            return None
        return async_sign_path(
            self._hass,
            PHOTO_URL.format(entry_id=self._entry_id, uid=recipe["uid"]),
            timedelta(hours=SIGN_HOURS),
            use_content_user=True,
        )

    async def async_get(self, uid: str) -> tuple[Path, str] | None:
        """(file, content type) for a recipe's photo, fetching it the first time; None if none."""
        recipe = self._library.recipes.get(uid)
        if recipe is None or recipe.get("in_trash") or (key := self._key(recipe)) is None:
            return None
        if (kind := self._known.get(key)) is None:
            async with self._lock:
                if (kind := self._known.get(key)) is None:
                    kind = await self._async_fetch(uid, key)
        if kind is None or kind == NO_PHOTO:
            return None
        return self._folder / f"{key[0]}-{key[1]}.{kind}", _CONTENT[kind]

    async def _async_fetch(self, uid: str, key: tuple[str, str]) -> str | None:
        """Fetch and save one photo. None (and nothing saved) if it failed, so it's retried."""
        wait = self._last_fetch + FETCH_PAUSE - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_fetch = time.monotonic()
        try:
            fresh = await self._client.get_recipe(uid)
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.warning("Could not fetch recipe %s for its photo: %s", uid, err)
            return None
        link = fresh.get("photo_url")
        if not fresh.get("photo") or not isinstance(link, str) or not link.startswith("https://"):
            await self._async_save(key, NO_PHOTO, b"")
            return NO_PHOTO
        try:
            session = async_get_clientsession(self._hass)
            async with session.get(
                link, timeout=aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT)
            ) as response:
                if response.status != HTTPStatus.OK:
                    _LOGGER.warning(
                        "Could not download the photo for recipe %s: HTTP %s", uid, response.status
                    )
                    return None
                kind = _TYPES.get(response.content_type)
                body = await response.content.read(MAX_BYTES + 1)
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.warning("Could not download the photo for recipe %s: %s", uid, err)
            return None
        if kind is None or not body or len(body) > MAX_BYTES:
            _LOGGER.warning(
                "Skipped the photo for recipe %s: %s, %s bytes",
                uid,
                response.content_type,
                len(body),
            )
            return None
        await self._async_save(key, kind, body)
        return kind

    async def _async_save(self, key: tuple[str, str], kind: str, body: bytes) -> None:
        def write() -> None:
            self._folder.mkdir(parents=True, exist_ok=True)
            final = self._folder / f"{key[0]}-{key[1]}.{kind}"
            temporary = final.with_suffix(".tmp")
            temporary.write_bytes(body)
            temporary.replace(final)

        await self._hass.async_add_executor_job(write)
        self._known[key] = kind

    async def async_prune(self) -> None:
        """Remove photos of recipes that changed or were deleted (after a library sync)."""
        current = {key for r in self._library.recipes.values() if (key := self._key(r))}
        stale = [key for key in self._known if key not in current]
        if not stale:
            return
        files = [self._folder / f"{uid}-{h}.{self._known[(uid, h)]}" for uid, h in stale]
        for key in stale:
            self._known.pop(key, None)

        def remove() -> None:
            for file in files:
                file.unlink(missing_ok=True)

        await self._hass.async_add_executor_job(remove)


class PaprikaPhotoView(HomeAssistantView):
    """Serves saved recipe photos. Needs auth, which a signed path provides."""

    url = "/api/paprika/photo/{entry_id}/{uid}"
    name = "api:paprika:photo"
    requires_auth = True

    async def get(self, request: web.Request, entry_id: str, uid: str) -> web.StreamResponse:
        hass: HomeAssistant = request.app["hass"]
        entry = hass.config_entries.async_get_entry(entry_id)
        photos = getattr(getattr(entry, "runtime_data", None), "photos", None)
        if entry is None or entry.domain != DOMAIN or photos is None or not _UID.fullmatch(uid):
            return web.Response(status=HTTPStatus.NOT_FOUND)
        found = await photos.async_get(uid)
        if found is None:
            return web.Response(status=HTTPStatus.NOT_FOUND)
        path, content_type = found
        return web.FileResponse(
            path,
            headers={"Content-Type": content_type, "Cache-Control": "private, max-age=86400"},
        )
