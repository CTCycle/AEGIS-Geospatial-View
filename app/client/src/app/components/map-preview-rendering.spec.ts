import { DEFAULT_BASE_TILE_PROXY_URL, VALUE_ENCODING_RAMP } from '../core/constants';
import { MapOverlayEntry, MapSession } from '../core/types';
import {
  addOverlayLayers,
  allTargetsInView,
  applyOverlayLayerOrder,
  computeFitPadding,
  computeFrameInsets,
  featureAnchors,
  buildStyle,
  getOverlayLayerIds,
  isGeoJsonOverlay,
  normalizeBounds,
  orderOverlayEntries,
  reconcileOverlayOrder,
  recordBooleanEqual,
  recordNumberEqual,
  renderedRecordCount,
} from './map-preview-rendering';

describe('map-preview-rendering', () => {
  const makeMapSession = (overlays: MapOverlayEntry[]): MapSession => ({
    session_id: 'map-1',
    resolved_location: { label: 'Test', latitude: 0, longitude: 0 },
    basemap_id: 'osm_default',
    viewport: { center_latitude: 0, center_longitude: 0, radius_m: 2500 },
    overlay_collection: {
      collection_id: 'active-map',
      revision: 0,
      instances: overlays.map((overlay) => ({
        instance_id: overlay.id,
        capability_id: overlay.capability_id || overlay.id,
        label: overlay.label,
        provider: overlay.provider,
        overlay_type: overlay.type,
        rendering_mode: overlay.rendering_mode || overlay.type,
        scope_key: 'global',
        scope: { kind: 'global' },
        visible: overlay.visible !== false,
        opacity: overlay.default_opacity ?? 1,
        render_variant: {},
        descriptor: overlay as never,
      })),
    },
  });

  for (const mode of ['graduated', 'heatmap'] as const) {
    for (const max of [0, 100]) {
      it(`renders ${mode} with maximum ${max} without clustering`, () => {
        const sources: Array<Record<string, unknown>> = [];
        const layers: Array<Record<string, unknown>> = [];
        const map = {addSource: (_id: string, source: Record<string, unknown>) => sources.push(source),
                     addLayer: (layer: Record<string, unknown>) => layers.push(layer)};
        const overlay: MapOverlayEntry = {id: 'grid', label: 'Grid', provider: 'test', type: 'geojson',
          rendering_mode: 'clustered-points', data: {type: 'FeatureCollection', features: []},
          value_encoding: {mode, field: 'rain', min: 0, max}};
        expect(addOverlayLayers(map as never, makeMapSession([overlay]))[0].status).toBe('loaded');
        expect(sources[0]['cluster']).toBeUndefined();
        expect(layers[0]['type']).toBe(mode === 'heatmap' ? 'heatmap' : 'circle');
        expect(getOverlayLayerIds(overlay)).toEqual(layers.map((layer) => String(layer['id'])));
        const paint = layers[0]['paint'] as Record<string, unknown>;
        const encoded = paint[mode === 'heatmap' ? 'heatmap-weight' : 'circle-radius'];
        expect(Array.isArray(encoded)).toBe(max !== 0);
      });
    }
  }

  it('shades graduated per-area values as a fill instead of vertex circles', () => {
    const layers: Array<Record<string, unknown>> = [];
    const map = {addSource: () => undefined, addLayer: (layer: Record<string, unknown>) => layers.push(layer)};
    const overlay: MapOverlayEntry = {id: 'regions', label: 'Regions', provider: 'test', type: 'geojson',
      rendering_mode: 'choropleth', geometry_type: 'Polygon', data: {type: 'FeatureCollection', features: []},
      value_encoding: {mode: 'graduated', field: 'joined_count', min: 0, max: 6}};
    expect(addOverlayLayers(map as never, makeMapSession([overlay]))[0].status).toBe('loaded');
    expect(layers.map((layer) => layer['type'])).toEqual(['fill']);
    expect(getOverlayLayerIds(overlay)).toEqual(layers.map((layer) => String(layer['id'])));
  });

  for (const value_encoding of [undefined, {mode: 'graduated', field: 'magnitude', min: 4, max: 6}] as const) {
    it(`draws the area and the points of a mixed layer ${value_encoding ? 'with' : 'without'} values`, () => {
      const layers: Array<Record<string, unknown>> = [];
      const map = {addSource: () => undefined, addLayer: (layer: Record<string, unknown>) => layers.push(layer)};
      const overlay: MapOverlayEntry = {id: 'near', label: 'Near', provider: 'test', type: 'geojson',
        rendering_mode: value_encoding ? 'circles' : 'geojson', geometry_type: 'Mixed',
        data: {type: 'FeatureCollection', features: []}, value_encoding};
      expect(addOverlayLayers(map as never, makeMapSession([overlay]))[0].status).toBe('loaded');
      expect(layers.map((layer) => layer['type'])).toEqual(['fill', 'line', 'circle']);
      expect(layers.every((layer) => layer['filter'])).toBeTrue();
      expect(getOverlayLayerIds(overlay)).toEqual(layers.map((layer) => String(layer['id'])));
    });
  }

  it('shades a flat choropleth domain with the low ramp colour, not the hotspot colour', () => {
    const layers: Array<Record<string, unknown>> = [];
    const map = {addSource: () => undefined, addLayer: (layer: Record<string, unknown>) => layers.push(layer)};
    const overlay: MapOverlayEntry = {id: 'flat', label: 'Flat', provider: 'test', type: 'geojson',
      rendering_mode: 'choropleth', geometry_type: 'Polygon', data: {type: 'FeatureCollection', features: []},
      value_encoding: {mode: 'graduated', field: 'joined_count', min: 0, max: 0}};
    addOverlayLayers(map as never, makeMapSession([overlay]));
    expect((layers[0]['paint'] as Record<string, unknown>)['fill-color']).toBe(VALUE_ENCODING_RAMP.low);
  });

  it('compares boolean records by keys and values', () => {
    expect(recordBooleanEqual({ a: true }, { a: true })).toBeTrue();
    expect(recordBooleanEqual({ a: true }, { a: false })).toBeFalse();
    expect(recordBooleanEqual({ a: true }, { a: true, b: false })).toBeFalse();
  });

  it('compares number records by keys and values', () => {
    expect(recordNumberEqual({ a: 0.5 }, { a: 0.5 })).toBeTrue();
    expect(recordNumberEqual({ a: 0.5 }, { a: 0.6 })).toBeFalse();
    expect(recordNumberEqual({ a: 0.5 }, { a: 0.5, b: 1 })).toBeFalse();
  });

  it('reconciles saved overlay order by retaining valid IDs and appending new entries', () => {
    const overlays = [
      { id: 'raster', label: 'Raster', provider: 'x', type: 'tile' },
      { id: 'vector', label: 'Vector', provider: 'x', type: 'geojson' },
      { id: 'new', label: 'New', provider: 'x', type: 'tile' },
    ] as MapOverlayEntry[];

    expect(reconcileOverlayOrder(overlays, ['vector', 'removed', 'vector'])).toEqual([
      'vector', 'raster', 'new',
    ]);
    expect(orderOverlayEntries(overlays, ['new', 'raster']).map((overlay) => overlay.id)).toEqual([
      'new', 'raster', 'vector',
    ]);
  });

  it('moves overlay layer groups to the requested front-to-back order without moving the basemap', () => {
    const overlays = [
      { id: 'clustered', label: 'Clustered', provider: 'x', type: 'geojson', rendering_mode: 'clustered-points' },
      { id: 'raster', label: 'Raster', provider: 'x', type: 'tile' },
      { id: 'vector', label: 'Vector', provider: 'x', type: 'geojson' },
    ] as MapOverlayEntry[];
    const layerStack = [
      'basemap',
      'overlay-layer-raster',
      'overlay-layer-clustered-clusters',
      'overlay-layer-clustered-cluster-count',
      'overlay-layer-clustered-points',
      'overlay-layer-vector',
    ];
    const map = {
      getLayer: (id: string) => layerStack.includes(id) ? { id } : undefined,
      moveLayer: (id: string) => {
        const index = layerStack.indexOf(id);
        if (index >= 0) {
          layerStack.push(...layerStack.splice(index, 1));
        }
      },
    };

    applyOverlayLayerOrder(map as never, overlays, ['clustered', 'raster', 'vector']);

    expect(layerStack).toEqual([
      'basemap',
      'overlay-layer-vector',
      'overlay-layer-raster',
      'overlay-layer-clustered-clusters',
      'overlay-layer-clustered-cluster-count',
      'overlay-layer-clustered-points',
    ]);
  });

  it('returns null for malformed bounds', () => {
    expect(normalizeBounds([12.4, Number.NaN, 13.1, 42.1])).toBeNull();
    expect(normalizeBounds([12.4, 41.9, 13.1] as unknown)).toBeNull();
  });

  it('returns maplibre bounds for finite tuples', () => {
    expect(normalizeBounds([12.4, 41.9, 13.1, 42.1])).toEqual([[12.4, 41.9], [13.1, 42.1]]);
    expect(normalizeBounds([172, 51, -130, 71])).toEqual([[172, 51], [230, 71]]);
  });

  it('uses the proxied default OSM basemap tile URL', () => {
    const style = buildStyle();
    const basemapSource = style.sources['basemap'] as { tiles?: string[] };
    expect(basemapSource.tiles?.[0]).toBe(DEFAULT_BASE_TILE_PROXY_URL);
  });

  it('inverts the brightness ramp only for the dark basemap', () => {
    const paintOf = (basemapId: string) => (buildStyle({ basemap_id: basemapId } as never).layers[0] as unknown as { paint: Record<string, number> }).paint;
    const dark = paintOf('osm_dark');
    expect(dark['raster-brightness-min']).toBeGreaterThan(dark['raster-brightness-max']);
    expect(paintOf('osm_default')).toEqual({});
  });

  it('caps the source zoom of basemaps whose tiles stop below the default', () => {
    const sourceMax = (basemapId: string) => (buildStyle({ basemap_id: basemapId } as never).sources['basemap'] as { maxzoom?: number }).maxzoom;
    expect(sourceMax('osm_terrain')).toBe(17);
    expect(sourceMax('osm_default')).toBe(19);
  });

  it('does not silently substitute OSM when a non-OSM descriptor is unavailable', () => {
    const style = buildStyle({
      basemap_id: 'esri_world_imagery',
      basemap: {
        id: 'esri_world_imagery',
        label: 'Satellite Imagery',
        provider: 'arcgis',
        render_status: 'unavailable',
        unavailable_reason: 'render_descriptor_missing',
      },
    } as never);
    const basemapSource = style.sources['basemap'] as { tiles?: string[] };
    expect(basemapSource.tiles).toEqual([]);
  });

  it('treats GeoJSON rendering modes as GeoJSON when descriptor metadata is sparse', () => {
    const baseOverlay = {
      id: 'mode-only',
      label: 'Mode only',
      provider: 'fixture',
      type: 'feature-layer',
      url: '/features.geojson',
    } as MapOverlayEntry;

    for (const rendering_mode of ['geojson', 'arcgis-geojson', 'clustered-points', 'choropleth', 'camera-points']) {
      expect(isGeoJsonOverlay({ ...baseOverlay, rendering_mode })).toBeTrue();
    }
    expect(isGeoJsonOverlay({ ...baseOverlay, rendering_mode: 'camera-points', url: null })).toBeFalse();
  });

  const renderCases: Array<{
    mode: string;
    overlay: Partial<MapOverlayEntry>;
    sourceType?: string;
    layerType?: string;
    status?: 'loaded' | 'metadata-only';
  }> = [
    {
      mode: 'xyz',
      overlay: { type: 'tile', url: 'https://example.test/{z}/{x}/{y}.png' },
      sourceType: 'raster',
      layerType: 'raster',
    },
    {
      mode: 'raster-tile',
      overlay: { type: 'raster-tile', url: 'https://example.test/{z}/{x}/{y}.png' },
      sourceType: 'raster',
      layerType: 'raster',
    },
    {
      mode: 'wms',
      overlay: { type: 'wms', url: 'https://example.test/wms', layers: 'test' },
      sourceType: 'raster',
      layerType: 'raster',
    },
    {
      mode: 'wmts',
      overlay: {
        type: 'wmts',
        url: 'https://example.test/wmts',
        layer_id: 'test',
        tile_matrix_set: 'EPSG:3857',
      },
      sourceType: 'raster',
      layerType: 'raster',
    },
    {
      mode: 'geojson',
      overlay: { type: 'geojson', url: '/test.geojson', data_format: 'GeoJSON' },
      sourceType: 'geojson',
      layerType: 'line',
    },
    {
      mode: 'clustered-points',
      overlay: {
        type: 'geojson',
        url: '/test.geojson',
        data_format: 'GeoJSON',
        geometry_type: 'Point',
      },
      sourceType: 'geojson',
      layerType: 'circle',
    },
    {
      mode: 'choropleth',
      overlay: {
        type: 'geojson',
        url: '/test.geojson',
        data_format: 'GeoJSON',
        geometry_type: 'Polygon',
      },
      sourceType: 'geojson',
      layerType: 'fill',
    },
    {
      mode: 'camera-points',
      overlay: {
        type: 'geojson',
        url: '/cameras.geojson',
        data_format: 'GeoJSON',
        geometry_type: 'Point',
      },
      sourceType: 'geojson',
      layerType: 'circle',
    },
    {
      mode: 'vector-tile',
      overlay: {
        type: 'vector-tile',
        tile_url_template: 'https://example.test/{z}/{x}/{y}.pbf',
        source_layer: 'test',
      },
      sourceType: 'vector',
      layerType: 'fill',
    },
    {
      mode: 'metadata-only',
      overlay: { type: 'metadata-only' },
      status: 'metadata-only',
    },
  ];

  renderCases.forEach(({ mode, overlay, sourceType, layerType, status = 'loaded' }) => {
    it(`renders ${mode} descriptors`, () => {
      const sources: unknown[] = [];
      const layers: unknown[] = [];
      const map = {
        addSource: (_id: string, source: unknown) => sources.push(source),
        addLayer: (layer: unknown) => layers.push(layer),
      };
      const session = makeMapSession([{
          id: `test-${mode}`,
          label: mode,
          provider: 'test',
          rendering_mode: mode,
          ...overlay,
        } as MapOverlayEntry]);

      const result = addOverlayLayers(map as never, session);

      expect(result).toEqual([jasmine.objectContaining({ status })]);
      if (status === 'metadata-only') {
        expect(sources).toEqual([]);
        expect(layers).toEqual([]);
      } else {
        expect(sources[0]).toEqual(jasmine.objectContaining({ type: sourceType }));
        expect(layers[0]).toEqual(jasmine.objectContaining({ type: layerType }));
      }
    });
  });

  it('uses canonical render zoom fields and WMS tile templates', () => {
    const sources: Array<Record<string, unknown>> = [];
    const map = {
      addSource: (_id: string, source: Record<string, unknown>) => sources.push(source),
      addLayer: () => undefined,
    };
    const session = makeMapSession([{
        id: 'canonical-wms',
        label: 'WMS',
        provider: 'test',
        type: 'wms',
        rendering_mode: 'wms',
        render: {
          provider: 'test',
          layer_id: 'layer',
          rendering_mode: 'wms',
          source_protocol: 'wms',
          url: 'https://example.test/wms',
          min_zoom: 2,
          max_zoom: 9,
        },
      } as MapOverlayEntry]);

    expect(addOverlayLayers(map as never, session)[0].status).toBe('loaded');
    expect(sources[0]['minzoom']).toBe(2);
    expect(sources[0]['maxzoom']).toBe(9);
    expect((sources[0]['tiles'] as string[])[0]).toContain('request=GetMap');
  });

  it('passes same-origin raster proxy templates unchanged to MapLibre', () => {
    const sources: Array<Record<string, unknown>> = [];
    const layers: Array<Record<string, unknown>> = [];
    const proxyTemplate = '/api/geospatial/tiles/esa_worldcover/{z}/{x}/{y}.png';
    const map = {
      addSource: (_id: string, source: Record<string, unknown>) => sources.push(source),
      addLayer: (layer: Record<string, unknown>) => layers.push(layer),
    };

    const result = addOverlayLayers(map as never, makeMapSession([{
      id: 'esa-worldcover-proxy',
      label: 'ESA WorldCover',
      provider: 'esa',
      type: 'raster-tile',
      rendering_mode: 'raster-tile',
      tile_url_template: proxyTemplate,
      default_opacity: 0.42,
    } as MapOverlayEntry]));

    expect(result[0].status).toBe('loaded');
    expect(sources[0]).toEqual(jasmine.objectContaining({
      type: 'raster',
      tiles: [proxyTemplate],
    }));
    expect(layers[0]).toEqual(jasmine.objectContaining({
      type: 'raster',
      paint: { 'raster-opacity': 0.42 },
    }));
    expect((sources[0].tiles as string[])[0]).not.toContain('terrascope');
  });

  it('uses verified inline GeoJSON data without issuing a browser fetch', () => {
    const sources: Array<Record<string, unknown>> = [];
    const layers: Array<Record<string, unknown>> = [];
    const map = {
      addSource: (_id: string, source: Record<string, unknown>) => sources.push(source),
      addLayer: (layer: Record<string, unknown>) => layers.push(layer),
    };
    const session = makeMapSession([{
        id: 'overpass_poi',
        label: 'Rail stations',
        provider: 'overpass',
        type: 'clustered-points',
        rendering_mode: 'clustered-points',
        data: {
          type: 'FeatureCollection',
          features: [{
            type: 'Feature',
            geometry: { type: 'Point', coordinates: [139.767, 35.681] },
            properties: { category: 'station' },
          }],
        },
      } as MapOverlayEntry]);

    expect(addOverlayLayers(map as never, session)[0].status).toBe('loaded');
    expect(sources[0].type).toBe('geojson');
    expect((sources[0].data as { type: string }).type).toBe('FeatureCollection');
    expect(layers[0].type).toBe('circle');
  });

  it('classifies a valid-empty overlay as no-results after successful layer setup', () => {
    const sources: Array<Record<string, unknown>> = [];
    const layers: Array<Record<string, unknown>> = [];
    const map = {
      addSource: (_id: string, source: Record<string, unknown>) => sources.push(source),
      addLayer: (layer: Record<string, unknown>) => layers.push(layer),
    };
    const session = makeMapSession([{
      id: 'empty-flood-zones',
      label: 'Flood Zones',
      provider: 'fixture',
      type: 'geojson',
      rendering_mode: 'choropleth',
      data_format: 'GeoJSON',
      geometry_type: 'Polygon',
      result_status: 'valid_empty',
      data: { type: 'FeatureCollection', features: [] },
    } as MapOverlayEntry]);

    const result = addOverlayLayers(map as never, session);

    expect(result).toEqual([
      jasmine.objectContaining({
        overlayId: 'empty-flood-zones',
        status: 'no-results',
        message: 'No results in the requested area or time window.',
      }),
    ]);
    expect(sources[0]).toEqual(jasmine.objectContaining({ type: 'geojson' }));
    expect(layers[0]).toEqual(jasmine.objectContaining({ type: 'fill' }));
  });

  it('clusters point overlays and creates expansion/count layers', () => {
    const sources: Array<Record<string, unknown>> = [];
    const layers: Array<Record<string, unknown>> = [];
    const map = {
      addSource: (_id: string, source: Record<string, unknown>) => sources.push(source),
      addLayer: (layer: Record<string, unknown>) => layers.push(layer),
    };
    const overlay = {
      id: 'clustered-pois',
      label: 'POIs',
      provider: 'fixture',
      type: 'clustered-points',
      rendering_mode: 'clustered-points',
      data: {
        type: 'FeatureCollection',
        features: [],
      },
    } as unknown as MapOverlayEntry;

    expect(getOverlayLayerIds(overlay)).toEqual([
      'overlay-layer-clustered-pois-clusters',
      'overlay-layer-clustered-pois-cluster-count',
      'overlay-layer-clustered-pois-points',
    ]);
    expect(addOverlayLayers(map as never, makeMapSession([overlay]))[0].status)
      .toBe('loaded');
    expect(sources[0]).toEqual(jasmine.objectContaining({
      type: 'geojson',
      cluster: true,
      clusterMaxZoom: 14,
      clusterRadius: 50,
    }));
    expect(layers.map((layer) => layer.id)).toEqual([
      'overlay-layer-clustered-pois-clusters',
      'overlay-layer-clustered-pois-cluster-count',
      'overlay-layer-clustered-pois-points',
    ]);
    expect(layers[0]['filter']).toEqual(['has', 'point_count']);
    expect(layers[2]['filter']).toEqual(['!', ['has', 'point_count']]);
  });

  it('zooms to the centre of a clicked cluster', async () => {
    const handlers: Record<string, (event: unknown) => void> = {};
    const easeTo = jasmine.createSpy('easeTo');
    const getClusterExpansionZoom = jasmine.createSpy('getClusterExpansionZoom').and.resolveTo(7);
    const map = {
      addSource: () => undefined,
      addLayer: () => undefined,
      on: (_type: string, layerId: string, handler: (event: unknown) => void) => {
        handlers[layerId] = handler;
      },
      queryRenderedFeatures: () => [{
        properties: { cluster_id: 42 },
        geometry: { type: 'Point', coordinates: [12.5, 41.9] },
      }],
      getSource: () => ({ getClusterExpansionZoom }),
      easeTo,
    };
    const overlay = {
      id: 'quakes',
      label: 'Quakes',
      provider: 'fixture',
      type: 'clustered-points',
      rendering_mode: 'clustered-points',
      data: { type: 'FeatureCollection', features: [] },
    } as unknown as MapOverlayEntry;

    addOverlayLayers(map as never, makeMapSession([overlay]));
    handlers['overlay-layer-quakes-clusters']({ point: { x: 1, y: 1 }, lngLat: { lng: 13, lat: 42 } });
    await Promise.resolve();

    expect(getClusterExpansionZoom).toHaveBeenCalledOnceWith(42);
    expect(easeTo).toHaveBeenCalledOnceWith({ center: [12.5, 41.9], zoom: 7 });
  });

  it('labels clusters with their count when the style has no glyphs', () => {
    const layers: Array<Record<string, unknown>> = [];
    const map = {
      addSource: () => undefined,
      addLayer: (layer: Record<string, unknown>) => layers.push(layer),
      getStyle: () => ({}),
    };
    const overlay = {
      id: 'clustered-no-glyphs',
      label: 'POIs',
      provider: 'fixture',
      type: 'clustered-points',
      rendering_mode: 'clustered-points',
      data: {
        type: 'FeatureCollection',
        features: [],
      },
    } as unknown as MapOverlayEntry;

    expect(addOverlayLayers(map as never, makeMapSession([overlay]))[0].status)
      .toBe('loaded');
    expect(layers.map((layer) => layer.id)).toEqual([
      'overlay-layer-clustered-no-glyphs-clusters',
      'overlay-layer-clustered-no-glyphs-cluster-count',
      'overlay-layer-clustered-no-glyphs-points',
    ]);
  });
});

describe('map framing', () => {
  const container = { left: 0, top: 0, right: 1000, bottom: 700 };
  const chrome = [
    { left: 400, top: 12, right: 600, bottom: 40 },   // title chip
    { left: 350, top: 53, right: 650, bottom: 83 },   // activity pill
    { left: 880, top: 12, right: 990, bottom: 44 },   // canvas actions
    { left: 940, top: 540, right: 990, bottom: 620 }, // zoom controls
    { left: 12, top: 650, right: 988, bottom: 690 },  // attribution bar
  ];

  // Linear stand-in for fitBounds: the bbox fills the padded rectangle.
  const fit = (bbox: number[], points: Array<[number, number]>) => {
    const padding = computeFitPadding(container, chrome);
    const [west, south, east, north] = bbox;
    const width = container.right - padding.left - padding.right;
    const height = container.bottom - padding.top - padding.bottom;
    return points.map(([lon, lat]) => ({
      x: padding.left + ((lon - west) / (east - west)) * width,
      y: padding.top + ((north - lat) / (north - south)) * height,
    }));
  };

  it('pads each edge by the measured overlay plus the marker radius', () => {
    expect(computeFrameInsets(container, chrome)).toEqual({ top: 83, right: 60, bottom: 50, left: 0 });
    expect(computeFitPadding(container, chrome)).toEqual({ top: 113, right: 90, bottom: 80, left: 30 });
  });

  it('keeps two distant points clear of the overlays', () => {
    const paris: [number, number] = [2.35, 48.86];
    const berlin: [number, number] = [13.4, 52.52];
    const pixels = fit([2.35, 48.86, 13.4, 52.52], [paris, berlin]);
    expect(allTargetsInView(pixels, container, computeFrameInsets(container, chrome))).toBeTrue();
    // The former fixed 30px padding put the northern point under the activity pill.
    const legacy = { x: 500, y: 30 };
    expect(allTargetsInView([legacy], container, computeFrameInsets(container, chrome))).toBeFalse();
  });

  it('centres a single point inside the unobstructed area', () => {
    const pixels = fit([12.4, 41.8, 12.6, 42.0], [[12.5, 41.9]]);
    expect(allTargetsInView(pixels, container, computeFrameInsets(container, chrome))).toBeTrue();
  });

  it('never lets overlays consume the whole viewport', () => {
    const huge = [{ left: 0, top: 0, right: 1000, bottom: 600 }];
    expect(computeFrameInsets(container, huge).bottom).toBeLessThanOrEqual(700 * 0.35);
  });

  it('derives one anchor per feature part', () => {
    expect(featureAnchors({
      features: [
        { geometry: { type: 'Point', coordinates: [1, 2] } },
        { geometry: { type: 'MultiPoint', coordinates: [[3, 4], [5, 6]] } },
        { geometry: { type: 'LineString', coordinates: [[0, 0], [10, 20]] } },
        { geometry: null },
      ],
    })).toEqual([[1, 2], [3, 4], [5, 6], [5, 10]]);
  });

  it('counts a cluster as its records, once across its circle and label', () => {
    const cluster = { properties: { cluster: true, cluster_id: 7, point_count: 3 } };
    expect(renderedRecordCount([
      cluster,
      { ...cluster },
      { properties: { magnitude: 4.6 } },
      { properties: { magnitude: 5.1 } },
    ])).toBe(5);
  });

  it('counts a record split across tiles once', () => {
    expect(renderedRecordCount([
      { id: 0, properties: { building: 'residential' } },
      { id: 0, properties: { building: 'residential' } },
      { id: 1, properties: { building: 'residential' } },
    ])).toBe(2);
  });
});
