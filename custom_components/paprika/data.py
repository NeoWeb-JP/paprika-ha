from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

    from .api import PaprikaApi
    from .coordinator import PaprikaCoordinator
    from .library import RecipeLibrary
    from .photos import RecipePhotos


class PaprikaApiConfig:
    token: str


type PaprikaConfigEntry = ConfigEntry[PaprikaApiConfig]


@dataclass
class PaprikaRuntimeData:
    client: "PaprikaApi"
    coordinator: "PaprikaCoordinator"
    library: "RecipeLibrary | None" = None
    photos: "RecipePhotos | None" = None
