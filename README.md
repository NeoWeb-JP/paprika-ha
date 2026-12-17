# paprika-ha

An unofficial [Home Assistant](https://www.home-assistant.io/) Integration for Paprika Recipe Manager.

## Features

### Meal Plans

The integration exposes a Calendar Entity for each of the meal types in the app. Meals on the same day are listed in the order they are planned in Paprika, so a main dish comes before its sides.

#### Recipes in calendar events (optional)

Set **Recipe in calendar events** under the integration's **Configure** button (Settings → Devices & services → Paprika) to put each planned meal's recipe in its calendar event description: prep and cook times, servings, ingredients, directions, notes and a link to the original recipe. Meals added as notes, without a recipe, keep just their name. The formats are:

- **None** (default): the description is just the meal name.
- **HTML**: the recipe as HTML.

**Note:** HTML works best with calendar cards that render HTML, such as the [Week Planner card](https://github.com/FamousWolf/week-planner-card), which shows it when you tap an event. Home Assistant's own calendar and most other calendar cards show the HTML tags as plain text.

Recipes are fetched for meals planned from two weeks ago onward, and only re-fetched when they change in Paprika.

### Grocery Lists

The integration exposes each grocery list from your Paprika account as a 'todo list' entity in Home Assistant. 

**Note:** Due to how Paprika's API works, deleting an item marks it purchased in the paprika app.

### Recipe search (optional)

Turn on **Recipe search** under the integration's **Configure** button to search your whole recipe library from Home Assistant, with two actions that return data (use them in scripts and automations with `response_variable`, or from Developer tools → Actions):

- **`paprika.search_recipes`**: finds recipes. Every field is optional:
  - `query`: words that must all appear in the name, ingredients, description or categories
  - `ingredients`: a list of ingredients the recipe must all use
  - `category`: a Paprika category, including its subcategories
  - `max_total_minutes`, `min_rating` (0–5), `favourites_only`
  - `limit`: how many to return (default 10, at most 50)
  - `offset`: how many matches to skip first (default 0), to page through a whole library 50 at a time; `total_matches` says when to stop

  Each match has its name, uid, categories, rating, times, servings, source link and ingredients. Name matches come first, then higher-rated recipes. Recipes in Paprika's trash are left out.
- **`paprika.get_recipe`**: one recipe in full, with directions and notes, by `uid` or `name` (a partial name works if only one recipe matches).

```yaml
action: paprika.search_recipes
data:
  query: chicken
  max_total_minutes: 45
response_variable: found
```

- **`paprika.sync_recipes`**: checks Paprika for new or changed recipes now, instead of waiting for the next 15-minute poll. Only recipes that changed are fetched, and the sync runs in the background.
- **`paprika.trash_recipe`**: moves one recipe (by `uid`) to Paprika's trash, for example a duplicate. It's the same trash as in the app, so the recipe can be restored there until you empty it. Only a recipe the library holds, and not already in the trash, is sent.

All three responses include `library`: `recipes` (how many), `ready` (`false` until the first full sync of your recipes has finished), `syncing`, and `last_synced` (when the last complete sync finished, UTC, or `null` before the first).

**Recipe photos (optional):** turn on **Recipe photos** under **Configure** (it needs Recipe search) and each result also has `photo`: a signed Home Assistant link to the recipe's photo, valid for 24 hours, that a Home Assistant page can use in an `<img>` without signing in again, or `null` when the recipe is known to have no photo. The first time a photo is asked for, the recipe is fetched fresh from Paprika for its current photo link and the picture is saved under `<config>/paprika_photos/`. After that it's served from there, until the recipe changes. Photos are fetched one at a time, a second apart. Turning the option off or removing the integration deletes them.

**How it works:** Paprika's API has no search, and lists recipes only by ID, so the integration keeps its own copy of every recipe. The first sync fetches each recipe once, about one a second in the background (fetching faster has got people temporarily blocked by Paprika), so a library of 300 recipes takes about five minutes. The copy is saved, so after that only new or edited recipes are fetched, and a check where nothing changed is still one request. Turning the option off or removing the integration deletes the saved copy.

**Time filter:** Paprika often stores times only as text, such as "1 hr 15 mins". `max_total_minutes` uses Paprika's numeric times where it has them, and otherwise reads the minutes from the text as a best guess. Recipes with no time at all are left out when you use this filter.

#### Using it with a voice assistant

To let an LLM-based Assist agent search your recipes, wrap the action in a script and expose the script to Assist:

```yaml
script:
  find_recipes:
    alias: Find recipes
    description: Searches the household's Paprika recipe library. Use for questions like "what can I make with chicken?"
    fields:
      query:
        description: Words to search for in recipe names and ingredients
        selector: { text: }
      max_total_minutes:
        description: Only recipes that take at most this many minutes
        selector: { number: { min: 1, max: 600 } }
    sequence:
      - action: paprika.search_recipes
        data:
          query: "{{ query | default('') }}"
          max_total_minutes: "{{ max_total_minutes | default(None) }}"
          limit: 5
        response_variable: found
      - stop: ""
        response_variable: found
```

## Installing

The integration is available in [HACS](https://hacs.xyz). After you've installed HACS, simply:

1. Go to HACS, search for 'paprika', and install the extension. Restart Home Assistant. Alternatively, you can click this link to go straight there: [![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=rbrunt&repository=paprika-ha)

2. Under "Devices and Service", set up "Paprika", enter your username and password, and you're done!


## Developing

See [DEVELOPING](./DEVELOPING.md) for notes on developing the integration.
