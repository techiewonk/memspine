"""Switch manifests and generations in the SQL database."""

from __future__ import annotations

import json

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from memspine.providers.switching.models import ProjectionGeneration, ProjectionSwitchManifest
from memspine.services.storage.provider_tables import _generation_rows, _switch_rows
from memspine.services.storage.sqlite.schema import metadata as _switch_metadata


class SqlProjectionSwitchStore:
    """Durable generation and switch manifest storage using SQLAlchemy Core."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def create_schema(self) -> None:
        async with self._engine.begin() as connection:
            await connection.run_sync(_switch_metadata.create_all)

    async def get_generation(
        self, deployment_id: str, logical_service_id: str, generation_id: str
    ) -> ProjectionGeneration:
        async with self._engine.connect() as connection:
            row = (
                await connection.execute(
                    select(_generation_rows.c.payload).where(
                        _generation_rows.c.deployment_id == deployment_id,
                        _generation_rows.c.logical_service_id == logical_service_id,
                        _generation_rows.c.generation_id == generation_id,
                    )
                )
            ).first()
        if row is None:
            raise KeyError(
                f"unknown projection generation {deployment_id}/{logical_service_id}/{generation_id}"
            )
        return ProjectionGeneration.model_validate_json(json.dumps(row.payload))

    async def save_generation(
        self, generation: ProjectionGeneration, *, expected_revision: int | None
    ) -> None:
        key = (generation.deployment_id, generation.logical_service_id, generation.generation_id)
        async with self._engine.begin() as connection:
            current = (
                await connection.execute(
                    select(_generation_rows.c.revision).where(
                        _generation_rows.c.deployment_id == key[0],
                        _generation_rows.c.logical_service_id == key[1],
                        _generation_rows.c.generation_id == key[2],
                    )
                )
            ).scalar_one_or_none()
            if current != expected_revision:
                raise RuntimeError("projection generation revision changed concurrently")
            revision = 1 if current is None else current + 1
            value = generation.model_copy(update={"revision": revision})
            payload = value.model_dump(mode="json")
            if current is None:
                await connection.execute(
                    _generation_rows.insert().values(
                        deployment_id=key[0],
                        logical_service_id=key[1],
                        generation_id=key[2],
                        status=value.status.value,
                        revision=revision,
                        payload=payload,
                    )
                )
            else:
                result = await connection.execute(
                    update(_generation_rows)
                    .where(
                        _generation_rows.c.deployment_id == key[0],
                        _generation_rows.c.logical_service_id == key[1],
                        _generation_rows.c.generation_id == key[2],
                        _generation_rows.c.revision == current,
                    )
                    .values(status=value.status.value, revision=revision, payload=payload)
                )
                if result.rowcount != 1:
                    raise RuntimeError("projection generation revision changed concurrently")

    async def get_switch(self, switch_id: str) -> ProjectionSwitchManifest | None:
        async with self._engine.connect() as connection:
            row = (
                await connection.execute(
                    select(_switch_rows.c.payload).where(_switch_rows.c.switch_id == switch_id)
                )
            ).first()
        return (
            ProjectionSwitchManifest.model_validate_json(json.dumps(row.payload)) if row else None
        )

    async def save_switch(
        self, manifest: ProjectionSwitchManifest, *, expected_revision: int | None
    ) -> None:
        async with self._engine.begin() as connection:
            current = await connection.scalar(
                select(_switch_rows.c.revision).where(
                    _switch_rows.c.switch_id == manifest.switch_id
                )
            )
            if current != expected_revision:
                raise RuntimeError("projection switch revision changed concurrently")
            revision = 1 if current is None else current + 1
            value = manifest.model_copy(update={"revision": revision})
            if current is None:
                await connection.execute(
                    _switch_rows.insert().values(
                        switch_id=value.switch_id,
                        deployment_id=value.deployment_id,
                        status=value.status.value,
                        revision=revision,
                        payload=value.model_dump(mode="json"),
                    )
                )
            else:
                result = await connection.execute(
                    update(_switch_rows)
                    .where(
                        _switch_rows.c.switch_id == value.switch_id,
                        _switch_rows.c.revision == current,
                    )
                    .values(
                        status=value.status.value,
                        revision=revision,
                        payload=value.model_dump(mode="json"),
                    )
                )
                if result.rowcount != 1:
                    raise RuntimeError("projection switch revision changed concurrently")
