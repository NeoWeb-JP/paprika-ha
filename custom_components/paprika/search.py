"""Searching the recipe library, and the recipe shapes the search actions return.

Matching is plain case-insensitive substring matching on Paprika's own fields. The
only guesswork is reading minutes from free-text times (see `recipe_minutes`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .api import Category, Recipe


@dataclass
class RecipeQuery:
    text: str = ""
    ingredients: list[str] = field(default_factory=list)
    category: str = ""
    max_total_minutes: int | None = None
    min_rating: int = 0
    favourites_only: bool = False


_DURATION = re.compile(
    r"(\d+(?:\.\d+)?)\s*(h|hr|hrs|hour|hours|m|min|mins|minute|minutes)\b", re.IGNORECASE
)


def parse_minutes(text: str | None) -> int | None:
    """Best guess at the minutes in a free-text time such as '1 hr 30 mins'."""
    if not text:
        return None
    parts = _DURATION.findall(text)
    if not parts:
        return None
    total = 0.0
    for amount, unit in parts:
        total += float(amount) * (60 if unit.lower().startswith("h") else 1)
    return round(total)


def recipe_minutes(recipe: Recipe) -> int | None:
    """Total time in minutes: Paprika's numbers first, then a guess from its text.

    Paprika often leaves `total_minutes` empty and only has text like '40 mins', so
    this falls back to prep plus cook, then to reading the text fields.
    """
    if recipe.get("total_minutes"):
        return recipe["total_minutes"]
    prep, cook = recipe.get("prep_minutes"), recipe.get("cook_minutes")
    if prep or cook:
        return (prep or 0) + (cook or 0)
    if total := parse_minutes(recipe.get("total_time")):
        return total
    prep, cook = parse_minutes(recipe.get("prep_time")), parse_minutes(recipe.get("cook_time"))
    if prep or cook:
        return (prep or 0) + (cook or 0)
    return None


def category_names(recipe: Recipe, categories: dict[str, Category]) -> list[str]:
    return [categories[uid]["name"] for uid in recipe.get("categories") or [] if uid in categories]


def _category_and_parents(recipe: Recipe, categories: dict[str, Category]) -> set[str]:
    """Lower-case names of a recipe's categories and the categories they sit under."""
    names: set[str] = set()
    for start in recipe.get("categories") or []:
        uid, seen = start, set()
        while uid in categories and uid not in seen:
            seen.add(uid)
            names.add(categories[uid]["name"].strip().lower())
            uid = categories[uid].get("parent_uid")
    return names


def _has_ingredient(ingredients: str, wanted: str) -> bool:
    wanted = wanted.strip().lower()
    return any(c in ingredients for c in (wanted, wanted.removesuffix("s")) if c)


def search(
    recipes: dict[str, Recipe], categories: list[Category], query: RecipeQuery
) -> list[Recipe]:
    """Recipes matching every part of the query, best first.

    Every word of `text` must appear in the name, ingredients, description or a
    category name. Results with more of the words in the name come first, then
    higher rated, then by name. Recipes in Paprika's trash are never returned.
    """
    by_uid = {c["uid"]: c for c in categories}
    words = query.text.lower().split()
    category = query.category.strip().lower()
    matches: list[tuple[int, int, str, Recipe]] = []
    for recipe in recipes.values():
        if recipe.get("in_trash"):
            continue
        if query.favourites_only and not recipe.get("on_favorites"):
            continue
        if (recipe.get("rating") or 0) < query.min_rating:
            continue
        if category and category not in _category_and_parents(recipe, by_uid):
            continue
        ingredients = (recipe.get("ingredients") or "").lower()
        if not all(_has_ingredient(ingredients, i) for i in query.ingredients):
            continue
        if query.max_total_minutes is not None:
            minutes = recipe_minutes(recipe)
            if minutes is None or minutes > query.max_total_minutes:
                continue
        name = (recipe.get("name") or "").lower()
        haystack = " ".join(
            [name, ingredients, (recipe.get("description") or "").lower()]
            + [n.lower() for n in category_names(recipe, by_uid)]
        )
        if not all(w in haystack for w in words):
            continue
        in_name = sum(w in name for w in words)
        matches.append((-in_name, -(recipe.get("rating") or 0), name, recipe))
    matches.sort(key=lambda m: m[:3])
    return [m[3] for m in matches]


def _lines(text: str | None) -> list[str]:
    return [line.strip() for line in (text or "").splitlines() if line.strip()]


def summary(recipe: Recipe, categories: list[Category]) -> dict[str, Any]:
    """What search_recipes returns for each match: enough to choose, not to cook."""
    return {
        "uid": recipe["uid"],
        "name": recipe.get("name") or "",
        "categories": category_names(recipe, {c["uid"]: c for c in categories}),
        "rating": recipe.get("rating") or 0,
        "favourite": bool(recipe.get("on_favorites")),
        "servings": recipe.get("servings") or "",
        "prep_time": recipe.get("prep_time") or "",
        "cook_time": recipe.get("cook_time") or "",
        "total_time": recipe.get("total_time") or "",
        "total_minutes": recipe_minutes(recipe),
        "source": recipe.get("source") or "",
        "source_url": recipe.get("source_url") or "",
        "ingredients": _lines(recipe.get("ingredients")),
    }


def details(recipe: Recipe, categories: list[Category]) -> dict[str, Any]:
    """What get_recipe returns: the summary plus everything needed to cook it."""
    return {
        **summary(recipe, categories),
        "description": recipe.get("description") or "",
        "directions": _lines(recipe.get("directions")),
        "notes": recipe.get("notes") or "",
    }
