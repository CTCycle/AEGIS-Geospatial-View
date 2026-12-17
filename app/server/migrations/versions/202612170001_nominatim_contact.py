"""Replace the placeholder contact in the stored Nominatim user agent.

Runtime settings are stored in full, so a new default alone would not reach an
existing installation. A user agent that was customised is kept.
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "202612170001"
down_revision: Union[str, None] = "202612150002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_OLD = "AEGIS-Geographics/1.0 (contact: support@aegis-geographics.local)"
_NEW = (
    "AEGIS-Geographics/1.0 (contact: https://github.com/CTCycle/AEGIS-Geospatial-View)"
)


###############################################################################
def upgrade() -> None:
    op.get_bind().execute(
        sa.text(
            "UPDATE application_runtime_settings "
            "SET payload_json = json_set(payload_json, '$.nominatim.user_agent', :new) "
            "WHERE json_extract(payload_json, '$.nominatim.user_agent') = :old"
        ),
        {"new": _NEW, "old": _OLD},
    )


###############################################################################
def downgrade() -> None:
    # The previous version accepts any user agent, so the value is kept.
    pass
