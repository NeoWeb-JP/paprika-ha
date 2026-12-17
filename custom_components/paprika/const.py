"""Constants for the Paprika integration."""

DOMAIN = "paprika"

# Option: how each planned meal's recipe is put in its calendar event description
CONF_RECIPE_FORMAT = "recipe_format"
RECIPE_FORMAT_NONE = "none"
RECIPE_FORMAT_HTML = "html"
RECIPE_FORMATS = [RECIPE_FORMAT_NONE, RECIPE_FORMAT_HTML]
DEFAULT_RECIPE_FORMAT = RECIPE_FORMAT_NONE

# Option: keep every recipe so the search_recipes and get_recipe actions work
CONF_RECIPE_SEARCH = "recipe_search"
DEFAULT_RECIPE_SEARCH = False

# Option: save recipe photos in Home Assistant and include a link in search results
CONF_RECIPE_PHOTOS = "recipe_photos"
DEFAULT_RECIPE_PHOTOS = False

SERVICE_SEARCH_RECIPES = "search_recipes"
SERVICE_GET_RECIPE = "get_recipe"
SERVICE_SYNC_RECIPES = "sync_recipes"
SERVICE_TRASH_RECIPE = "trash_recipe"
