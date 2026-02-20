from typing import Annotated, Any

import jsonref
from workflows import Workflow, step
from workflows.events import StartEvent, StopEvent
from workflows.resource import Resource, ResourceConfig

from .config import EXTRACTED_DATA_COLLECTION, ExtractConfig, create_union_schema

DISCRIMINATOR_FIELD = "deal_type"


class MetadataResponse(StopEvent):
    json_schema: dict[str, Any]
    extracted_data_collection: str
    schemas: dict[str, dict[str, Any]] | None = None
    discriminator_field: str | None = None


def get_presentation_schema(
    buyout_config: Annotated[
        ExtractConfig,
        ResourceConfig(
            config_file="configs/config.json",
            path_selector="extract-buyout",
            label="Buyout Extraction",
            description="Schema for extracting metrics from buyout deals",
        ),
    ],
    growth_config: Annotated[
        ExtractConfig,
        ResourceConfig(
            config_file="configs/config.json",
            path_selector="extract-growth",
            label="Growth Extraction",
            description="Schema for extracting metrics from growth deals",
        ),
    ],
    minority_config: Annotated[
        ExtractConfig,
        ResourceConfig(
            config_file="configs/config.json",
            path_selector="extract-minority",
            label="Minority Extraction",
            description="Schema for extracting metrics from minority deals",
        ),
    ],
) -> dict[str, Any]:
    """Build a unified schema for the UI that includes all deal type schemas."""
    schemas = {
        "buyout": buyout_config.json_schema,
        "growth": growth_config.json_schema,
        "minority": minority_config.json_schema,
    }
    union_schema = create_union_schema(schemas, discriminator_field=DISCRIMINATOR_FIELD)
    return {
        "json_schema": union_schema,
        "schemas": schemas,
        "discriminator_field": DISCRIMINATOR_FIELD,
    }


class MetadataWorkflow(Workflow):
    """Provide extraction schemas and configuration for deal processing."""

    @step
    async def get_metadata(
        self,
        _: StartEvent,
        presentation: Annotated[dict[str, Any], Resource(get_presentation_schema)],
    ) -> MetadataResponse:
        """Return the combined schema and storage settings for the review interface."""
        json_schema = jsonref.replace_refs(presentation["json_schema"], proxies=False)
        return MetadataResponse(
            json_schema=json_schema,
            extracted_data_collection=EXTRACTED_DATA_COLLECTION,
            schemas=presentation["schemas"],
            discriminator_field=presentation["discriminator_field"],
        )


workflow = MetadataWorkflow(timeout=None)
