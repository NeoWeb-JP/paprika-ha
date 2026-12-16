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
from yarl import URL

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
NO_PHOTO = "nophoto"
RETRY_AFTER = 600  # seconds before a failed photo is tried again
_UID = re.compile(r"[A-Za-z0-9-]{1,64}")
_FILE = re.compile(
    r"(?P<uid>[A-Za-z0-9-]{1,64})-(?P<hash>[A-Za-z0-9]{1,128})\.(?P<kind>jpg|png|webp|gif|nophoto)"
)
# Version 1 wrote ".none" for any recipe whose photo link wasn't https, which may have been wrong.
_OLD_MARKER = re.compile(r"[A-Za-z0-9-]{1,64}-[A-Za-z0-9]{1,128}\.none")
_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}
_CONTENT = {kind: content for content, kind in _TYPES.items()}


def image_kind(start: bytes) -> str | None:
    """The image type from a file's first bytes, or None if it isn't one we serve."""
    if start.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if start.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if start.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if start[:4] == b"RIFF" and start[8:12] == b"WEBP":
        return "webp"
    return None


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
        self._failed: dict[tuple[str, str], float] = {}

    async def async_load(self) -> None:
        self._known = await self._hass.async_add_executor_job(self._scan)

    def _scan(self) -> dict[tuple[str, str], str]:
        known = {}
        if self._folder.is_dir():
            for file in self._folder.iterdir():
                if _OLD_MARKER.fullmatch(file.name):
                    file.unlink(missing_ok=True)
                elif found := _FILE.fullmatch(file.name):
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
        """Fetch and save one photo. None (and nothing saved) if it failed, so it's retried later."""
        if time.monotonic() < self._failed.get(key, 0):
            return None
        wait = self._last_fetch + FETCH_PAUSE - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_fetch = time.monotonic()
        try:
            fresh = await self._client.get_recipe(uid)
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.warning("Could not fetch recipe %s for its photo: %s", uid, err)
            return self._fail(key)
        # Paprika's own copy first, then the image on the recipe's website.
        links = [
            link
            for link in (fresh.get("photo_url"), fresh.get("image_url"))
            if isinstance(link, str) and link.startswith(("https://", "http://"))
        ]
        if not links:
            _LOGGER.debug("Recipe %s has no photo", uid)
            await self._async_save(key, NO_PHOTO, b"")
            return NO_PHOTO
        for link in links:
            if found := await self._async_download(uid, link):
                kind, body = found
                await self._async_save(key, kind, body)
                return kind
        return self._fail(key)

    def _fail(self, key: tuple[str, str]) -> None:
        # Don't ask Paprika again for this photo for a while: every page view would.
        self._failed[key] = time.monotonic() + RETRY_AFTER

    async def _async_download(self, uid: str, link: str) -> tuple[str, bytes] | None:
        """(kind, bytes) of the image at `link`, or None, logging why. Never logs the link's query."""
        where = URL(link).host or "?"
        headers = {}
        if where == "paprikaapp.com" or where.endswith(".paprikaapp.com"):
            # A link on Paprika's own site may need the account's sign-in, like the API.
            headers["Authorization"] = self._client.session.headers.get("authorization", "")
        body = bytearray()
        try:
            session = async_get_clientsession(self._hass)
            async with session.get(
                link, headers=headers, timeout=aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT)
            ) as response:
                if response.status != HTTPStatus.OK:
                    _LOGGER.warning(
                        "Could not download the photo for recipe %s from %s: HTTP %s",
                        uid,
                        where,
                        response.status,
                    )
                    return None
                content_type = response.content_type
                async for chunk in response.content.iter_chunked(65536):
                    body.extend(chunk)
                    if len(body) > MAX_BYTES:
                        _LOGGER.warning(
                            "Skipped the photo for recipe %s from %s: over %s bytes",
                            uid,
                            where,
                            MAX_BYTES,
                        )
                        return None
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.warning(
                "Could not download the photo for recipe %s from %s: %s", uid, where, err
            )
            return None
        # Go by the bytes: storage often labels photos application/octet-stream.
        kind = image_kind(bytes(body[:16])) or _TYPES.get(content_type)
        if kind is None:
            _LOGGER.warning(
                "Skipped the photo for recipe %s from %s: not an image (%s, %s bytes, starts %s)",
                uid,
                where,
                content_type,
                len(body),
                bytes(body[:8]).hex(),
            )
            return None
        return kind, bytes(body)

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
