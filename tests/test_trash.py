"""Tests for the trash_recipe action: moving a recipe (such as a duplicate) to Paprika's trash."""

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.paprika import library as library_module
from custom_components.paprika.const import CONF_RECIPE_SEARCH, DOMAIN

from .fake_paprika import EMAIL, TOKEN, FakePaprika

TIKKA = "071C6136-E51C-6FB0-0B33-CC0691926860"
LASAGNE_IN_TRASH = "DBC74DE7-5E80-E3D8-17FF-FE19DB806D3E"


@pytest.fixture(autouse=True)
def _no_fetch_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(library_module, "FETCH_PAUSE", 0)


async def _set_up(hass: HomeAssistant, search: bool = True) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, title=EMAIL, data={"token": TOKEN}, options={CONF_RECIPE_SEARCH: search}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


async def _call(hass: HomeAssistant, action: str, **data: Any) -> dict[str, Any]:
    return await hass.services.async_call(DOMAIN, action, data, blocking=True, return_response=True)


def _uids(response: dict[str, Any]) -> list[str]:
    return [r["uid"] for r in response["recipes"]]


async def test_trash_recipe_moves_it_to_paprikas_trash_and_out_of_search(
    hass: HomeAssistant, paprika: FakePaprika
) -> None:
    await _set_up(hass)
    before = await _call(hass, "search_recipes", limit=50)

    response = await _call(hass, "trash_recipe", uid=TIKKA)

    assert response["trashed"] == {"uid": TIKKA, "name": "Chicken Tikka Masala"}
    assert response["library"]["recipes"] == before["library"]["recipes"] - 1
    assert paprika.recipes[TIKKA]["in_trash"] is True
    after = await _call(hass, "search_recipes", limit=50)
    assert TIKKA in _uids(before)
    assert TIKKA not in _uids(after)


@pytest.mark.parametrize("uid", [LASAGNE_IN_TRASH, "NOT-A-RECIPE"])
async def test_trash_recipe_refuses_unknown_or_already_trashed_recipes(
    hass: HomeAssistant, paprika: FakePaprika, uid: str
) -> None:
    await _set_up(hass)

    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "trash_recipe", uid=uid)

    assert err.value.translation_key == "recipe_not_found"
    assert paprika.paths("POST") == []


async def test_trash_recipe_failure_keeps_the_recipe(
    hass: HomeAssistant, paprika: FakePaprika
) -> None:
    await _set_up(hass)
    paprika.fail(f"sync/recipe/{TIKKA}", 500)

    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "trash_recipe", uid=TIKKA)

    assert err.value.translation_key == "trash_failed"
    assert TIKKA in _uids(await _call(hass, "search_recipes", limit=50))


async def test_trash_recipe_needs_search_on(hass: HomeAssistant, paprika: FakePaprika) -> None:
    await _set_up(hass, search=False)

    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "trash_recipe", uid=TIKKA)

    assert err.value.translation_key == "search_disabled"
    assert paprika.paths("POST") == []
