from __future__ import annotations

from server.common.logger import logger
from server.repositories.credential_material import (
    CredentialEncryptionMaterialRepository,
    seed_credential_encryption_material,
)
from server.repositories.database.migration_runner import (
    MigrationResult,
    synchronize_database,
)
from server.repositories.database.sqlite import SQLiteRepository
from server.repositories.model_settings import ModelSettingsRepository
from server.repositories.runtime_settings import RuntimeSettingsRepository
from server.repositories.schemas.models import ApplicationRuntimeSettingsRecord


###############################################################################
def required_seed_data_missing(database: SQLiteRepository) -> bool:
    return (
        CredentialEncryptionMaterialRepository(database).get_active_material() is None
        or not ModelSettingsRepository(database).has_required()
        or database.count_records(ApplicationRuntimeSettingsRecord) == 0
    )


###############################################################################
def initialize_database(database: SQLiteRepository) -> MigrationResult:
    def seed_required_data() -> None:
        seed_credential_encryption_material(database)
        ModelSettingsRepository(database).seed_required()
        RuntimeSettingsRepository(database).initialize_defaults()

    result = synchronize_database(
        database,
        on_ready=seed_required_data,
        on_ready_required=lambda: required_seed_data_missing(database),
    )
    logger.info(
        "SQLite database is ready: fresh=%s, migrations_applied=%s",
        result.fresh_database,
        result.migrations_applied,
    )
    return result


###############################################################################
