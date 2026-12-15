"""Strip runtime settings that no code read and merge the GIBS timeouts.

Runtime settings are validated strictly, so a stored record that still holds
a removed field would stop the application from starting.
"""

from __future__ import annotations

import json
from typing import Any, Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "202612150001"
down_revision: Union[str, None] = "202608200001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# The capabilities lifetime was stored but never applied; the cache always
# used one hour. A record still on the old default keeps that behavior.
_OLD_CAPABILITIES_TTL = 21600
_EFFECTIVE_CAPABILITIES_TTL = 3600


###############################################################################
def upgrade() -> None:
    for record_id, payload in _stored_payloads():
        payload.pop("geospatial", None)
        payload["map"] = {"default_basemap_id": "osm_default"}
        payload.get("chat", {}).pop("max_history_messages", None)
        payload.get("rainviewer", {}).pop("tile_color_scheme", None)
        gibs = payload.get("gibs", {})
        ttl = int(gibs.get("capabilities_ttl_s", _OLD_CAPABILITIES_TTL))
        payload["gibs"] = {
            # The larger of the two timeouts was the one in effect.
            "timeout": max(
                gibs.get("timeout", 20.0), gibs.get("layer_sync_timeout", 30.0)
            ),
            "capabilities_ttl_s": (
                _EFFECTIVE_CAPABILITIES_TTL if ttl == _OLD_CAPABILITIES_TTL else ttl
            ),
        }
        _store(record_id, payload)


###############################################################################
def downgrade() -> None:
    # Fields absent from a block fall back to their defaults.
    for record_id, payload in _stored_payloads():
        _store(record_id, {**payload, "geospatial": {}, "map": {}})


###############################################################################
def _stored_payloads() -> list[tuple[int, dict[str, Any]]]:
    rows = op.get_bind().execute(
        sa.text("SELECT id, payload_json FROM application_runtime_settings")
    )
    return [(row.id, json.loads(row.payload_json)) for row in rows]


###############################################################################
def _store(record_id: int, payload: dict[str, Any]) -> None:
    op.get_bind().execute(
        sa.text(
            "UPDATE application_runtime_settings SET payload_json = :payload "
            "WHERE id = :id"
        ),
        {"payload": json.dumps(payload), "id": record_id},
    )
