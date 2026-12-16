"""Tests for recipe photos: the Recipe photos option, the photo view and the saved files."""

from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.paprika import library as library_module, photos as photos_module
from custom_components.paprika.const import CONF_RECIPE_PHOTOS, CONF_RECIPE_SEARCH, DOMAIN
from custom_components.paprika.photos import photos_folder

from .fake_paprika import EMAIL, TOKEN, FakePaprika

BREAD = "ECA15BBD-8820-0529-6D99-66FF89DBFD03"
TIKKA = "071C6136-E51C-6FB0-0B33-CC0691926860"


@pytest.fixture(autouse=True)
def _no_pauses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(library_module, "FETCH_PAUSE", 0)
    monkeypatch.setattr(photos_module, "FETCH_PAUSE", 0)


async def _set_up(hass: HomeAssistant, photos: bool = True) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=EMAIL,
        data={"token": TOKEN},
        options={CONF_RECIPE_SEARCH: True, CONF_RECIPE_PHOTOS: photos},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


async def _photos(hass: HomeAssistant) -> dict[str, Any]:
    response = await hass.services.async_call(
        DOMAIN, "search_recipes", {"limit": 50}, blocking=True, return_response=True
    )
    return {r["uid"]: r.get("photo", "absent") for r in response["recipes"]}


def _recipe_fetches(paprika: FakePaprika, uid: str) -> int:
    return paprika.paths().count(f"sync/recipe/{uid}")


async def test_photos_are_off_by_default(hass: HomeAssistant) -> None:
    await _set_up(hass, photos=False)

    assert set((await _photos(hass)).values()) == {"absent"}


async def test_signed_photo_link_serves_the_photo_and_saves_it(
    hass: HomeAssistant, paprika: FakePaprika, hass_client_no_auth: Any
) -> None:
    entry = await _set_up(hass)
    link = (await _photos(hass))[BREAD]
    assert link.startswith(f"/api/paprika/photo/{entry.entry_id}/{BREAD}?authSig=")
    client = await hass_client_no_auth()
    fetches_before = _recipe_fetches(paprika, BREAD)

    response = await client.get(link)

    assert response.status == 200
    assert response.content_type == "image/jpeg"
    assert await response.read() == b"\xff\xd8 photo of " + BREAD.encode()
    # One fresh fetch of the recipe for its current photo link, then the download.
    assert _recipe_fetches(paprika, BREAD) == fetches_before + 1
    assert len(paprika.photo_requests) == 1

    again = await client.get(link)

    assert again.status == 200
    assert _recipe_fetches(paprika, BREAD) == fetches_before + 1
    assert len(paprika.photo_requests) == 1
    saved = list(photos_folder(hass, entry.entry_id).iterdir())
    assert [p.suffix for p in saved] == [".jpg"]


async def test_photo_needs_a_signature(hass: HomeAssistant, hass_client_no_auth: Any) -> None:
    entry = await _set_up(hass)
    client = await hass_client_no_auth()

    response = await client.get(f"/api/paprika/photo/{entry.entry_id}/{BREAD}")

    assert response.status == 401


async def test_recipe_without_a_photo_is_remembered(
    hass: HomeAssistant, paprika: FakePaprika, hass_client_no_auth: Any
) -> None:
    await _set_up(hass)
    link = (await _photos(hass))[TIKKA]
    client = await hass_client_no_auth()

    assert (await client.get(link)).status == 404

    assert (await _photos(hass))[TIKKA] is None
    assert paprika.photo_requests == []


async def test_failed_download_is_retried_next_time(
    hass: HomeAssistant, paprika: FakePaprika, hass_client_no_auth: Any
) -> None:
    await _set_up(hass)
    url = paprika.recipes[BREAD]["photo_url"]
    paprika.photo_files[url] = (500, "text/plain", b"")
    link = (await _photos(hass))[BREAD]
    client = await hass_client_no_auth()

    assert (await client.get(link)).status == 404

    paprika.photo_files[url] = (200, "image/png", b"\x89PNG photo")
    response = await client.get(link)
    assert response.status == 200
    assert response.content_type == "image/png"


async def test_not_an_image_is_skipped(
    hass: HomeAssistant, paprika: FakePaprika, hass_client_no_auth: Any
) -> None:
    await _set_up(hass)
    paprika.photo_files[paprika.recipes[BREAD]["photo_url"]] = (200, "text/html", b"<html>")
    client = await hass_client_no_auth()

    assert (await client.get((await _photos(hass))[BREAD])).status == 404


async def test_edited_recipe_gets_its_new_photo_and_the_old_file_goes(
    hass: HomeAssistant, paprika: FakePaprika, hass_client_no_auth: Any
) -> None:
    entry = await _set_up(hass)
    client = await hass_client_no_auth()
    assert (await client.get((await _photos(hass))[BREAD])).status == 200
    folder = photos_folder(hass, entry.entry_id)
    old = {p.name for p in folder.iterdir()}

    paprika.edit_recipe(BREAD, name="Banana Bread (vegan)")
    await hass.services.async_call(DOMAIN, "sync_recipes", {}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert {p.name for p in folder.iterdir()}.isdisjoint(old)
    assert (await client.get((await _photos(hass))[BREAD])).status == 200
    assert len(paprika.photo_requests) == 2


async def test_turning_photos_off_deletes_them(
    hass: HomeAssistant, hass_client_no_auth: Any
) -> None:
    entry = await _set_up(hass)
    client = await hass_client_no_auth()
    assert (await client.get((await _photos(hass))[BREAD])).status == 200
    folder: Path = photos_folder(hass, entry.entry_id)
    assert await hass.async_add_executor_job(folder.is_dir)

    hass.config_entries.async_update_entry(
        entry, options={CONF_RECIPE_SEARCH: True, CONF_RECIPE_PHOTOS: False}
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert not await hass.async_add_executor_job(folder.exists)
    assert set((await _photos(hass)).values()) == {"absent"}


async def test_get_recipe_includes_the_photo_link(hass: HomeAssistant) -> None:
    await _set_up(hass)

    response = await hass.services.async_call(
        DOMAIN, "get_recipe", {"uid": BREAD}, blocking=True, return_response=True
    )

    assert response["recipe"]["photo"].startswith("/api/paprika/photo/")
