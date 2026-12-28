import { ComponentFixture, TestBed } from '@angular/core/testing';
import maplibregl from 'maplibre-gl';

import {
  DEFAULT_BASE_TILE_MAX_ZOOM,
  DEFAULT_BASE_TILE_PROXY_URL,
  DEFAULT_MAP_FIT_MAX_ZOOM,
  DEFAULT_SATELLITE_MAP_FIT_MAX_ZOOM,
} from '../core/constants';
import { MapPreviewComponent } from './map-preview.component';

describe('components/map-preview.component', () => {
  let fixture: ComponentFixture<MapPreviewComponent>;
  let component: MapPreviewComponent;
  const makeOverlayInstance = (overlay: Record<string, unknown>) => {
    const id = String(overlay.id ?? overlay.instance_id ?? 'overlay');
    return {
      instance_id: String(overlay.instance_id ?? id),
      capability_id: String(overlay.capability_id ?? id),
      label: String(overlay.label ?? id),
      provider: String(overlay.provider ?? 'fixture'),
      overlay_type: String(overlay.type ?? 'overlay'),
      rendering_mode: String(overlay.rendering_mode ?? overlay.type ?? 'metadata-only'),
      scope_key: 'global',
      scope: { kind: 'global' },
      visible: typeof overlay.visible === 'boolean' ? overlay.visible : true,
      opacity: typeof overlay.default_opacity === 'number' ? overlay.default_opacity : 1,
      render_variant: {},
      descriptor: { ...overlay, id },
    };
  };
  const makeOverlayCollection = (descriptors: Record<string, unknown>[] = []) => ({
    collection_id: 'active-map',
    revision: 0,
    instances: descriptors.map(makeOverlayInstance),
  });
  const makeMapSession = (overrides: Record<string, unknown> = {}) => {
    return {
      session_id: 'map-1',
      resolved_location: { label: 'Rome', latitude: 41.9, longitude: 12.5 },
      basemap_id: 'osm_default',
      basemap: {
        id: 'osm_default',
        label: 'OpenStreetMap',
        provider: 'openstreetmap',
        tile_url: DEFAULT_BASE_TILE_PROXY_URL,
        render_status: 'available',
      },
      viewport: { center_latitude: 41.9, center_longitude: 12.5, radius_m: 2500 },
      center: { latitude: 41.9, longitude: 12.5 },
      overlay_collection: makeOverlayCollection(),
      ...overrides,
    };
  };
  let fakeMap: {
    addSource: jasmine.Spy;
    addLayer: jasmine.Spy;
    addControl: jasmine.Spy;
    on: jasmine.Spy;
    off: jasmine.Spy;
    fitBounds: jasmine.Spy;
    getLayer: jasmine.Spy;
    setLayoutProperty: jasmine.Spy;
    setPaintProperty: jasmine.Spy;
    moveLayer: jasmine.Spy;
    setZoom: jasmine.Spy;
    jumpTo: jasmine.Spy;
    getZoom: jasmine.Spy;
    zoomIn: jasmine.Spy;
    zoomOut: jasmine.Spy;
    resize: jasmine.Spy;
    remove: jasmine.Spy;
  };

  beforeEach(async () => {
    fakeMap = {
      addSource: jasmine.createSpy('addSource'),
      addLayer: jasmine.createSpy('addLayer'),
      addControl: jasmine.createSpy('addControl'),
      on: jasmine.createSpy('on').and.callFake((event: string, layerOrListener: string | (() => void), listener?: () => void) => {
        if (event === 'load' || event === 'idle') {
          const callback = typeof layerOrListener === 'function' ? layerOrListener : listener;
          callback?.();
        }
      }),
      off: jasmine.createSpy('off'),
      fitBounds: jasmine.createSpy('fitBounds'),
      getLayer: jasmine.createSpy('getLayer').and.returnValue({}),
      setLayoutProperty: jasmine.createSpy('setLayoutProperty'),
      setPaintProperty: jasmine.createSpy('setPaintProperty'),
      moveLayer: jasmine.createSpy('moveLayer'),
      setZoom: jasmine.createSpy('setZoom'),
      jumpTo: jasmine.createSpy('jumpTo'),
      getZoom: jasmine.createSpy('getZoom').and.returnValue(9),
      zoomIn: jasmine.createSpy('zoomIn'),
      zoomOut: jasmine.createSpy('zoomOut'),
      resize: jasmine.createSpy('resize'),
      remove: jasmine.createSpy('remove'),
    };
    spyOn(maplibregl, 'Map').and.returnValue(fakeMap as never);

    await TestBed.configureTestingModule({
      imports: [MapPreviewComponent],
    }).compileComponents();

    fixture = TestBed.createComponent(MapPreviewComponent);
    component = fixture.componentInstance;
  });

  it('does not emit an empty overlay state before a map session exists', () => {
    const emitted: Array<{ overlayVisibility: Record<string, boolean>; overlayOpacity: Record<string, number>; overlayOrder: string[] }> = [];
    component.overlayStateChange.subscribe((value) => emitted.push(value));
    fixture.componentRef.setInput('initialOverlayVisibility', { weather: false });
    fixture.componentRef.setInput('initialOverlayOpacity', { weather: 0.33 });

    fixture.detectChanges();

    expect(emitted).toEqual([]);
  });

  it('restores persisted overlay state in the view-init payload fallback', () => {
    component.initialOverlayVisibility = { weather: false };
    component.initialOverlayOpacity = { weather: 0.33 };
    component.payload = {
      map_session: makeMapSession({
        overlay_collection: makeOverlayCollection([{ id: 'weather', label: 'Weather', type: 'tile', provider: 'fixture', visible: true, default_opacity: 0.65 }]),
      }) as never,
    };

    fixture.detectChanges();

    expect(component.overlayVisibility['weather']).toBeFalse();
    expect(component.overlayOpacity['weather']).toBe(0.33);
  });

  it('hides map tools and layers until the toolbar opens them', () => {
    component.payload = { map_session: makeMapSession() as never };
    fixture.detectChanges();

    const tools = fixture.nativeElement.querySelector('#map-tools') as HTMLElement;
    expect(tools.hidden).toBeTrue();

    component.toolsOpen = true;
    fixture.detectChanges();

    expect(tools.hidden).toBeFalse();
  });

  it('uses the backend basemap descriptor when rendering the base map', () => {
    component.payload = { map_session: makeMapSession() as never };
    fixture.detectChanges();
    expect(maplibregl.Map).toHaveBeenCalled();
    const style = (maplibregl.Map as unknown as jasmine.Spy).calls.mostRecent().args[0].style;
    expect(style.sources.basemap.tiles[0]).toBe(DEFAULT_BASE_TILE_PROXY_URL);
    expect(style.sources.basemap.maxzoom).toBe(DEFAULT_BASE_TILE_MAX_ZOOM);
    expect(style.layers.find((layer: { id: string }) => layer.id === 'basemap')?.maxzoom).toBe(DEFAULT_BASE_TILE_MAX_ZOOM);
  });

  it('disposes a pending candidate and ignores its late load callback after teardown', () => {
    let loadCallback: (() => void) | undefined;
    fakeMap.on.and.callFake((event: string, layerOrListener: string | (() => void), listener?: () => void) => {
      if (event === 'load') {
        loadCallback = typeof layerOrListener === 'function' ? layerOrListener : listener;
      }
    });
    const states: string[] = [];
    component.renderStateChange.subscribe((change) => states.push(change.state));
    component.payload = { map_session: makeMapSession() as never };

    fixture.detectChanges();
    expect(states).toContain('preparing');

    fixture.destroy();
    expect(fakeMap.remove).toHaveBeenCalledTimes(1);

    loadCallback?.();
    expect(states.filter((state) => state === 'ready')).toEqual([]);
    expect(fakeMap.remove).toHaveBeenCalledTimes(1);
  });

  it('replaces a candidate that is still loading when a newer map arrives', () => {
    const loads: Array<() => void> = [];
    const makeCandidate = () => ({
      ...fakeMap,
      on: jasmine.createSpy('on').and.callFake((event: string, listener: () => void) => {
        if (event === 'load') {
          loads.push(listener);
        } else if (event === 'idle') {
          listener();
        }
      }),
      remove: jasmine.createSpy('remove'),
    });
    const older = makeCandidate();
    const newer = makeCandidate();
    (maplibregl.Map as unknown as jasmine.Spy).and.returnValues(older as never, newer as never);
    const ready: Array<string | undefined> = [];
    component.renderStateChange.subscribe((change) => {
      if (change.state === 'ready') {
        ready.push(`${change.sessionId}:${change.runVersion}`);
      }
    });
    const prepare = (sessionId: string, runVersion: number) => {
      fixture.componentRef.setInput('renderIdentity', {
        runId: 'run-1', runVersion, mapSessionId: sessionId, collectionRevision: 1,
      });
      fixture.componentRef.setInput('payload', { map_session: makeMapSession({ session_id: sessionId }) as never });
      fixture.detectChanges();
    };

    prepare('first', 1);
    prepare('second', 2);
    loads.forEach((load) => load());

    expect(older.remove).toHaveBeenCalledTimes(1);
    expect(newer.remove).not.toHaveBeenCalled();
    expect(ready).toEqual(['second:2']);
  });

  it('keeps the active map when a replacement candidate fails', () => {
    let candidateError: ((event: unknown) => void) | undefined;
    let candidateLoad: (() => void) | undefined;
    const candidateMap = {
      ...fakeMap,
      on: jasmine.createSpy('candidateOn'),
      remove: jasmine.createSpy('candidateRemove'),
    };
    candidateMap.on.and.callFake((
      event: string,
      layerOrListener: string | ((value?: unknown) => void),
      listener?: (value?: unknown) => void,
    ) => {
      const callback = typeof layerOrListener === 'function' ? layerOrListener : listener;
      if (!callback) {
        return;
      }
      if (event === 'error') {
        candidateError = callback as (event: unknown) => void;
      }
      if (event === 'load') {
        candidateLoad = callback;
      }
    });
    (maplibregl.Map as unknown as jasmine.Spy).and.returnValues(fakeMap as never, candidateMap as never);

    const states: string[] = [];
    component.renderStateChange.subscribe((change) => states.push(change.state));
    component.payload = { map_session: makeMapSession() as never };
    fixture.detectChanges();
    expect(states).toContain('ready');

    fixture.componentRef.setInput('payload', {
      map_session: makeMapSession({
        basemap_id: 'esri_world_imagery',
        basemap: {
          id: 'esri_world_imagery',
          label: 'Satellite Imagery',
          provider: 'arcgis',
          tile_url: 'https://services.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
        },
      }) as never,
    });
    fixture.detectChanges();
    candidateLoad?.();
    expect(states.at(-1)).toBe('preparing');
    candidateError?.({ error: new Error('candidate failed') });

    expect(candidateMap.remove).toHaveBeenCalledTimes(1);
    expect(fakeMap.remove).not.toHaveBeenCalled();
    expect(states.at(-1)).toBe('failed');
  });

  it('keeps a reopened map and names the layer whose tiles fail', () => {
    const listeners: Record<string, (event?: unknown) => void> = {};
    fakeMap.on.and.callFake((event: string, listener: unknown) => {
      if (typeof listener === 'function') {
        listeners[event] = listener as (event?: unknown) => void;
      }
    });
    component.payload = {
      map_session: makeMapSession({
        overlay_collection: {
          collection_id: 'active-map',
          revision: 1,
          instances: [{
            instance_id: 'cover',
            capability_id: 'esa_worldcover',
            label: 'ESA WorldCover',
            provider: 'esa',
            overlay_type: 'tile',
            rendering_mode: 'xyz',
            scope_key: 'global',
            scope: { kind: 'global' },
            visible: true,
            opacity: 1,
            render_variant: {},
            descriptor: { id: 'cover', url: 'https://cover.example/{z}/{x}/{y}.png' },
          }],
        },
      }) as never,
    };
    fixture.detectChanges();
    listeners['load']();
    listeners['error']({ sourceId: 'overlay-source-cover', error: new Error('AJAXError: Bad Gateway (502)') });
    fixture.detectChanges();

    expect(fakeMap.remove).not.toHaveBeenCalled();
    const failed = fixture.nativeElement.querySelector('[aria-label="Failed layers"]');
    expect(failed?.textContent).toContain('"ESA WorldCover" could not be loaded (HTTP 502)');
  });

  it('discards an initial candidate when its backend acknowledgment is rejected', () => {
    component.renderIdentity = {
      runId: 'run-1',
      runVersion: 1,
      mapSessionId: 'map-1',
      collectionRevision: 1,
    };
    component.payload = {
      map_session: makeMapSession({
        overlay_collection: {
          collection_id: 'active-map',
          revision: 1,
          instances: [],
        },
      }) as never,
    };
    fixture.detectChanges();

    expect(fakeMap.remove).not.toHaveBeenCalled();
    component.rejectRenderedCandidate();

    expect(fakeMap.remove).toHaveBeenCalledTimes(1);
  });

  it('keeps the committed map when a replacement has invalid center coordinates', () => {
    const states: string[] = [];
    component.renderStateChange.subscribe((change) => states.push(change.state));
    component.payload = { map_session: makeMapSession() as never };
    fixture.detectChanges();
    const mapCallCount = (maplibregl.Map as unknown as jasmine.Spy).calls.count();

    component.renderIdentity = {
      runId: 'run-2',
      runVersion: 1,
      mapSessionId: 'map-2',
      collectionRevision: 2,
    };
    fixture.componentRef.setInput('payload', {
      map_session: makeMapSession({
        session_id: 'map-2',
        center: { latitude: Number.NaN, longitude: 12.5 },
      }) as never,
    });
    fixture.detectChanges();

    expect((maplibregl.Map as unknown as jasmine.Spy).calls.count()).toBe(mapCallCount);
    expect(states.at(-1)).toBe('failed');
    expect(fakeMap.remove).not.toHaveBeenCalled();
  });

  it('cancels a pre-idle candidate and ignores its late load callback on rollback', () => {
    let candidateLoad: (() => void) | undefined;
    const candidateMap = {
      ...fakeMap,
      on: jasmine.createSpy('candidateOn'),
      remove: jasmine.createSpy('candidateRemove'),
    };
    candidateMap.on.and.callFake((
      event: string,
      layerOrListener: string | (() => void),
      listener?: () => void,
    ) => {
      if (event === 'load') {
        candidateLoad = typeof layerOrListener === 'function' ? layerOrListener : listener;
      }
    });
    (maplibregl.Map as unknown as jasmine.Spy).and.returnValues(fakeMap as never, candidateMap as never);

    const states: string[] = [];
    component.renderStateChange.subscribe((change) => states.push(change.state));
    component.payload = { map_session: makeMapSession() as never };
    fixture.detectChanges();
    expect(states).toContain('ready');

    fixture.componentRef.setInput('payload', {
      map_session: makeMapSession({ session_id: 'map-2', center: { latitude: 42, longitude: 13 } }) as never,
    });
    fixture.detectChanges();
    component.rejectRenderedCandidate();
    candidateLoad?.();

    expect(candidateMap.remove).toHaveBeenCalledTimes(1);
    expect(fakeMap.remove).not.toHaveBeenCalled();
    expect(states.at(-1)).toBe('preparing');
  });

  it('removes a committed candidate once when rejected during its raster probe', () => {
    const candidateMap = { ...fakeMap, remove: jasmine.createSpy('candidateRemove') };
    component.payload = { map_session: makeMapSession() as never };
    fixture.detectChanges();
    const container = document.createElement('div');
    const internals = component as unknown as Record<string, unknown>;
    internals['retainedPrevious'] = { map: fakeMap, container, basemapId: null, centerKey: null, sessionKey: null };
    internals['pendingCandidate'] = { map: candidateMap, container, originalContainer: container, generation: 1 };
    internals['mapRef'] = candidateMap;

    component.rejectRenderedCandidate();

    expect(candidateMap.remove).toHaveBeenCalledTimes(1);
    expect(fakeMap.remove).not.toHaveBeenCalled();
    expect(internals['mapRef']).toBe(fakeMap);
  });

  it('preserves external satellite imagery tile URLs', () => {
    component.payload = {
      map_session: makeMapSession({
        basemap_id: 'esri_world_imagery',
        basemap: {
          id: 'esri_world_imagery',
          label: 'Satellite Imagery',
          provider: 'arcgis',
          tile_url: 'https://services.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
        },
      }) as never,
    };
    fixture.detectChanges();
    const style = (maplibregl.Map as unknown as jasmine.Spy).calls.mostRecent().args[0].style;
    expect(style.sources.basemap.tiles[0]).toContain('World_Imagery/MapServer/tile/{z}/{y}/{x}');
  });

  it('skips resize when the canvas already matches its container', () => {
    Object.assign(fakeMap, {
      getContainer: () => ({ clientWidth: 640, clientHeight: 480 }),
      getCanvas: () => ({ width: 640, height: 480, clientWidth: 640, clientHeight: 480 }),
    });
    component.payload = {
      map_session: makeMapSession({
        center: { latitude: 41.9028, longitude: 12.4964 },
      }) as never,
    };

    fixture.detectChanges();

    expect(fakeMap.resize).not.toHaveBeenCalled();
  });

  it('fits bounds with a capped max zoom and resizes after load', () => {
    component.payload = {
      map_session: makeMapSession({
        center: { latitude: 41.9028, longitude: 12.4964 },
        bounds: [12.4963044, 41.902725, 12.4964044, 41.902825],
      }) as never,
    };

    fixture.detectChanges();

    expect(fakeMap.resize).toHaveBeenCalled();
    expect(fakeMap.fitBounds).toHaveBeenCalledWith(
      [[12.4963044, 41.902725], [12.4964044, 41.902825]],
      { padding: 30, duration: 0, maxZoom: DEFAULT_MAP_FIT_MAX_ZOOM },
    );
  });

  it('honors an overlay fit zoom hint without changing the default map cap', () => {
    component.payload = {
      map_session: makeMapSession({
        overlay_collection: makeOverlayCollection([{
          id: 'rainviewer_precipitation_radar',
          provider: 'rainviewer',
          type: 'metadata-only',
          rendering_mode: 'metadata-only',
          fit_max_zoom: 6,
        }]),
        bounds: [12.4963044, 41.902725, 12.4964044, 41.902825],
      }) as never,
    };

    fixture.detectChanges();

    expect(fakeMap.fitBounds).toHaveBeenCalledWith(
      [[12.4963044, 41.902725], [12.4964044, 41.902825]],
      { padding: 30, duration: 0, maxZoom: 6 },
    );
  });

  it('zooms a scale-dependent raster overlay to its declared minimum zoom', () => {
    component.payload = {
      map_session: makeMapSession({
        overlay_collection: makeOverlayCollection([{
          id: 'fema_nfhl_flood_zones',
          provider: 'fema',
          type: 'raster-overlay',
          rendering_mode: 'raster-tile',
          tile_url_template: '/api/geospatial/tiles/fema_nfhl_flood_zones/{z}/{x}/{y}.png',
          min_zoom: 14,
          render: {
            provider: 'fema',
            layer_id: '28',
            rendering_mode: 'raster-tile',
            tile_url_template: '/api/geospatial/tiles/fema_nfhl_flood_zones/{z}/{x}/{y}.png',
            min_zoom: 14,
          },
        }]),
        bounds: [12.4963044, 41.902725, 12.4964044, 41.902825],
      }) as never,
    };
    fakeMap.getZoom.and.returnValue(9);

    fixture.detectChanges();

    expect(fakeMap.setZoom).toHaveBeenCalledWith(14, { duration: 0 });
  });

  it('keeps the place in view when a raster minimum zoom narrows the fitted area', () => {
    component.payload = {
      map_session: makeMapSession({
        overlay_collection: makeOverlayCollection([{
          id: 'place',
          type: 'geojson',
          rendering_mode: 'clustered-points',
          data: {
            type: 'FeatureCollection',
            features: [{
              type: 'Feature',
              properties: {},
              geometry: { type: 'Point', coordinates: [12.1, 41.9] },
            }],
          },
        }, {
          id: 'scale-dependent',
          type: 'raster-overlay',
          rendering_mode: 'raster-tile',
          tile_url_template: '/api/geospatial/tiles/scale-dependent/{z}/{x}/{y}.png',
          min_zoom: 14,
        }]),
        bounds: [12, 41, 13, 42],
      }) as never,
    };

    fixture.detectChanges();

    expect(fakeMap.jumpTo).toHaveBeenCalledWith({ center: [12.1, 41.9], zoom: 14 });
  });

  it('keeps a place without a marker in view when a raster minimum zoom narrows the area', () => {
    component.payload = {
      map_session: makeMapSession({
        overlay_collection: makeOverlayCollection([{
          id: 'scale-dependent',
          type: 'raster-overlay',
          rendering_mode: 'raster-tile',
          tile_url_template: '/api/geospatial/tiles/scale-dependent/{z}/{x}/{y}.png',
          min_zoom: 14,
        }]),
        center: { latitude: 29.9575, longitude: -90.0629 },
        bounds: [-90.14, 29.87, -89.63, 30.2],
      }) as never,
    };

    fixture.detectChanges();

    expect(fakeMap.jumpTo).toHaveBeenCalledWith({ center: [-90.0629, 29.9575], zoom: 14 });
  });

  it('does not fail a view that already shows the whole world for a target at its edge', () => {
    const checks = (latitudes: [number, number]): Record<string, boolean> => {
      const map = {
        getContainer: () => ({ getBoundingClientRect: () => new DOMRect(0, 0, 800, 400) }),
        project: () => ({ x: 1200, y: 200 }),
        getBounds: () => ({
          getWest: () => -180, getSouth: () => latitudes[0], getEast: () => 180, getNorth: () => latitudes[1],
        }),
      };
      const preview = component as unknown as {
        targetAnchors: () => Array<[number, number]>;
        targetsInViewCheck: (value: unknown) => Record<string, boolean>;
      };
      preview.targetAnchors = () => [[179, 0]];
      return preview.targetsInViewCheck(map);
    };

    expect(checks([-40, 40])).toEqual({ targets_in_view: false });
    expect(checks([-85.05, 85.05])).toEqual({});
  });

  it('does not zoom an overlay whose minimum zoom is already reached', () => {
    component.payload = {
      map_session: makeMapSession({
        overlay_collection: makeOverlayCollection([{
          id: 'esa_worldcover',
          provider: 'esa',
          type: 'raster-overlay',
          rendering_mode: 'wms',
          tile_url_template: '/api/geospatial/tiles/esa_worldcover/{z}/{x}/{y}.png',
          render: {
            provider: 'esa',
            layer_id: 'esa-worldcover-map-10m-2021-v2_map',
            rendering_mode: 'wms',
            tile_url_template: '/api/geospatial/tiles/esa_worldcover/{z}/{x}/{y}.png',
          },
        }]),
        bounds: [12.4963044, 41.902725, 12.4964044, 41.902825],
      }) as never,
    };
    fakeMap.getZoom.and.returnValue(9);

    fixture.detectChanges();

    expect(fakeMap.setZoom).not.toHaveBeenCalled();
  });

  it('ignores invalid bounds for fitBounds', () => {
    component.payload = {
      map_session: makeMapSession({
        bounds: [12.49, Number.NaN, 12.50, 41.9],
      }) as never,
    };
    fixture.detectChanges();
    expect(fakeMap.fitBounds).not.toHaveBeenCalled();
  });

  it('creates a MapLibre map only when center coordinates are finite numbers', () => {
    component.payload = {
      map_session: makeMapSession({
        center: { latitude: Number.NaN, longitude: 12.4964 },
      }) as never,
    };

    fixture.detectChanges();

    expect(maplibregl.Map).not.toHaveBeenCalled();
  });

  it('rebuilds overlay state from session and emits notice for stale ids', () => {
    component.initialOverlayVisibility = { stale_overlay: true };
    component.initialOverlayOpacity = { stale_overlay: 0.2 };
    component.payload = {
      map_session: makeMapSession({
        overlay_collection: makeOverlayCollection([{ id: 'openaq', label: 'OpenAQ', type: 'tile', provider: 'openaq', url: 'https://x/{z}/{x}/{y}.png' }]),
      }) as never,
    };
    fixture.detectChanges();
    expect(component.overlayVisibility['openaq']).toBeTrue();
    expect(component.restoreNotice).toContain('could not be restored');
  });

  it('preserves restored preferences for echoes and applies canonical visibility and opacity for a new session', () => {
    fixture.componentRef.setInput('initialOverlayVisibility', { weather: false });
    fixture.componentRef.setInput('initialOverlayOpacity', { weather: 0.12 });
    fixture.componentRef.setInput('payload', {
      map_session: makeMapSession({
        session_id: 'map-1',
        overlay_collection: makeOverlayCollection([{ id: 'weather', label: 'Weather', type: 'tile', provider: 'x', visible: true, default_opacity: 0.65 }]),
      }) as never,
    });
    fixture.detectChanges();
    expect(component.overlayVisibility['weather']).toBeFalse();
    expect(component.overlayOpacity['weather']).toBe(0.12);

    fixture.componentRef.setInput('payload', {
      map_session: makeMapSession({
        session_id: 'map-1',
        overlay_collection: makeOverlayCollection([{ id: 'weather', label: 'Weather', type: 'tile', provider: 'x', visible: true, default_opacity: 0.65 }]),
      }) as never,
    });
    fixture.detectChanges();

    expect(component.overlayVisibility['weather']).toBeFalse();
    expect(component.overlayOpacity['weather']).toBe(0.12);

    fixture.componentRef.setInput('payload', {
      map_session: makeMapSession({
        session_id: 'map-2',
        overlay_collection: makeOverlayCollection([{ id: 'weather', label: 'Weather', type: 'tile', provider: 'x', visible: true, default_opacity: 0.65 }]),
      }) as never,
    });
    fixture.detectChanges();

    expect(component.overlayVisibility['weather']).toBeTrue();
    expect(component.overlayOpacity['weather']).toBe(0.65);
  });

  it('keeps a local visibility toggle when the parent echoes map state', () => {
    component.payload = {
      map_session: makeMapSession({
        overlay_collection: makeOverlayCollection([{ id: 'weather', label: 'Weather', type: 'tile', provider: 'x', visible: true }]),
      }) as never,
    };
    fixture.detectChanges();

    component.setOverlayVisibility('weather', false);
    fixture.componentRef.setInput('initialOverlayVisibility', { weather: false });
    fixture.detectChanges();

    expect(component.overlayVisibility['weather']).toBeFalse();
    expect(fakeMap.setLayoutProperty).toHaveBeenCalledWith('overlay-layer-weather', 'visibility', 'none');
  });

  it('emits visibility and opacity updates', () => {
    const emitted: Array<{ overlayVisibility: Record<string, boolean>; overlayOpacity: Record<string, number>; overlayOrder: string[] }> = [];
    component.overlayStateChange.subscribe((value) => emitted.push(value));
    component.payload = {
      map_session: makeMapSession({
        overlay_collection: makeOverlayCollection([{ id: 'ov1', label: 'Overlay', type: 'tile', provider: 'x', url: 'https://x/{z}/{x}/{y}.png' }]),
      }) as never,
    };
    fixture.detectChanges();
    component.setOverlayVisibility('ov1', false);
    component.setOverlayOpacity('ov1', '25');
    expect(emitted.at(-1)?.overlayVisibility['ov1']).toBeFalse();
    expect(emitted.at(-1)?.overlayOpacity['ov1']).toBeCloseTo(0.25, 2);
  });

  it('applies heatmap opacity without writing circle paint to a heatmap', () => {
    component.payload = { map_session: makeMapSession({overlay_collection: makeOverlayCollection([{
      id: 'hotspots', label: 'Hotspots', type: 'geojson', provider: 'usgs',
      rendering_mode: 'circles', geometry_type: 'Point',
      data: {type: 'FeatureCollection', features: []},
      value_encoding: {mode: 'heatmap', field: 'count', min: 1, max: 10},
    }])}) as never };
    fixture.detectChanges();
    fakeMap.getLayer.and.callFake((id: string) => ({ type: id.endsWith('-heatmap') ? 'heatmap' : 'circle' }));
    fakeMap.setPaintProperty.calls.reset();
    component.setOverlayOpacity('hotspots', '50');
    expect(fakeMap.setPaintProperty).toHaveBeenCalledWith('overlay-layer-hotspots-heatmap', 'heatmap-opacity', 0.5);
    expect(fakeMap.setPaintProperty).toHaveBeenCalledWith('overlay-layer-hotspots-centres', 'circle-opacity', 0.5);
    expect(fakeMap.setPaintProperty).not.toHaveBeenCalledWith('overlay-layer-hotspots-heatmap', 'circle-opacity', 0.5);
  });

  it('applies fill opacity to graduated area layers', () => {
    component.payload = { map_session: makeMapSession({overlay_collection: makeOverlayCollection([{
      id: 'regions', label: 'Regions', type: 'geojson', provider: 'geoboundaries',
      rendering_mode: 'choropleth', geometry_type: 'Polygon',
      data: {type: 'FeatureCollection', features: []},
      value_encoding: {mode: 'graduated', field: 'joined_count', min: 0, max: 6},
    }])}) as never };
    fixture.detectChanges();
    fakeMap.getLayer.and.returnValue({ type: 'fill' });
    fakeMap.setPaintProperty.calls.reset();
    component.setOverlayOpacity('regions', '50');
    expect(fakeMap.setPaintProperty).toHaveBeenCalledWith('overlay-layer-regions', 'fill-opacity', 0.5);
    expect(fakeMap.setPaintProperty).not.toHaveBeenCalledWith('overlay-layer-regions', 'circle-opacity', 0.5);
  });

  it('restores and emits a reconciled order for the active session', () => {
    component.initialOverlayOrder = ['vector', 'removed'];
    component.payload = {
      map_session: makeMapSession({
        overlay_collection: makeOverlayCollection([
          { id: 'raster', label: 'Raster', type: 'tile', provider: 'fixture' },
          { id: 'vector', label: 'Vector', type: 'geojson', provider: 'fixture' },
          { id: 'new', label: 'New', type: 'tile', provider: 'fixture' },
        ]),
      }) as never,
    };
    const emitted: string[][] = [];
    component.overlayStateChange.subscribe((state) => emitted.push(state.overlayOrder));

    fixture.detectChanges();

    expect(component.overlays.map((overlay) => overlay.id)).toEqual(['vector', 'raster', 'new']);
    expect(emitted.at(-1)).toEqual(['vector', 'raster', 'new']);
    expect(component.restoreNotice).toContain('1 removed or unknown overlay id');
  });

  it('applies user order to MapLibre layers from back to front', () => {
    component.payload = {
      map_session: makeMapSession({
        overlay_collection: makeOverlayCollection([
          { id: 'raster', label: 'Raster', type: 'tile', rendering_mode: 'raster-tile', url: 'https://tiles.example/{z}/{x}/{y}.png', provider: 'fixture' },
          { id: 'vector', label: 'Vector', type: 'tile', rendering_mode: 'raster-tile', url: 'https://tiles.example/{z}/{x}/{y}.png', provider: 'fixture' },
        ]),
      }) as never,
    };

    fixture.detectChanges();
    fakeMap.moveLayer.calls.reset();
    component.setOverlayOrder(['vector', 'raster']);

    expect(fakeMap.moveLayer.calls.allArgs()).toEqual([
      ['overlay-layer-raster'],
      ['overlay-layer-vector'],
    ]);
  });

  it('clamps and ignores invalid overlay opacity values', () => {
    component.payload = {
      map_session: makeMapSession({
        overlay_collection: makeOverlayCollection([{ id: 'ov1', label: 'Overlay', type: 'tile', provider: 'x', url: 'https://x/{z}/{x}/{y}.png' }]),
      }) as never,
    };
    fixture.detectChanges();

    component.setOverlayOpacity('ov1', '250');
    expect(component.overlayOpacity['ov1']).toBe(1);

    component.setOverlayOpacity('ov1', 'not-a-number');
    expect(component.overlayOpacity['ov1']).toBe(1);
  });

  it('exposes lightweight zoom controls', () => {
    component.payload = { map_session: makeMapSession() as never };
    fixture.detectChanges();
    expect(component.zoomIn()).toBeTrue();
    expect(component.zoomOut()).toBeTrue();
    expect(fakeMap.zoomIn).toHaveBeenCalledWith({ duration: 120 });
    expect(fakeMap.zoomOut).toHaveBeenCalledWith({ duration: 120 });
  });

  it('builds raster, WMS, and WMTS source URLs', () => {
    component.payload = {
      map_session: makeMapSession({
        overlay_collection: makeOverlayCollection([
          { id: 'tile_1', label: 'Tile', type: 'tile', provider: 'x', url: 'https://tiles/{z}/{x}/{y}.png' },
          {
            id: 'wms_1',
            label: 'WMS',
            type: 'wms',
            provider: 'x',
            url: 'https://wms.example',
            tile_url_template: 'https://wms.example?service=WMS&request=GetMap&layers=abc',
            layers: 'abc',
          },
          {
            id: 'wmts_1',
            label: 'WMTS',
            type: 'wmts',
            provider: 'x',
            url: 'https://wmts.example',
            tile_url_template: 'https://wmts.example?service=WMTS&request=GetTile&layer=layer',
            layer_id: 'layer',
            tile_matrix_set: 'EPSG:3857',
          },
        ]),
      }) as never,
    };
    fixture.detectChanges();
    const calls = fakeMap.addSource.calls.allArgs().map((args) => args[1]);
    const sourceTiles = calls
      .map((entry) => (entry as { tiles?: string[] }).tiles?.[0])
      .filter((entry): entry is string => typeof entry === 'string');
    expect(sourceTiles.some((url) => url.includes('tiles/{z}/{x}/{y}.png'))).toBeTrue();
    expect(sourceTiles).toContain('https://wms.example?service=WMS&request=GetMap&layers=abc');
    expect(sourceTiles).toContain('https://wmts.example?service=WMTS&request=GetTile&layer=layer');
  });

  it('ignores malformed overlays without preventing the base map from rendering', () => {
    component.payload = {
      map_session: makeMapSession({
        overlay_collection: makeOverlayCollection([
          { id: 'broken_overlay', label: 'Broken overlay', provider: 'fixture', type: 'mystery' },
        ]),
      }) as never,
    };

    fixture.detectChanges();

    expect(maplibregl.Map).toHaveBeenCalled();
    const style = (maplibregl.Map as unknown as jasmine.Spy).calls.mostRecent().args[0].style;
    expect(style.sources.basemap.tiles[0]).toBe(DEFAULT_BASE_TILE_PROXY_URL);
    expect(fakeMap.addSource.calls.allArgs().length).toBe(0);
    expect(component.failedOverlayStatuses).toEqual([
      jasmine.objectContaining({
        overlayId: 'broken_overlay',
        status: 'failed',
      }),
    ]);
  });

  it('renders GeoJSON overlay sources as vector layers', () => {
    component.payload = {
      map_session: makeMapSession({
        overlay_collection: makeOverlayCollection([
          {
            id: 'census_hydro',
            label: 'Hydro',
            type: 'arcgis-geojson',
            provider: 'census',
            url: 'https://example.test/query?f=geojson',
            data_format: 'GeoJSON',
            geometry_type: 'LineString',
          },
        ]),
      }) as never,
    };
    fixture.detectChanges();
    const source = fakeMap.addSource.calls.mostRecent().args[1] as { type: string; data?: string };
    expect(source.type).toBe('geojson');
    expect(source.data).toContain('f=geojson');
    expect(fakeMap.addLayer.calls.mostRecent().args[0].type).toBe('line');
  });

  it('renders choropleth and camera point modes with distinct map layers', () => {
    component.payload = {
      map_session: makeMapSession({
        overlay_collection: makeOverlayCollection([
          {
            id: 'demographics',
            label: 'Demographics',
            type: 'geojson',
            rendering_mode: 'choropleth',
            provider: 'census',
            url: 'https://example.test/demographics.geojson',
            data_format: 'GeoJSON',
            geometry_type: 'Polygon',
          },
          {
            id: 'webcams',
            label: 'Webcams',
            type: 'geojson',
            rendering_mode: 'camera-points',
            provider: 'windy_webcams',
            url: 'https://example.test/cameras.geojson',
            data_format: 'GeoJSON',
            geometry_type: 'Point',
          },
        ]),
      }) as never,
    };
    fixture.detectChanges();
    const layers = fakeMap.addLayer.calls.allArgs().map((args) => args[0] as { type: string; paint: Record<string, unknown> });
    expect(layers.some((layer) => layer.type === 'fill' && 'fill-opacity' in layer.paint)).toBeTrue();
    expect(layers.some((layer) => layer.type === 'circle' && layer.paint['circle-color'] === '#f97316')).toBeTrue();
  });

  it('renders vector tile overlays and exposes metadata-only notices', () => {
    component.payload = {
      map_session: makeMapSession({
        overlay_collection: makeOverlayCollection([
          {
            id: 'natural_earth',
            label: 'Natural Earth',
            type: 'vector-tile',
            rendering_mode: 'vector-tile',
            provider: 'natural_earth',
            url: 'https://example.test/tiles/{z}/{x}/{y}.pbf',
            tile_url_template: 'https://proxy.test/tiles/natural_earth/{z}/{x}/{y}.pbf',
            layer_id: 'admin',
            source_layer: 'admin_boundaries',
            attribution: 'Natural Earth',
          },
          {
            id: 'parcel_template',
            label: 'Parcel template',
            type: 'metadata-only',
            rendering_mode: 'metadata-only',
            provider: 'local_open_data',
          },
        ]),
      }) as never,
    };
    fixture.detectChanges();
    const vectorSource = fakeMap.addSource.calls.allArgs()
      .map((args) => args[1] as { type?: string; tiles?: string[] })
      .find((source) => source.type === 'vector');
    expect(vectorSource?.tiles?.[0]).toBe('https://proxy.test/tiles/natural_earth/{z}/{x}/{y}.pbf');
    const vectorLayer = fakeMap.addLayer.calls.allArgs()
      .map((args) => args[0] as { id?: string; ['source-layer']?: string })
      .find((layer) => layer.id === 'overlay-layer-natural_earth');
    expect(vectorLayer?.['source-layer']).toBe('admin_boundaries');
    expect(component.metadataOnlyOverlays.map((overlay) => overlay.id)).toContain('parcel_template');
    expect(component.attributionEntries.map((entry) => entry.label)).toContain('Natural Earth');
  });

  it('uses a lower fit cap for satellite imagery on tight bounds', () => {
    component.payload = {
      map_session: makeMapSession({
        basemap_id: 'esri_world_imagery',
        basemap: {
          id: 'esri_world_imagery',
          label: 'Satellite Imagery',
          provider: 'arcgis',
          tile_url: 'https://services.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
          render_status: 'available',
        },
        bounds: [145.89995, -16.35005, 145.90005, -16.34995],
      }) as never,
    };

    fixture.detectChanges();

    expect(fakeMap.fitBounds).toHaveBeenCalledWith(
      [[145.89995, -16.35005], [145.90005, -16.34995]],
      { padding: 30, duration: 0, maxZoom: DEFAULT_SATELLITE_MAP_FIT_MAX_ZOOM },
    );
  });

  it('renders valid-empty overlays as accessible no-results and successful evidence', () => {
    const renderEvents: Array<{
      state: string;
      overlayResults?: Array<Record<string, string | number | boolean | null>>;
    }> = [];
    component.renderStateChange.subscribe((change) => renderEvents.push(change));
    component.payload = {
      map_session: makeMapSession({
        bounds: [12.4, 41.8, 12.6, 42.0],
        overlay_collection: makeOverlayCollection([{
          id: 'empty_flood_zones',
          label: 'Flood Zones',
          type: 'geojson',
          rendering_mode: 'choropleth',
          provider: 'fixture',
          data_format: 'GeoJSON',
          geometry_type: 'Polygon',
          result_status: 'valid_empty',
          data: { type: 'FeatureCollection', features: [] },
        }]),
      }) as never,
    };

    fixture.detectChanges();

    expect(component.overlayRenderStatuses).toEqual([
      jasmine.objectContaining({
        overlayId: 'empty_flood_zones',
        status: 'no-results',
      }),
    ]);
    expect(component.noResultsOverlays.map((overlay) => overlay.id)).toEqual(['empty_flood_zones']);
    const noResultsPanel = fixture.nativeElement.querySelector('[aria-label="No results"]') as HTMLElement | null;
    expect(noResultsPanel?.getAttribute('role')).toBe('status');
    expect(noResultsPanel?.textContent).toContain('Flood Zones');
    expect(noResultsPanel?.textContent).toContain('no results');

    component.layersOpen = true;
    fixture.detectChanges();
    const layerNote = fixture.nativeElement.querySelector('.overlay-render-note') as HTMLElement | null;
    expect(layerNote?.getAttribute('role')).toBe('status');
    expect(layerNote?.textContent).toContain('no-results');
    expect(layerNote?.textContent).toContain('No results in the requested area or time window.');

    const readyEvent = renderEvents.filter((event) => event.state === 'ready').at(-1);
    expect(readyEvent?.overlayResults?.[0]).toEqual(jasmine.objectContaining({
      overlay_id: 'empty_flood_zones',
      loaded: true,
    }));
  });

  it('renders attribution labels as links when a safe attribution URL is provided', () => {
    component.payload = {
      map_session: makeMapSession({
        overlay_collection: makeOverlayCollection([
          {
            id: 'rainviewer_precipitation_radar',
            label: 'RainViewer Recent Precipitation Radar',
            type: 'tile',
            rendering_mode: 'raster-tile',
            provider: 'rainviewer',
            url: 'https://example.test/radar/{z}/{x}/{y}.png',
            attribution: '© RainViewer',
            attribution_url: 'https://www.rainviewer.com/api.html',
          },
        ]),
      }) as never,
    };

    fixture.detectChanges();

    const link = fixture.nativeElement.querySelector('.attribution-panel a') as HTMLAnchorElement | null;
    expect(link?.textContent).toContain('RainViewer');
    expect(link?.href).toBe('https://www.rainviewer.com/api.html');
  });

  it('surfaces a layer-specific failure when vector source_layer metadata is missing', () => {
    component.payload = {
      map_session: makeMapSession({
        overlay_collection: makeOverlayCollection([
          {
            id: 'broken_vector',
            label: 'Broken vector',
            type: 'vector-tile',
            rendering_mode: 'vector-tile',
            provider: 'fixture',
            url: 'https://example.test/tiles/{z}/{x}/{y}.pbf',
          },
        ]),
      }) as never,
    };

    fixture.detectChanges();

    expect(maplibregl.Map).toHaveBeenCalled();
    expect(component.failedOverlayStatuses).toEqual([
      jasmine.objectContaining({
        overlayId: 'broken_vector',
        status: 'failed',
        message: 'Vector tile overlay is missing source_layer metadata.',
      }),
    ]);
  });

  it('disables opacity controls for metadata-only overlays', () => {
    component.payload = {
      map_session: makeMapSession({
        overlay_collection: makeOverlayCollection([
          {
            id: 'metadata_only',
            label: 'Metadata only',
            type: 'metadata-only',
            rendering_mode: 'metadata-only',
            provider: 'fixture',
          },
        ]),
      }) as never,
    };

    fixture.detectChanges();

    component.layersOpen = true;
    fixture.detectChanges();

    const opacityInput = fixture.nativeElement.querySelector('input[type="range"]') as HTMLInputElement | null;
    expect(component.overlayRenderStatuses).toEqual([
      jasmine.objectContaining({
        overlayId: 'metadata_only',
        status: 'metadata-only',
      }),
    ]);
    expect(opacityInput?.disabled).toBeTrue();
  });

  it('does not crash when map session is absent', () => {
    component.payload = {};
    fixture.detectChanges();
    expect(component.mapSession).toBeUndefined();
  });

  it('keeps selected feature details only while their layer is on the map', () => {
    const details = {
      detail_id: 'hospitals:1',
      overlay_id: 'hospitals',
      title: 'Hospital',
      category: 'Hospital',
      fields: [{ key: 'category', label: 'Category', value: 'hospital' }],
    };
    component.payload = {
      map_session: makeMapSession({
        overlay_collection: makeOverlayCollection([{
          id: 'hospitals',
          label: 'Hospitals',
          type: 'geojson',
          provider: 'overpass',
        }]),
      }) as never,
    };
    fixture.detectChanges();
    component.openInspection(details);
    expect(component.selectedInspection?.detail_id).toBe('hospitals:1');

    fixture.componentRef.setInput('payload', {
      map_session: makeMapSession({ overlay_collection: makeOverlayCollection([]) }) as never,
    });
    fixture.detectChanges();

    expect(component.selectedInspection).toBeUndefined();
  });

  it('does not materialize credential-bearing URLs into chosen map session state or source definitions', () => {
    component.payload = {
      map_session: makeMapSession({
        overlay_collection: makeOverlayCollection([
          {
            id: 'safe_overlay',
            label: 'Safe overlay',
            type: 'geojson',
            provider: 'fixture',
            url: '/api/geospatial/layers/safe_overlay/features',
            data_format: 'GeoJSON',
            geometry_type: 'Point',
          },
        ]),
      }) as never,
    };

    fixture.detectChanges();

    expect(JSON.stringify(component.mapSession)).not.toContain('api_key=');
    expect(JSON.stringify(component.mapSession)).not.toContain('sk_live');
    expect(JSON.stringify(fakeMap.addSource.calls.allArgs())).not.toContain('api_key=');
    expect(fixture.nativeElement.outerHTML).not.toContain('api_key=');
  });

  it('renders overlays from the canonical collection state', () => {
    component.payload = {
      map_session: {
        ...makeMapSession(),
        center: { latitude: 45.4642, longitude: 9.19 },
        basemap_id: 'osm_default',
        overlay_collection: {
          collection_id: 'active-map',
          revision: 2,
          instances: [
            {
              instance_id: 'weather-instance',
              capability_id: 'openmeteo_weather_forecast',
              label: 'Weather',
              provider: 'openmeteo',
              overlay_type: 'tile',
              rendering_mode: 'xyz',
              scope_key: 'global',
              scope: { kind: 'global' },
              visible: true,
              opacity: 1,
              render_variant: {},
              descriptor: {
                id: 'weather-instance',
                url: 'https://weather.example/{z}/{x}/{y}.png',
              },
            },
            {
              instance_id: 'radar-instance',
              capability_id: 'rainviewer_precipitation_radar',
              label: 'Radar',
              provider: 'rainviewer',
              overlay_type: 'tile',
              rendering_mode: 'xyz',
              scope_key: 'global',
              scope: { kind: 'global' },
              visible: true,
              opacity: 1,
              render_variant: {},
              descriptor: {
                id: 'radar-instance',
                url: 'https://radar.example/{z}/{x}/{y}.png',
              },
            },
          ],
        },
      } as never,
    };
    fixture.detectChanges();
    expect(component.mapSession?.overlay_collection.instances.map((instance) => instance.capability_id)).toEqual([
      'openmeteo_weather_forecast',
      'rainviewer_precipitation_radar',
    ]);
    expect(component.overlays.map((overlay) => overlay.id)).toEqual([
      'weather-instance',
      'radar-instance',
    ]);
    expect(component.mapSession?.basemap?.id).toBe('osm_default');
  });

  it('cleans up map on destroy', () => {
    component.payload = { map_session: makeMapSession() as never };
    fixture.detectChanges();
    fixture.destroy();
    expect(fakeMap.remove).toHaveBeenCalled();
  });

  describe('when idle never fires', () => {
    const sources = new Set<string>();
    const layers = new Set<string>();
    const loads: Array<() => void> = [];
    const sourceDataListeners: Array<(event: unknown) => void> = [];
    const markerSession = () => makeMapSession({
      bounds: [12.4, 41.8, 12.6, 42.0],
      overlay_collection: makeOverlayCollection([{
        id: 'markers', label: 'Markers', type: 'geojson', rendering_mode: 'geojson', provider: 'fixture',
        data: { type: 'FeatureCollection', features: [] },
      }]),
    });
    const rasterSession = () => makeMapSession({
      bounds: [12.4, 41.8, 12.6, 42.0],
      overlay_collection: makeOverlayCollection([{
        id: 'modis', label: 'MODIS', type: 'raster-overlay', rendering_mode: 'raster-tile', provider: 'fixture',
        tile_url_template: 'https://tiles.example/{z}/{x}/{y}.png',
      }]),
    });
    const startCandidate = (registerLayers: boolean, session: () => unknown = markerSession) => {
      sources.clear();
      layers.clear();
      loads.length = 0;
      sourceDataListeners.length = 0;
      fakeMap.on.and.callFake((event: string, layerOrListener: unknown, listener?: () => void) => {
        if (event === 'load') {
          loads.push((typeof layerOrListener === 'function' ? layerOrListener : listener) as () => void);
        }
        if (event === 'sourcedata') {
          sourceDataListeners.push(layerOrListener as (event: unknown) => void);
        }
      });
      fakeMap.addSource.and.callFake((id: string) => sources.add(id));
      fakeMap.addLayer.and.callFake((layer: { id: string }) => {
        if (registerLayers) {
          layers.add(layer.id);
        }
      });
      Object.assign(fakeMap, {
        getSource: jasmine.createSpy('getSource').and.callFake((id: string) => (sources.has(id) ? {} : undefined)),
      });
      fakeMap.getLayer.and.callFake((id: string) => (layers.has(id) ? { type: 'circle' } : undefined));
      const changes: Array<{ state: string; failureCode?: string; checks?: Record<string, boolean>; viewportBounds?: number[] }> = [];
      component.renderStateChange.subscribe((change) => changes.push(change));
      component.payload = { map_session: session() as never };
      fixture.detectChanges();
      loads.forEach((callback) => callback());
      return changes;
    };

    beforeEach(() => jasmine.clock().install());
    afterEach(() => jasmine.clock().uninstall());

    it('acknowledges a verified candidate ready without waiting for idle', () => {
      const changes = startCandidate(true);
      expect(changes.map((change) => change.state)).not.toContain('ready');

      jasmine.clock().tick(4_000);

      const ready = changes.find((change) => change.state === 'ready');
      expect(ready?.checks).toEqual(jasmine.objectContaining({
        required_sources_loaded: true,
        required_layers_present: true,
        viewport_valid: true,
      }));
      jasmine.clock().tick(60_000);
      expect(changes.map((change) => change.state)).not.toContain('failed');
    });

    const readyViewportBounds = (west: number, east: number) => {
      Object.assign(fakeMap, {
        getBounds: jasmine.createSpy('getBounds').and.returnValue({
          getWest: () => west,
          getSouth: () => -91,
          getEast: () => east,
          getNorth: () => 85,
        }),
      });
      const changes = startCandidate(true);
      jasmine.clock().tick(4_000);
      return changes.find((change) => change.state === 'ready')?.viewportBounds;
    };

    it('acknowledges an unwrapped world-extent viewport as the whole world', () => {
      expect(readyViewportBounds(-290, 290)).toEqual([-180, -90, 180, 85]);
    });

    it('wraps an unwrapped antimeridian viewport into EPSG:4326 longitudes', () => {
      expect(readyViewportBounds(170, 190)).toEqual([170, -90, -170, 85]);
    });

    it('never acknowledges a candidate with a missing layer and reports the failed check', () => {
      const changes = startCandidate(false);

      jasmine.clock().tick(31_000);

      expect(changes.map((change) => change.state)).not.toContain('ready');
      const failed = changes.find((change) => change.state === 'failed');
      expect(failed?.failureCode).toBe('render_timeout');
      expect(failed?.checks).toEqual(jasmine.objectContaining({
        style_loaded: true,
        sources_present: true,
        layers_present: false,
        viewport_valid: true,
        tiles_settled: true,
      }));
      expect(fakeMap.remove).toHaveBeenCalledTimes(1);
    });

    it('waits for every raster tile instead of acknowledging on the first delivered tile', async () => {
      spyOn(window, 'fetch').and.returnValue(Promise.reject(new Error('probe offline')));
      let sourceLoaded = false;
      Object.assign(fakeMap, { isSourceLoaded: jasmine.createSpy('isSourceLoaded').and.callFake(() => sourceLoaded) });
      const changes = startCandidate(true, rasterSession);

      sourceDataListeners.forEach((listener) => listener({ sourceId: 'overlay-source-modis', isSourceLoaded: false, tile: {} }));
      jasmine.clock().tick(5_000);
      expect(changes.map((change) => change.state)).not.toContain('ready');

      sourceLoaded = true;
      jasmine.clock().tick(2_000);
      for (let i = 0; i < 10; i += 1) {
        await Promise.resolve();
      }
      expect(changes.map((change) => change.state)).toContain('ready');
    });

    it('fails with render_timeout when raster tiles never settle', () => {
      Object.assign(fakeMap, { isSourceLoaded: jasmine.createSpy('isSourceLoaded').and.returnValue(false) });
      const changes = startCandidate(true, rasterSession);

      sourceDataListeners.forEach((listener) => listener({ sourceId: 'overlay-source-modis', isSourceLoaded: false, tile: {} }));
      jasmine.clock().tick(61_000);

      expect(changes.map((change) => change.state)).not.toContain('ready');
      const failed = changes.find((change) => change.state === 'failed');
      expect(failed?.failureCode).toBe('render_timeout');
      expect(failed?.checks).toEqual(jasmine.objectContaining({ tiles_settled: false }));
    });
  });
});
