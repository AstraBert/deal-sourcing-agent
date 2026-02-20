import asyncio
import json
import logging
from typing import Annotated, Any, Literal

from llama_cloud import AsyncLlamaCloud
from llama_cloud.types.beta.extracted_data import ExtractedData, InvalidExtractionData
from llama_cloud.types.file_query_params import Filter
from pydantic import BaseModel
from workflows import Context, Workflow, step
from workflows.events import Event, StartEvent, StopEvent
from workflows.resource import Resource, ResourceConfig

from .clients import agent_name, get_llama_cloud_client, project_id
from .config import (
    EXTRACTED_DATA_COLLECTION,
    ClassifyConfig,
    ExtractConfig,
    get_extraction_schema,
)

logger = logging.getLogger(__name__)

DISCRIMINATOR_FIELD = "deal_type"
DEAL_TYPES = ["buyout", "growth", "minority"]


class FileEvent(StartEvent):
    file_id: str
    file_hash: str | None = None


class Status(Event):
    level: Literal["info", "warning", "error"]
    message: str


class ClassifyJobStartedEvent(Event):
    pass


class ClassifiedEvent(Event):
    deal_type: str
    confidence: float
    reasoning: str


class ExtractJobStartedEvent(Event):
    pass


class ExtractedEvent(Event):
    data: ExtractedData


class ExtractedInvalidEvent(Event):
    """Event for extraction results that failed validation."""

    data: ExtractedData[dict[str, Any]]


class DealProcessingState(BaseModel):
    file_id: str | None = None
    filename: str | None = None
    file_hash: str | None = None
    classify_job_id: str | None = None
    deal_type: str | None = None
    extract_job_id: str | None = None


class ProcessFileWorkflow(Workflow):
    """Classify and extract key metrics from private equity deal memos.

    This workflow first identifies the deal type (buyout, growth, or minority),
    then extracts relevant financial metrics using a schema tailored to that deal type.
    """

    @step()
    async def start_classification(
        self,
        event: FileEvent,
        ctx: Context[DealProcessingState],
        llama_cloud_client: Annotated[
            AsyncLlamaCloud, Resource(get_llama_cloud_client)
        ],
        classify_config: Annotated[
            ClassifyConfig,
            ResourceConfig(
                config_file="configs/config.json",
                path_selector="classify",
                label="Deal Classification",
                description="Rules for identifying deal types: buyout, growth, or minority",
            ),
        ],
    ) -> ClassifyJobStartedEvent:
        """Identify the deal type from the document."""
        file_id = event.file_id
        logger.info(f"Processing deal document {file_id}")

        # Get file metadata
        files = await llama_cloud_client.files.query(
            filter=Filter(file_ids=[file_id])
        )
        file_metadata = files.items[0]
        filename = file_metadata.name

        ctx.write_event_to_stream(
            Status(level="info", message=f"Classifying deal: {filename}")
        )

        # Start classification job
        rules = [rule.model_dump() for rule in classify_config.rules]
        classify_job = await llama_cloud_client.classifier.jobs.create(
            file_ids=[file_id],
            rules=rules,
            mode=classify_config.settings.mode,
            parsing_configuration=classify_config.settings.parsing_config.model_dump(
                exclude_none=True
            ),
        )

        file_hash = event.file_hash or file_metadata.external_file_id

        async with ctx.store.edit_state() as state:
            state.file_id = file_id
            state.filename = filename
            state.file_hash = file_hash
            state.classify_job_id = classify_job.id

        return ClassifyJobStartedEvent()

    @step()
    async def complete_classification(
        self,
        event: ClassifyJobStartedEvent,
        ctx: Context[DealProcessingState],
        llama_cloud_client: Annotated[
            AsyncLlamaCloud, Resource(get_llama_cloud_client)
        ],
    ) -> ClassifiedEvent:
        """Wait for classification to complete and determine the deal type."""
        state = await ctx.store.get_state()
        if state.classify_job_id is None:
            raise ValueError("Classify job ID cannot be null")

        await llama_cloud_client.classifier.wait_for_completion(state.classify_job_id)
        results = await llama_cloud_client.classifier.jobs.get_results(
            state.classify_job_id
        )

        item = results.items[0]
        if item.result is None:
            raise ValueError(f"Classification failed for file {state.filename}")

        deal_type = item.result.type
        confidence = item.result.confidence
        reasoning = item.result.reasoning or ""

        logger.info(f"Deal classified as {deal_type} (confidence: {confidence:.0%})")
        ctx.write_event_to_stream(
            Status(
                level="info",
                message=f"Deal identified as {deal_type} ({confidence:.0%} confidence)",
            )
        )

        async with ctx.store.edit_state() as state:
            state.deal_type = deal_type

        return ClassifiedEvent(
            deal_type=deal_type, confidence=confidence, reasoning=reasoning
        )

    @step()
    async def start_extraction(
        self,
        event: ClassifiedEvent,
        ctx: Context[DealProcessingState],
        llama_cloud_client: Annotated[
            AsyncLlamaCloud, Resource(get_llama_cloud_client)
        ],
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
    ) -> ExtractJobStartedEvent:
        """Start extraction with the schema appropriate for the deal type."""
        state = await ctx.store.get_state()
        deal_type = event.deal_type

        # Select the appropriate extraction config
        config_map = {
            "buyout": buyout_config,
            "growth": growth_config,
            "minority": minority_config,
        }
        extract_config = config_map.get(deal_type)
        if extract_config is None:
            raise ValueError(f"Unknown deal type: {deal_type}")

        ctx.write_event_to_stream(
            Status(level="info", message=f"Extracting {deal_type} deal metrics")
        )

        extract_job = await llama_cloud_client.extraction.run(
            config=extract_config.settings.model_dump(),
            data_schema=extract_config.json_schema,
            file_id=state.file_id,
            project_id=project_id,
        )

        async with ctx.store.edit_state() as state:
            state.extract_job_id = extract_job.id

        return ExtractJobStartedEvent()

    @step()
    async def complete_extraction(
        self,
        event: ExtractJobStartedEvent,
        ctx: Context[DealProcessingState],
        llama_cloud_client: Annotated[
            AsyncLlamaCloud, Resource(get_llama_cloud_client)
        ],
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
    ) -> StopEvent:
        """Wait for extraction to complete, validate results, and save for review."""
        state = await ctx.store.get_state()
        if state.extract_job_id is None:
            raise ValueError("Extract job ID cannot be null")

        config_map = {
            "buyout": buyout_config,
            "growth": growth_config,
            "minority": minority_config,
        }
        extract_config = config_map[state.deal_type]

        await llama_cloud_client.extraction.jobs.wait_for_completion(
            state.extract_job_id
        )
        extracted_result = await llama_cloud_client.extraction.jobs.get_result(
            state.extract_job_id
        )
        extract_run = await llama_cloud_client.extraction.runs.get(
            run_id=extracted_result.run_id
        )

        extracted_event: ExtractedEvent | ExtractedInvalidEvent
        try:
            logger.info(
                f"Extracted data: {json.dumps(extracted_result.model_dump(), indent=2)}"
            )
            schema_class = get_extraction_schema(
                extract_config.json_schema,
                discriminator_field=DISCRIMINATOR_FIELD,
                discriminator_value=state.deal_type,
            )
            data = ExtractedData.from_extraction_result(
                result=extract_run,
                schema=schema_class,
                file_name=state.filename,
                file_id=state.file_id,
                file_hash=state.file_hash,
            )
            extracted_event = ExtractedEvent(data=data)
        except InvalidExtractionData as e:
            logger.error(f"Error validating extracted data: {e}", exc_info=True)
            extracted_event = ExtractedInvalidEvent(data=e.invalid_item)

        ctx.write_event_to_stream(extracted_event)

        # Save extracted data for review
        extracted_data = extracted_event.data
        data_dict = extracted_data.model_dump()

        if extracted_data.file_hash is not None:
            delete_result = await llama_cloud_client.beta.agent_data.delete_by_query(
                deployment_name=agent_name or "_public",
                collection=EXTRACTED_DATA_COLLECTION,
                filter={"file_hash": {"eq": extracted_data.file_hash}},
            )
            if delete_result.deleted_count > 0:
                logger.info(
                    f"Removed {delete_result.deleted_count} existing record(s) "
                    f"for file {extracted_data.file_name}"
                )

        item = await llama_cloud_client.beta.agent_data.agent_data(
            data=data_dict,
            deployment_name=agent_name or "_public",
            collection=EXTRACTED_DATA_COLLECTION,
        )
        logger.info(f"Saved deal metrics for {extracted_data.file_name or ''}")
        ctx.write_event_to_stream(
            Status(
                level="info",
                message=f"Saved {state.deal_type} deal metrics for {extracted_data.file_name or ''}",
            )
        )
        return StopEvent(result=item.id)


workflow = ProcessFileWorkflow(timeout=None)

if __name__ == "__main__":
    from pathlib import Path

    from dotenv import load_dotenv

    load_dotenv()
    logging.basicConfig(level=logging.INFO)

    async def main():
        file = await get_llama_cloud_client().files.create(
            file=Path("test.pdf").open("rb"),
            purpose="extract",
        )
        await workflow.run(start_event=FileEvent(file_id=file.id))

    asyncio.run(main())
