import asyncio
import gzip
import hashlib
import io
import json
import logging
import uuid
from datetime import date
from enum import Enum
from collections.abc import Awaitable, Callable
from typing import Any, NewType, Optional, TypedDict, cast

import aiohttp

_LOGGER = logging.getLogger(__name__)

START_DATE_FILTER = date(2025, 1, 1)  # Only process meals after this date (see issue #13)

MealId = NewType("MealId", str)
RecipeID = NewType("RecipeID", str)


class SyncStatus(TypedDict):
    categories: int
    recipes: int
    photos: int
    groceries: int
    grocerylists: int
    groceryaisles: int
    groceryingredients: int
    meals: int
    mealtypes: int
    bookmarks: int
    pantry: int
    pantrylocations: int
    menus: int
    menuitems: int


class MealType(TypedDict):
    uid: str
    name: str
    order_flag: int
    color: str
    export_all_day: bool
    export_time: int
    original_type: int


class PlannedMeal(TypedDict):
    uid: MealId
    recipe_uid: RecipeID
    date: date
    type: MealType
    name: str
    order_flag: int
    type_uid: str
    scale: int | None
    is_ingredient: bool


class Recipe(TypedDict):
    uid: RecipeID
    hash: str
    name: str
    description: str
    ingredients: str
    directions: str
    notes: str
    servings: str
    prep_time: str
    cook_time: str
    total_time: str
    prep_minutes: int | None
    cook_minutes: int | None
    total_minutes: int | None
    source: str
    source_url: str
    categories: list[str]
    rating: int
    in_trash: bool
    on_favorites: bool


class Category(TypedDict):
    uid: str
    name: str
    order_flag: int
    parent_uid: str | None


class GroceryList(TypedDict):
    uid: str
    name: str
    order_flag: int
    is_default: bool
    reminders_list: str


class GroceryListItem(TypedDict):
    uid: str
    recipe_uid: RecipeID | None
    name: str
    order_flag: int
    purchased: bool
    aisle: str
    ingredient: str
    recipe: str
    instruction: str
    quantity: str
    separate: bool
    aisle_uid: str
    list_uid: str


class GroceryAisle(TypedDict):
    uid: str
    name: str
    order_flag: int


class GroceryIngredient(TypedDict):
    uid: str
    name: str
    aisle_uid: str | None


class PaprikaAuthenticationError(Exception):
    def __init__(self, message: str):
        super().__init__(message)


class PaprikaApi:
    async def async_close(self):
        await self.session.close()

    def __init__(self, token: str):
        _LOGGER.info("Setting up client")
        self.access_token = token
        self.session = aiohttp.ClientSession("https://www.paprikaapp.com/api/v2/")
        self.session.headers["authorization"] = f"Bearer {self.access_token}"
        self._recipe_cache: dict[RecipeID, Recipe] = {}
        # Every recipe in the account, for recipe search. Only filled by get_library.
        self._library_cache: dict[RecipeID, Recipe] = {}
        # The last sync/status read, and each list endpoint's last result with the
        # status counter it was read at. See _cached.
        self._status: SyncStatus | None = None
        self._cache: dict[str, tuple[int, Any]] = {}

    @classmethod
    async def login(cls, email: str, password: str) -> str:
        """Use a username and password to get a token that can be used to initialise the client for other calls."""
        async with aiohttp.ClientSession() as session:
            response = await session.post(
                "https://paprikaapp.com/api/v1/account/login",
                data={"email": email, "password": password},
            )
            json_response = await response.json()

            if json_response.get("error"):
                _LOGGER.error(
                    "Error from authentication endpoint: %s", json_response["error"]["message"]
                )
                raise PaprikaAuthenticationError(json_response["error"]["message"])

            return json_response["result"]["token"]

    async def refresh_status(self) -> SyncStatus:
        """Read sync/status, so the get_* methods refetch only entities that changed."""
        self._status = await self.get_status()
        return self._status

    async def _cached[T](self, entity: str, fetch: Callable[[], Awaitable[T]]) -> T:
        """Return the last result for `entity` if its status counter hasn't moved.

        Each sync/status counter is a revision number for one entity, and moves when
        that entity changes (see tests/fixtures/README.md). A result is stored only
        after a successful fetch, so a failed one is retried on the next call. Before
        the first refresh_status, nothing is cached.
        """
        counter = self._status.get(entity) if self._status else None
        if counter is None:
            return await fetch()
        hit = self._cache.get(entity)
        if hit and hit[0] == counter:
            return hit[1]
        value = await fetch()
        self._cache[entity] = (counter, value)
        return value

    async def _get_list(self, entity: str) -> list[dict]:
        response = await self.session.get(f"sync/{entity}")
        response.raise_for_status()
        response_json = await response.json()
        return response_json["result"]

    async def _get_cached_list(self, entity: str) -> list[Any]:
        return await self._cached(entity, lambda: self._get_list(entity))

    async def get_meal_types(self) -> list[MealType]:
        return await self._get_cached_list("mealtypes")

    async def get_status(self) -> SyncStatus:
        """Get the sync status to check if any data has changed."""
        response = await self.session.get("sync/status")
        response.raise_for_status()
        response_json = await response.json()
        return cast("SyncStatus", response_json["result"])

    async def get_meals(self, meal_types: list[MealType]) -> list[PlannedMeal]:
        """Get planned meals, each with its meal type attached.

        The raw meals are cached, and the meal types attached on every call, so a
        change to the meal types alone doesn't refetch meals.
        """
        meal_types_by_id = {mt["uid"]: mt for mt in meal_types}
        meals: list[PlannedMeal] = []
        for meal in await self._get_cached_list("meals"):
            meal_date = date.fromisoformat(meal["date"][:10])
            # Skip meals before START_DATE_FILTER to avoid processing old data with bad ids (see issue #13)
            if meal_date < START_DATE_FILTER:
                _LOGGER.debug("Skipping meal with date before cutoff: %s", meal)
                continue
            # Meals from before Paprika changed its meal type IDs can have a null or
            # unknown type_uid even when dated after START_DATE_FILTER.
            meal_type = meal_types_by_id.get(meal.get("type_uid"))
            if meal_type is None:
                _LOGGER.warning(
                    "Skipping meal with unknown meal type (type_uid=%r): %s",
                    meal.get("type_uid"),
                    meal,
                )
                continue
            meals.append(cast("PlannedMeal", {**meal, "date": meal_date, "type": meal_type}))
        _LOGGER.debug("Got %s meals from API", len(meals))
        return meals

    async def get_recipe_hashes(self) -> dict[RecipeID, str]:
        """Get the hash of every recipe, to tell which ones changed."""
        return {item["uid"]: item["hash"] for item in await self._get_cached_list("recipes")}

    async def get_recipe(self, uid: RecipeID) -> Recipe:
        response = await self.session.get(f"sync/recipe/{uid}")
        response.raise_for_status()
        response_json = await response.json()
        return cast("Recipe", response_json["result"])

    async def get_recipes(self, uids: set[RecipeID]) -> dict[RecipeID, Recipe]:
        """Get several recipes, re-fetching only those that are new or changed.

        Unlike the other sync endpoints, recipes come one request per recipe, so
        recipes are cached by the hash Paprika lists for each one. A recipe that
        fails to fetch or times out falls back to its cached copy, if there is
        one, and is retried on the next call because its hash still differs.
        Recipes no longer asked for are dropped from the cache.
        """
        hashes = await self.get_recipe_hashes()
        recipes: dict[RecipeID, Recipe] = {}
        for uid in uids:
            if uid not in hashes:
                # A planned meal can point at a recipe that was deleted.
                continue
            cached = self._recipe_cache.get(uid) or self._library_cache.get(uid)
            current = next(
                (
                    c
                    for c in (self._recipe_cache.get(uid), self._library_cache.get(uid))
                    if c and c.get("hash") == hashes[uid]
                ),
                None,
            )
            if current:
                recipes[uid] = current
                continue
            try:
                recipes[uid] = await self.get_recipe(uid)
            except (aiohttp.ClientError, TimeoutError) as err:
                _LOGGER.warning("Could not fetch recipe %s: %s", uid, err)
                if cached:
                    recipes[uid] = cached
        self._recipe_cache = recipes
        return recipes

    @property
    def library(self) -> dict[RecipeID, Recipe]:
        """The recipes get_library has so far, including during a fetch."""
        return self._library_cache

    def seed_library(self, recipes: dict[RecipeID, Recipe]) -> None:
        """Start the library from saved recipes, so get_library fetches only changes."""
        self._library_cache = dict(recipes)

    async def get_library(self, pause: float = 0) -> tuple[dict[RecipeID, Recipe], bool]:
        """Get every recipe in the account, re-fetching only those new or changed.

        Paprika has no search endpoint (`sync/recipesearches` returns 404), and
        `sync/recipes` lists only uids and hashes, so searching means holding every
        recipe. The first call costs one request per recipe; later calls fetch only
        recipes whose hash moved. `library` is updated as each recipe arrives, so a
        search during a long first fetch sees the recipes fetched so far.

        Returns the recipes and whether all of them are current. A recipe that
        fails to fetch keeps its old copy, if there is one, and makes the result
        incomplete so the caller can try again. Deleted recipes are dropped.

        `pause` is the seconds to wait between recipe requests. Commenters on the
        community API notes (DEVELOPING.md) report being blocked for a while after
        fetching many recipes quickly, so a first fetch of a large library is spread out.
        """
        hashes = await self.get_recipe_hashes()
        complete = True
        fetched = 0
        for uid, recipe_hash in hashes.items():
            cached = self._library_cache.get(uid)
            if cached and cached.get("hash") == recipe_hash:
                continue
            meal_copy = self._recipe_cache.get(uid)
            if meal_copy and meal_copy.get("hash") == recipe_hash:
                self._library_cache[uid] = meal_copy
                continue
            if fetched and pause:
                await asyncio.sleep(pause)
            fetched += 1
            try:
                self._library_cache[uid] = await self.get_recipe(uid)
            except (aiohttp.ClientError, TimeoutError) as err:
                _LOGGER.warning("Could not fetch recipe %s for the library: %s", uid, err)
                complete = False
        self._library_cache = {
            uid: recipe for uid, recipe in self._library_cache.items() if uid in hashes
        }
        return self._library_cache, complete

    async def get_categories(self) -> list[Category]:
        """Get recipe categories. Recipes list the uids of theirs in `categories`."""
        return await self._get_cached_list("categories")

    async def get_groceries(self) -> list[GroceryListItem]:
        """Get grocery list items, for all lists."""
        return await self._get_cached_list("groceries")

    async def get_grocery_lists(self) -> list[GroceryList]:
        return await self._get_cached_list("grocerylists")

    async def get_grocery_aisles(self) -> list[GroceryAisle]:
        return await self._get_cached_list("groceryaisles")

    async def get_grocery_ingredients(self) -> list[GroceryIngredient]:
        """Get Paprika's ingredient name to aisle mapping."""
        return await self._get_cached_list("groceryingredients")

    async def _post_sync(self, entity: str, payload: list | dict) -> None:
        json_bytes = json.dumps(payload).encode("utf-8")
        compressed = io.BytesIO()
        with gzip.GzipFile(fileobj=compressed, mode="wb") as gz:
            gz.write(json_bytes)
        compressed.seek(0)

        boundary = str(uuid.uuid4())
        body = (
            f"--{boundary}\r\n"
            f"Content-Disposition: form-data; name=data; filename=file; filename*=utf-8''file\r\n"
            f"\r\n"
        ).encode()
        body += compressed.read()
        body += f"\r\n--{boundary}--\r\n".encode()

        response = await self.session.post(
            f"sync/{entity}/",
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        response.raise_for_status()

    async def trash_recipe(self, uid: RecipeID) -> Recipe:
        """Move a recipe to Paprika's trash, where it can be restored from the app.

        Saving a recipe follows the community API notes (DEVELOPING.md): POST the
        whole recipe, every field, gzipped, to `sync/recipe/<uid>/`, with a new
        `hash`, the SHA-256 of the recipe's JSON without its hash. The recipe is
        fetched fresh first so fields the library doesn't keep (photo, nutrition)
        are sent back unchanged. Only `in_trash` changes. Paprika's own trash is
        used, rather than any hard delete, so a wrong guess can be undone.

        Unverified against the live account: that the apps show the recipe in the
        trash after this. The notes report updates to existing recipes working.
        Returns the recipe as saved.
        """
        recipe = dict(await self.get_recipe(uid))
        recipe["in_trash"] = True
        recipe.pop("hash", None)
        recipe["hash"] = (
            hashlib.sha256(json.dumps(recipe, sort_keys=True).encode("utf-8")).hexdigest().upper()
        )
        await self._post_sync(f"recipe/{uid}", recipe)
        saved = cast("Recipe", recipe)
        if uid in self._library_cache:
            self._library_cache[uid] = saved
        self._recipe_cache.pop(uid, None)
        self._cache.pop("recipes", None)
        return saved

    async def save_grocery_items(self, items: list[GroceryListItem]) -> None:
        # The server bumps the groceries counter for this anyway, but drop the cache
        # so a read before the next refresh_status doesn't miss the change.
        self._cache.pop("groceries", None)
        await self._post_sync("groceries", items)
