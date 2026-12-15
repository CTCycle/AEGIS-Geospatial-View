"""Drop the reference tables.

Startup seeded them from the JSON catalog, but nothing read them back: the
services load the same catalog files directly.
"""

from __future__ import annotations

from importlib import import_module
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "202612150002"
down_revision: Union[str, None] = "202612150001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Dependents first, so that no foreign key is left dangling.
_TABLES = (
    "reference_country_aliases",
    "reference_countries",
    "reference_geospatial_layer_aliases",
    "reference_geospatial_layer_keywords",
    "reference_geospatial_layers",
    "reference_gibs_layer_defaults",
    "reference_gibs_tile_matrix_sets",
)


###############################################################################
def upgrade() -> None:
    for table in _TABLES:
        op.drop_table(table)


###############################################################################
def downgrade() -> None:
    # Restores the empty tables; the previous version seeds them at startup.
    baseline = import_module("server.migrations.versions.202608200001_initial_schema")
    for statement in baseline._SCHEMA_STATEMENTS:
        if any(f" {table} (" in statement for table in _TABLES):
            op.execute(sa.text(statement))
