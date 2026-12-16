"""Tests for recipe search: the library sync and the search_recipes and get_recipe actions."""

from datetime import timedelta
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
import pytest
import voluptuous as vol
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.paprika import library as library_module
from custom_components.paprika.const import CONF_RECIPE_SEARCH, DOMAIN
from custom_components.paprika.search import parse_minutes

from .fake_paprika import EMAIL, TOKEN, FakePaprika

POLL = timedelta(minutes=15, seconds=1)
TIKKA = "071C6136-E51C-6FB0-0B33-CC0691926860"
LASAGNE_IN_TRASH = "DBC74DE7-5E80-E3D8-17FF-FE19DB806D3E"
STORAGE_KEY = "paprika.{}.recipes"


@pytest.fixture(autouse=True)
def _no_fetch_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(library_module, "FETCH_PAUSE", 0)


async def _set_up(
    hass: HomeAssistant, search: bool = True, entry_id: str | None = None
) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=EMAIL,
        data={"token": TOKEN},
        options={CONF_RECIPE_SEARCH: search},
        **({"entry_id": entry_id} if entry_id else {}),
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


async def _poll(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    freezer.tick(POLL)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


async def _search(hass: HomeAssistant, **data: Any) -> dict[str, Any]:
    return await hass.services.async_call(
        DOMAIN, "search_recipes", data, blocking=True, return_response=True
    )


def _names(response: dict[str, Any]) -> list[str]:
    return [r["name"] for r in response["recipes"]]


def _recipe_fetches(paprika: FakePaprika) -> list[str]:
    return [p for p in paprika.paths() if p.startswith("sync/recipe/")]


async def test_search_is_off_by_default(hass: HomeAssistant, paprika: FakePaprika) -> None:
    await _set_up(hass, search=False)

    with pytest.raises(ServiceValidationError) as err:
        await _search(hass, query="chicken")

    assert err.value.translation_key == "search_disabled"
    assert _recipe_fetches(paprika) == []
    assert "sync/categories" not in paprika.paths()


async def test_query_matches_names_and_leaves_out_trash(hass: HomeAssistant) -> None:
    await _set_up(hass)

    response = await _search(hass, query="chicken")

    assert _names(response) == ["Chicken Tikka Masala"]
    assert response["library"]["last_synced"] is not None
    assert response["library"] == {
        "recipes": 4,
        "ready": True,
        "syncing": False,
        "last_synced": response["library"]["last_synced"],
    }


async def test_query_words_must_all_match(hass: HomeAssistant) -> None:
    await _set_up(hass)

    assert _names(await _search(hass, query="chicken yoghurt")) == ["Chicken Tikka Masala"]
    assert _names(await _search(hass, query="chicken banana")) == []


async def test_name_matches_rank_above_ingredient_matches(
    hass: HomeAssistant, paprika: FakePaprika
) -> None:
    paprika.edit_recipe("ECA15BBD-8820-0529-6D99-66FF89DBFD03", ingredients="1 chicken stock cube")
    await _set_up(hass)

    response = await _search(hass, query="chicken")

    assert _names(response) == ["Chicken Tikka Masala", "Banana Bread"]


async def test_ingredients_must_all_be_used(hass: HomeAssistant) -> None:
    await _set_up(hass)

    assert _names(await _search(hass, ingredients=["Yoghurt", "onion"])) == ["Chicken Tikka Masala"]
    assert _names(await _search(hass, ingredients=["yoghurt", "lasagne sheets"])) == []


async def test_category_includes_subcategories(hass: HomeAssistant) -> None:
    await _set_up(hass)

    response = await _search(hass, category="mains")

    # Flapjacks are in Mains; the curries are in Curries, which sits under Mains.
    assert set(_names(response)) == {"Flapjacks", "Spinach Dal", "Chicken Tikka Masala"}
    tikka = next(r for r in response["recipes"] if r["uid"] == TIKKA)
    assert tikka["categories"] == ["Curries"]


async def test_max_total_minutes_reads_numbers_then_text(hass: HomeAssistant) -> None:
    await _set_up(hass)

    # Flapjacks: '10 mins' + '40 mins' = 50. Tikka: '1 hr 15 mins' = 75.
    # Banana Bread: total_minutes 90. Spinach Dal has no time, so is left out.
    assert _names(await _search(hass, max_total_minutes=60)) == ["Flapjacks"]
    assert set(_names(await _search(hass, max_total_minutes=80))) == {
        "Flapjacks",
        "Chicken Tikka Masala",
    }


async def test_empty_max_total_minutes_is_no_filter(hass: HomeAssistant) -> None:
    """A script passing its optional time field straight through sends None."""
    await _set_up(hass)

    assert len((await _search(hass, max_total_minutes=None))["recipes"]) == 4


async def test_rating_and_favourites_filters(hass: HomeAssistant) -> None:
    await _set_up(hass)

    assert set(_names(await _search(hass, min_rating=4))) == {
        "Chicken Tikka Masala",
        "Flapjacks",
    }
    assert _names(await _search(hass, favourites_only=True)) == ["Chicken Tikka Masala"]


async def test_limit_caps_results_but_counts_all_matches(hass: HomeAssistant) -> None:
    await _set_up(hass)

    response = await _search(hass, limit=2)

    assert len(response["recipes"]) == 2
    assert response["total_matches"] == 4
    # With no query, highest rated first.
    assert _names(response) == ["Chicken Tikka Masala", "Flapjacks"]


async def test_offset_pages_through_matches_in_order(hass: HomeAssistant) -> None:
    await _set_up(hass)
    everything = _names(await _search(hass, limit=50))

    first = await _search(hass, limit=2)
    second = await _search(hass, limit=2, offset=2)

    assert _names(first) + _names(second) == everything
    assert second["total_matches"] == len(everything)


async def test_offset_past_the_end_returns_no_recipes(hass: HomeAssistant) -> None:
    await _set_up(hass)

    response = await _search(hass, offset=100)

    assert response["recipes"] == []
    assert response["total_matches"] == 4


async def test_negative_offset_is_rejected(hass: HomeAssistant) -> None:
    await _set_up(hass)

    with pytest.raises(vol.Invalid):
        await _search(hass, offset=-1)


async def test_search_result_shape(hass: HomeAssistant) -> None:
    await _set_up(hass)

    (tikka,) = (await _search(hass, query="tikka"))["recipes"]

    assert tikka == {
        "uid": TIKKA,
        "name": "Chicken Tikka Masala",
        "categories": ["Curries"],
        "rating": 5,
        "favourite": True,
        "servings": "",
        "prep_time": "",
        "cook_time": "",
        "total_time": "1 hr 15 mins",
        "total_minutes": 75,
        "source": "",
        "source_url": "",
        "ingredients": [
            "500g chicken thighs",
            "200ml yoghurt",
            "1 tin chopped tomatoes",
            "2 onions",
        ],
    }


async def test_get_recipe_by_name_returns_directions(hass: HomeAssistant) -> None:
    await _set_up(hass)

    response = await hass.services.async_call(
        DOMAIN, "get_recipe", {"name": "tikka"}, blocking=True, return_response=True
    )

    assert response["recipe"]["uid"] == TIKKA
    assert response["recipe"]["directions"] == ["Direction line 1.", "Direction line 2."]


async def test_get_recipe_by_uid(hass: HomeAssistant) -> None:
    await _set_up(hass)

    response = await hass.services.async_call(
        DOMAIN, "get_recipe", {"uid": TIKKA}, blocking=True, return_response=True
    )

    assert response["recipe"]["name"] == "Chicken Tikka Masala"


@pytest.mark.parametrize(
    "data",
    [{"uid": LASAGNE_IN_TRASH}, {"name": "lasagne"}, {"name": "nothing like this"}, {"name": "a"}],
)
async def test_get_recipe_not_found(hass: HomeAssistant, data: dict[str, str]) -> None:
    """Trashed recipes, no match, and an ambiguous partial name ('a') are all not found."""
    await _set_up(hass)

    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN, "get_recipe", data, blocking=True, return_response=True
        )

    assert err.value.translation_key == "recipe_not_found"


async def test_two_accounts_need_an_entry_id(hass: HomeAssistant) -> None:
    first = await _set_up(hass)
    await _set_up(hass, search=False)

    with pytest.raises(ServiceValidationError) as err:
        await _search(hass, query="chicken")
    assert err.value.translation_key == "choose_entry"

    response = await _search(hass, query="chicken", config_entry_id=first.entry_id)
    assert _names(response) == ["Chicken Tikka Masala"]


async def test_quiet_poll_requests_only_status(
    hass: HomeAssistant, paprika: FakePaprika, freezer: FrozenDateTimeFactory
) -> None:
    await _set_up(hass)
    paprika.requests.clear()

    await _poll(hass, freezer)

    assert paprika.paths() == ["sync/status"]


async def test_recipe_edit_refetches_only_that_recipe(
    hass: HomeAssistant, paprika: FakePaprika, freezer: FrozenDateTimeFactory
) -> None:
    await _set_up(hass)
    paprika.edit_recipe(TIKKA, name="Murgh Makhani")
    paprika.requests.clear()

    await _poll(hass, freezer)

    assert _recipe_fetches(paprika) == [f"sync/recipe/{TIKKA}"]
    assert _names(await _search(hass, query="makhani")) == ["Murgh Makhani"]


async def test_restart_uses_saved_library(
    hass: HomeAssistant, paprika: FakePaprika, hass_storage: dict[str, Any]
) -> None:
    entry = await _set_up(hass)
    saved = hass_storage[STORAGE_KEY.format(entry.entry_id)]["data"]
    assert set(saved["recipes"]) == {r["uid"] for r in paprika.data["recipes"]}
    assert "photo" not in saved["recipes"][TIKKA]
    paprika.requests.clear()

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _recipe_fetches(paprika) == []
    assert "sync/categories" not in paprika.paths()
    assert _names(await _search(hass, query="chicken")) == ["Chicken Tikka Masala"]


async def test_failed_first_sync_is_retried_next_poll(
    hass: HomeAssistant, paprika: FakePaprika, freezer: FrozenDateTimeFactory
) -> None:
    paprika.fail(f"sync/recipe/{TIKKA}", 500)
    await _set_up(hass)

    response = await _search(hass, query="chicken")
    assert _names(response) == []
    assert response["library"]["ready"] is False

    paprika.recover(f"sync/recipe/{TIKKA}")
    paprika.requests.clear()
    await _poll(hass, freezer)

    assert _recipe_fetches(paprika) == [f"sync/recipe/{TIKKA}"]
    response = await _search(hass, query="chicken")
    assert _names(response) == ["Chicken Tikka Masala"]
    assert response["library"]["ready"] is True


async def test_categories_failure_still_searches_recipes(
    hass: HomeAssistant, paprika: FakePaprika
) -> None:
    paprika.fail("sync/categories", 500)
    await _set_up(hass)

    response = await _search(hass, query="chicken")

    assert _names(response) == ["Chicken Tikka Masala"]
    assert response["recipes"][0]["categories"] == []
    assert response["library"]["ready"] is False


async def test_category_without_name_is_skipped(hass: HomeAssistant, paprika: FakePaprika) -> None:
    paprika.edit("categories", lambda items: items.append({"uid": "NO-NAME"}))
    await _set_up(hass)

    assert set(_names(await _search(hass, category="Mains"))) == {
        "Flapjacks",
        "Spinach Dal",
        "Chicken Tikka Masala",
    }


async def test_turning_search_off_deletes_saved_library(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    entry = await _set_up(hass)
    key = STORAGE_KEY.format(entry.entry_id)
    assert key in hass_storage

    hass.config_entries.async_update_entry(entry, options={CONF_RECIPE_SEARCH: False})
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert key not in hass_storage


async def test_removing_entry_deletes_saved_library(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    entry = await _set_up(hass)
    key = STORAGE_KEY.format(entry.entry_id)

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert key not in hass_storage


@pytest.mark.parametrize(
    ("text", "minutes"),
    [
        ("40 mins", 40),
        ("1 hr 30 mins", 90),
        ("2 hours", 120),
        ("1.5 hrs", 90),
        ("45m", 45),
        ("overnight", None),
        ("", None),
    ],
)
def test_parse_minutes(text: str, minutes: int | None) -> None:
    assert parse_minutes(text) == minutes


async def _sync(hass: HomeAssistant, **data: Any) -> dict[str, Any]:
    return await hass.services.async_call(
        DOMAIN, "sync_recipes", data, blocking=True, return_response=True
    )


async def test_library_reports_when_it_last_synced(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to("2026-12-16 18:00:00+00:00")
    await _set_up(hass)

    library = (await _search(hass))["library"]

    assert library["last_synced"] == "2026-12-16T18:00:00+00:00"
    assert library["ready"] is True


async def test_last_synced_survives_a_restart(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to("2026-12-16 18:00:00+00:00")
    entry = await _set_up(hass)
    freezer.tick(timedelta(hours=2))

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert (await _search(hass))["library"]["last_synced"] == "2026-12-16T18:00:00+00:00"


async def test_sync_recipes_checks_paprika_now_without_refetching_unchanged_recipes(
    hass: HomeAssistant, paprika: FakePaprika, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to("2026-12-16 18:00:00+00:00")
    await _set_up(hass)
    freezer.tick(timedelta(minutes=5))
    paprika.requests.clear()

    response = await _sync(hass)
    await hass.async_block_till_done(wait_background_tasks=True)

    # Nothing changed, so the client's cached recipe list is used: one request.
    assert paprika.paths() == ["sync/status"]
    assert response["library"]["recipes"] == 4
    assert (await _search(hass))["library"]["last_synced"] == "2026-12-16T18:05:00+00:00"


async def test_sync_recipes_fetches_an_edited_recipe_before_the_next_poll(
    hass: HomeAssistant, paprika: FakePaprika
) -> None:
    await _set_up(hass)
    paprika.edit_recipe(TIKKA, name="Chicken Tikka Masala (spicy)")
    paprika.requests.clear()

    await _sync(hass)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _recipe_fetches(paprika) == [f"sync/recipe/{TIKKA}"]
    assert _names(await _search(hass, query="spicy")) == ["Chicken Tikka Masala (spicy)"]


async def test_sync_recipes_needs_search_on(hass: HomeAssistant) -> None:
    await _set_up(hass, search=False)

    with pytest.raises(ServiceValidationError):
        await _sync(hass)
