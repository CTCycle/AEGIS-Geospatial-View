from __future__ import annotations
import base64
import time
import pytest
from server.services.geospatial.render_capture import (
    MAX_CAPTURE_BASE64_CHARS,
    RenderCapture,
    RenderCaptureStore,
)
from server.services.geospatial.raster_tiles import (
    build_wms_tile_template,
    build_wmts_tile_template,
)


# --- test_render_capture_store.py ---


###############################################################################
def _png_base64() -> str:
    # Minimal 1x1 PNG payload.
    return base64.b64encode(
        bytes.fromhex(
            "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
            "1f15c4890000000d49444154789c626001000000ffff03000006000557"
            "bfabd40000000049454e44ae426082"
        )
    ).decode("ascii")


###############################################################################
def test_save_and_get_round_trips_by_run_identity() -> None:
    store = RenderCaptureStore()
    capture = store.save(
        run_id="run-1",
        map_session_id="map-1",
        collection_revision=2,
        mime_type="image/jpeg",
        image_base64=_png_base64(),
        width=640,
        height=480,
        viewport_bounds=[-73.0, 40.0, -72.0, 41.0],
    )

    assert isinstance(capture, RenderCapture)
    assert capture.run_id == "run-1"
    assert capture.collection_revision == 2
    assert capture.viewport_bounds == (-73.0, 40.0, -72.0, 41.0)

    found = store.get("run-1", "map-1", 2)
    assert found is not None
    assert found.image_base64 == _png_base64()
    assert len(store) == 1

    assert store.get("run-1", "map-1", 3) is None
    assert store.get("run-2", "map-1", 2) is None


###############################################################################
def test_save_rejects_invalid_mime_size_base64_and_identity() -> None:
    store = RenderCaptureStore()
    payload = _png_base64()
    with pytest.raises(ValueError, match="mime"):
        store.save(
            run_id="run-1",
            map_session_id="map-1",
            collection_revision=1,
            mime_type="image/gif",
            image_base64=payload,
            width=10,
            height=10,
        )
    with pytest.raises(ValueError, match="base64"):
        store.save(
            run_id="run-1",
            map_session_id="map-1",
            collection_revision=1,
            mime_type="image/jpeg",
            image_base64="not-base64!!",
            width=10,
            height=10,
        )
    with pytest.raises(ValueError, match="size"):
        store.save(
            run_id="run-1",
            map_session_id="map-1",
            collection_revision=1,
            mime_type="image/jpeg",
            image_base64="A" * (MAX_CAPTURE_BASE64_CHARS + 1),
            width=10,
            height=10,
        )
    with pytest.raises(ValueError, match="run_id"):
        store.save(
            run_id="",
            map_session_id="map-1",
            collection_revision=1,
            mime_type="image/jpeg",
            image_base64=payload,
            width=10,
            height=10,
        )
    with pytest.raises(ValueError, match="width"):
        store.save(
            run_id="run-1",
            map_session_id="map-1",
            collection_revision=1,
            mime_type="image/jpeg",
            image_base64=payload,
            width=0,
            height=10,
        )


###############################################################################
def test_delete_for_run_removes_all_captures_for_that_run() -> None:
    store = RenderCaptureStore()
    payload = _png_base64()
    store.save(
        run_id="run-1",
        map_session_id="map-1",
        collection_revision=1,
        mime_type="image/jpeg",
        image_base64=payload,
        width=10,
        height=10,
    )
    store.save(
        run_id="run-1",
        map_session_id="map-2",
        collection_revision=1,
        mime_type="image/jpeg",
        image_base64=payload,
        width=10,
        height=10,
    )
    store.save(
        run_id="run-2",
        map_session_id="map-1",
        collection_revision=1,
        mime_type="image/jpeg",
        image_base64=payload,
        width=10,
        height=10,
    )

    assert store.delete_for_run("run-1") == 2
    assert len(store) == 1
    assert store.get("run-1", "map-1", 1) is None
    assert store.get("run-2", "map-1", 1) is not None


###############################################################################
def test_ttl_expiry_reclaims_stale_captures() -> None:
    store = RenderCaptureStore(ttl_seconds=1.0)
    payload = _png_base64()
    store.save(
        run_id="run-1",
        map_session_id="map-1",
        collection_revision=1,
        mime_type="image/jpeg",
        image_base64=payload,
        width=10,
        height=10,
    )
    assert store.get("run-1", "map-1", 1) is not None

    # A capture recorded beyond the TTL is reclaimed on read.
    stale = RenderCaptureStore(ttl_seconds=1.0)
    stale._captures[("run-1", "map-1", 1)] = RenderCapture(
        run_id="run-1",
        map_session_id="map-1",
        collection_revision=1,
        mime_type="image/jpeg",
        image_base64=payload,
        width=10,
        height=10,
        viewport_bounds=None,
        captured_at=time.time() - 60.0,
    )
    assert stale.get("run-1", "map-1", 1) is None
    assert len(stale) == 0


###############################################################################
def test_clear_empties_the_store() -> None:
    store = RenderCaptureStore()
    store.save(
        run_id="run-1",
        map_session_id="map-1",
        collection_revision=1,
        mime_type="image/jpeg",
        image_base64=_png_base64(),
        width=10,
        height=10,
    )
    store.bind_map_view("run-1", {"zoom": 5})
    store.clear()
    assert len(store) == 0
    assert store.map_view_for_run("run-1") is None


###############################################################################
def test_viewport_expiry_reclaims_unread_runs(monkeypatch) -> None:
    store = RenderCaptureStore(ttl_seconds=1.0)
    monkeypatch.setattr(time, "time", lambda: 100.0)
    store.bind_map_view("old-run", {"zoom": 5})
    monkeypatch.setattr(time, "time", lambda: 102.0)
    store.bind_map_view("new-run", {"zoom": 6})
    assert "old-run" not in store._map_views
    assert store.map_view_for_run("new-run") == {"zoom": 6}


###############################################################################
def test_user_attachment_binds_once_to_a_run_of_its_conversation() -> None:
    store = RenderCaptureStore()
    attachment_id = store.save_attachment(
        conversation_id="conv-1",
        mime_type="image/png",
        image_base64=_png_base64(),
        width=1,
        height=1,
    )
    assert not store.has_attachment(attachment_id, "conv-2")
    assert not store.bind_attachment(attachment_id, "conv-2", "run-1")
    assert store.bind_attachment(attachment_id, "conv-1", "run-1")
    assert not store.bind_attachment(attachment_id, "conv-1", "run-2")
    attachment = store.attachment_for_run("run-1")
    assert attachment is not None and attachment.mime_type == "image/png"
    store.delete_for_run("run-1")
    assert store.attachment_for_run("run-1") is None


# --- test_raster_tiles.py ---


###############################################################################
def test_builds_complete_wms_template() -> None:
    template = build_wms_tile_template(
        url="https://example.test/wms",
        layer_id="layer",
        crs="EPSG:3857",
        image_format="image/png",
        style="default",
        time="2026-06-18",
        version="1.1.1",
        exceptions="application/vnd.ogc.se_inimage",
    )

    assert "service=WMS" in template
    assert "request=GetMap" in template
    assert "layers=layer" in template
    assert "srs=EPSG:3857" in template
    assert "bbox={bbox-epsg-3857}" in template
    assert "width=256" in template
    assert "height=256" in template
    assert "transparent=true" in template
    assert "time=2026-06-18" in template


###############################################################################
def test_builds_complete_wmts_template() -> None:
    template = build_wmts_tile_template(
        url="https://example.test/wmts",
        layer_id="layer",
        style="default",
        image_format="image/png",
        tile_matrix_set="GoogleMapsCompatible_Level9",
        time="2026-06-18",
    )

    assert "service=WMTS" in template
    assert "request=GetTile" in template
    assert "layer=layer" in template
    assert "style=default" in template
    assert "tilematrixset=GoogleMapsCompatible_Level9" in template
    assert "tilematrix=GoogleMapsCompatible_Level9:{z}" in template
    assert "tilerow={y}" in template
    assert "tilecol={x}" in template
    assert "format=image/png" in template
    assert "time=2026-06-18" in template
