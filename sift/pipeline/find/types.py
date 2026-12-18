"""Entity types: which fields each kind of thing has, how each field is
normalized, which schema.org types describe it, and where its candidates come
from. Adding a type is mostly adding an entry to TYPES."""

from __future__ import annotations

from dataclasses import dataclass

from sift.pipeline.verticals import VERTICALS, Vertical, generic_fields


@dataclass(frozen=True, slots=True)
class FieldSpec:
    name: str
    # text | company | role | location | money | currency | date | year | url
    # | int | float | bool | list
    kind: str


@dataclass(frozen=True, slots=True)
class EntityType:
    name: str
    fields: tuple[FieldSpec, ...]
    verticals: tuple[Vertical, ...]  # candidate sources (existing list verticals)
    schema_types: frozenset[str]  # schema.org @type values describing it
    schema_suffixes: tuple[str, ...] = ()  # e.g. "Event" matches "MusicEvent"
    providers: tuple[str, ...] = ()  # extra providers by name (any engine list)
    key: tuple[str, ...] = ("name",)  # fields that identify one entity
    fetch_pages: bool = True  # read schema.org JSON-LD from result pages

    def field_names(self) -> list[str]:
        return [f.name for f in self.fields]

    def kind(self, name: str) -> str:
        return next((f.kind for f in self.fields if f.name == name), "text")

    def describes(self, schema_type: str) -> bool:
        return schema_type in self.schema_types or schema_type.endswith(self.schema_suffixes)


def _f(*specs: str) -> tuple[FieldSpec, ...]:
    """ "name:kind" strings -> FieldSpecs."""
    return tuple(FieldSpec(*s.split(":")) for s in specs)


# Sources that existing verticals don't cover.
_PEOPLE_WEB = Vertical("people-web", "list", categories="general", parse=generic_fields)
_EVENTS = Vertical("events", "list", categories="general", per_site=5, parse=generic_fields)
_PAPERS = Vertical("papers", "list", categories="science", parse=generic_fields)
_PLACES_WEB = Vertical("places-web", "list", categories="general", parse=generic_fields)

TYPES: dict[str, EntityType] = {
    "person": EntityType(
        "person",
        _f(
            "name:text",
            "title:role",
            "company:company",
            "location:location",
            "profile_url:url",
            "platform:text",
        ),
        verticals=(VERTICALS["people"], _PEOPLE_WEB),
        schema_types=frozenset({"Person"}),
        key=("name", "company"),
    ),
    "job": EntityType(
        "job",
        _f(
            "title:role",
            "company:company",
            "location:location",
            "remote:bool",
            "salary:money",
            "currency:currency",
            "employment_type:text",
            "posted:date",
            "url:url",
        ),
        verticals=(VERTICALS["jobs"],),
        schema_types=frozenset({"JobPosting"}),
        key=("title", "company", "location"),
    ),
    "product": EntityType(
        "product",
        _f(
            "name:text",
            "brand:company",
            "price:money",
            "currency:currency",
            "availability:text",
            "rating:float",
            "reviews:int",
            "url:url",
        ),
        verticals=(VERTICALS["shopping"],),
        schema_types=frozenset({"Product", "ProductGroup"}),
        key=("name", "brand"),
    ),
    "place": EntityType(
        "place",
        _f(
            "name:text",
            "address:text",
            "phone:text",
            "opening_hours:text",
            "rating:float",
            "website:url",
            "lat:float",
            "lon:float",
            "url:url",
        ),
        verticals=(VERTICALS["places"], _PLACES_WEB),
        schema_types=frozenset(
            {
                "Place",
                "LocalBusiness",
                "Restaurant",
                "CafeOrCoffeeShop",
                "Bakery",
                "BarOrPub",
                "Hotel",
                "Museum",
                "Library",
                "TouristAttraction",
                "ExerciseGym",
            }
        ),
        schema_suffixes=("Business", "Store", "Restaurant", "Shop"),
        key=("name", "address"),
    ),
    "event": EntityType(
        "event",
        _f(
            "name:text",
            "start_date:date",
            "end_date:date",
            "location:location",
            "venue:text",
            "organizer:text",
            "url:url",
        ),
        verticals=(_EVENTS,),
        schema_types=frozenset({"Event"}),
        schema_suffixes=("Event",),
        key=("name", "start_date"),
    ),
    "paper": EntityType(
        "paper",
        _f(
            "title:text",
            "authors:list",
            "year:year",
            "venue:text",
            "doi:text",
            "cited_by:int",
            "url:url",
        ),
        verticals=(_PAPERS,),
        schema_types=frozenset({"ScholarlyArticle"}),
        providers=("openalex", "arxiv"),
        key=("title",),
        fetch_pages=False,  # OpenAlex/arXiv already return the metadata
    ),
}
