from __future__ import annotations

from typing import Any, Mapping, cast

from pydantic import ValidationError
from server.common.time import utc_now_naive
from server.configurations.settings import AppSettings
from server.repositories.database.sqlite import SQLiteRepository
from server.repositories.schemas.models import ApplicationRuntimeSettingsRecord


RUNTIME_SETTINGS_SCHEMA_VERSION = 1


###############################################################################
class RuntimeSettingsRepository:
    """Typed persistence boundary for application-editable runtime settings."""

    # -------------------------------------------------------------------------
    def __init__(self, database: SQLiteRepository) -> None:
        self._session_factory = database.session

    # -------------------------------------------------------------------------
    def get(self) -> AppSettings | None:
        with self._session_factory() as session:
            record = session.get(ApplicationRuntimeSettingsRecord, 1)
            if record is None:
                return None
            return self._validate_record(record)

    # -------------------------------------------------------------------------
    def get_required(self) -> AppSettings:
        settings = self.get()
        if settings is None:
            raise RuntimeError(
                "The application runtime settings record is missing; database initialization must seed it."
            )
        return settings

    # -------------------------------------------------------------------------
    def initialize_defaults(self) -> AppSettings:
        existing = self.get()
        if existing is not None:
            return existing

        with self._session_factory() as session:
            existing_record = session.get(ApplicationRuntimeSettingsRecord, 1)
            if existing_record is not None:
                return self._validate_record(existing_record)
            session.add(
                ApplicationRuntimeSettingsRecord(
                    id=1,
                    schema_version=RUNTIME_SETTINGS_SCHEMA_VERSION,
                    payload_json=AppSettings().runtime_payload(),
                )
            )
            session.commit()

        return self.get_required()

    # -------------------------------------------------------------------------
    def _replace(self, payload: Mapping[str, Any]) -> AppSettings:
        settings = self._validated(payload)
        with self._session_factory() as session:
            record = session.get(ApplicationRuntimeSettingsRecord, 1)
            if record is None:
                raise RuntimeError(
                    "The application runtime settings record is missing; database initialization must seed it."
                )
            record.schema_version = RUNTIME_SETTINGS_SCHEMA_VERSION
            record.payload_json = settings.runtime_payload()
            record.updated_at = utc_now_naive()
            session.commit()
        return self.get_required()

    # -------------------------------------------------------------------------
    def update(self, patch: Mapping[str, Any]) -> AppSettings:
        merged = self.get_required().runtime_payload()
        unknown = sorted(set(patch.keys()) - set(AppSettings.model_fields))
        if unknown:
            raise ValueError(
                "Unsupported runtime settings blocks: " + ", ".join(unknown)
            )
        for block, value in patch.items():
            if not isinstance(value, Mapping):
                raise ValueError(f"Runtime settings block '{block}' must be an object.")
            nested = dict(cast(Mapping[str, Any], value))
            unknown_fields = sorted(set(nested) - set(merged[block]))
            if unknown_fields:
                raise ValueError(
                    f"Unsupported runtime settings in {block}: "
                    + ", ".join(unknown_fields)
                )
            merged[block].update(nested)
        return self._replace(merged)

    # -------------------------------------------------------------------------
    @staticmethod
    def _validated(payload: Mapping[str, Any]) -> AppSettings:
        missing = sorted(set(AppSettings.model_fields) - set(payload.keys()))
        unknown = sorted(set(payload.keys()) - set(AppSettings.model_fields))
        if missing:
            raise ValueError("Missing runtime settings blocks: " + ", ".join(missing))
        if unknown:
            raise ValueError(
                "Unsupported runtime settings blocks: " + ", ".join(unknown)
            )
        try:
            return AppSettings.model_validate(dict(payload))
        except ValidationError as exc:
            raise ValueError(f"Invalid application runtime settings: {exc}") from exc

    # -------------------------------------------------------------------------
    def _validate_record(self, record: ApplicationRuntimeSettingsRecord) -> AppSettings:
        if record.schema_version != RUNTIME_SETTINGS_SCHEMA_VERSION:
            raise RuntimeError(
                f"Unsupported application runtime settings schema version {record.schema_version}."
            )
        try:
            return self._validated(record.payload_json)
        except ValueError as exc:
            raise RuntimeError(
                "Persisted application runtime settings are invalid; refusing to fall back to defaults."
            ) from exc
