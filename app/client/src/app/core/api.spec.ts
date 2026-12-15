import {
  API_BASE_URL,
  API_CONVERSATION_PATH,
} from './constants';
import {
  ApiRequestError,
  buildApiError,
  executeApiRequest,
  fetchConversationSnapshot,
} from './api';
import {
  buildModelDescription,
  normalizeMapOverlayEntry,
  normalizeMapSession,
  parseCatalogResponse,
  parseConversationSnapshotResponse,
  parseModelSettingsResponse,
  parseRunTraceResponse,
} from './api-parsers';

const catalogEntry = (overrides: Record<string, unknown> = {}): Record<string, unknown> => ({
  id: 'entry',
  name: 'Entry',
  kind: 'overlay',
  type: 'overlay',
  description: 'A catalog entry.',
  provider: 'provider',
  requires_credentials: false,
  is_available: true,
  supports_map: true,
  supports_direct_text: false,
  coverage: 'global',
  action_tags: [],
  task_tags: [],
  source_protocol: 'provider-api',
  data_format: 'geojson',
  geometry_type: 'mixed',
  queryable: true,
  endpoint_health: 'functional',
  auth_mode: 'none',
  official_docs_url: 'https://example.test/docs',
  capability_kind: 'vector-overlay',
  rendering_mode: 'geojson',
  reliability: {
    status: 'functional',
    last_audited: '2026-08-31',
    known_limitations: [],
  },
  auth: {
    type: 'none',
    required: false,
    provider_key: null,
    access_page_provider_id: null,
  },
  metadata: {},
  ...overrides,
});

const nativeConversationState = (conversationId: string) => ({
  schema_version: 2,
  conversation_id: conversationId,
  revision: 1,
  active_directives: [],
  summary: null,
  goal: null,
  route: null,
  constraints: {},
  resolved_locations: {},
  evidence_refs: [],
  committed_map_session: null,
  pending_clarification: null,
});

describe('core/api', () => {
  const originalFetch = window.fetch;

  afterEach(() => {
    window.fetch = originalFetch;
  });

  it('parseCatalogResponse normalizes entries', () => {
    const parsed = parseCatalogResponse({
      capabilities: [
        catalogEntry({ id: 'b1', name: 'b1', kind: 'basemap', type: 'basemap', capability_kind: 'basemap' }),
      ],
      basemaps: [
        catalogEntry({ id: 'b1', name: 'b1', kind: 'basemap', type: 'basemap', capability_kind: 'basemap' }),
      ],
      overlays: [
        catalogEntry({
          id: 'o1',
          name: 'o1',
          kind: 'overlay',
          capability_kind: 'raster-overlay',
          rendering_mode: 'wmts',
          reliability: {
            status: 'partial',
            last_audited: '2026-05-11',
            known_limitations: ['time dimension'],
          },
          auth: {
            type: 'api-key',
            required: true,
            provider_key: 'tomtom',
            access_page_provider_id: 'tomtom',
          },
        }),
      ],
      providers: [],
      cameras: [],
      transit: [],
      tools: [],
    });
    expect(parsed.basemaps?.[0].id).toBe('b1');
    expect(parsed.basemaps?.[0].name).toBe('b1');
    expect(parsed.overlays?.[0].id).toBe('o1');
    expect(parsed.overlays?.[0].name).toBe('o1');
    expect(parsed.overlays?.[0].capability_kind).toBe('raster-overlay');
    expect(parsed.overlays?.[0].rendering_mode).toBe('wmts');
    expect(parsed.overlays?.[0].reliability?.status).toBe('partial');
    expect(parsed.overlays?.[0].auth?.providerKey).toBe('tomtom');
  });

  it('parseCatalogResponse does not reconstruct grouped arrays from capabilities', () => {
    const parsed = parseCatalogResponse({
      capabilities: [catalogEntry({ id: 'b1', kind: 'basemap', type: 'basemap', capability_kind: 'basemap' })],
      providers: [],
      basemaps: [],
      overlays: [],
      cameras: [],
      transit: [],
      tools: [],
    });
    expect(parsed.capabilities.length).toBe(1);
    expect(parsed.basemaps?.length ?? 0).toBe(0);
    expect(parsed.overlays?.length ?? 0).toBe(0);
  });

  it('parseModelSettingsResponse accepts the current contract', () => {
    const parsed = parseModelSettingsResponse({
      active_provider_mode: 'cloud',
      agent_model_provider: '',
      agent_model_name: '',
      ollama_url: 'http://127.0.0.1:11434',
      openai_base_url: null,
      google_base_url: null,
      deepseek_base_url: null,
      credentials: {},
      credential_health: { openai: { api_key: 'unreadable' } },
      selected_model_context: {
        provider: '',
        model: '',
        context_window_tokens: null,
        maximum_output_tokens: null,
        context_profile_source: 'unknown',
      },
    });
    expect(parsed.active_provider_mode).toBe('cloud');
    expect(parsed.agent_model_provider).toBe('');
    expect(parsed.ollama_url).toBe('http://127.0.0.1:11434');
    expect(parsed.credentials).toEqual({});
    expect(parsed.credential_health?.openai.api_key).toBe('unreadable');
    expect(parsed.deepseek_base_url).toBeNull();
  });

  it('parseModelSettingsResponse rejects missing current fields', () => {
    expect(() => parseModelSettingsResponse({ credential_health: {} })).toThrowError(/Invalid model settings API response/);
  });

  it('parseModelSettingsResponse rejects noncanonical provider IDs', () => {
    expect(() => parseModelSettingsResponse({
      active_provider_mode: 'cloud',
      agent_model_provider: 'OpenAI',
      agent_model_name: 'gpt-4.1-mini',
      ollama_url: 'http://127.0.0.1:11434',
      openai_base_url: null,
      google_base_url: null,
      deepseek_base_url: null,
      credentials: {},
      credential_health: {},
      selected_model_context: {
        provider: 'OpenAI',
        model: 'gpt-4.1-mini',
        context_window_tokens: null,
        maximum_output_tokens: null,
        context_profile_source: 'unknown',
      },
    })).toThrowError(/canonical registered provider ID/);
  });

  it('parses run trace events and rejects retired entries and trace fields', () => {
    const event = {
      event_id: 'event-1',
      sequence: 1,
      run_id: 'run-1',
      run_version: 1,
      kind: 'tool_started',
      timestamp: '2026-10-21T12:00:00Z',
    };
    const response = {
      conversation_id: 'conv-1',
      run_id: 'run-1',
      events: [event],
    };

    expect(parseRunTraceResponse(response).entries).toEqual([jasmine.objectContaining(event)]);
    expect(() => parseRunTraceResponse({ ...response, events: undefined, entries: [event] }))
      .toThrowError(/entries must be an array/);
    expect(() => parseRunTraceResponse({ ...response, events: undefined, trace: [event] }))
      .toThrowError(/entries must be an array/);
  });

  it('rejects map payloads that lack a verified basemap or contain invalid geographic data', () => {
    const validSession = {
      session_id: 'map-1',
      resolved_location: { label: 'Rome', latitude: 41.9, longitude: 12.5 },
      basemap_id: 'osm_default',
      basemap: {
        id: 'osm_default',
        label: 'OpenStreetMap',
        provider: 'openstreetmap',
        tile_url: '/api/geospatial/tiles/osm_default/{z}/{x}/{y}.png',
        render_status: 'available',
      },
      viewport: { center_latitude: 41.9, center_longitude: 12.5, radius_m: 2500 },
      center: { latitude: 41.9, longitude: 12.5 },
      bounds: [12.4, 41.8, 12.6, 42],
      overlay_collection: { collection_id: 'active-map', revision: 0, instances: [] },
    };

    expect(normalizeMapSession(validSession)?.basemap?.id).toBe('osm_default');
    expect(normalizeMapSession({ ...validSession, bounds: null })?.center).toEqual({ latitude: 41.9, longitude: 12.5 });
    expect(normalizeMapSession({ ...validSession, basemap: undefined })).toBeNull();
    expect(normalizeMapSession({
      ...validSession,
      resolved_location: { label: 'Rome', latitude: 141.9, longitude: 12.5 },
    })).toBeNull();
    expect(normalizeMapSession({ ...validSession, bounds: [12.6, 41.8, 12.4, 42] })).toBeNull();
    expect(normalizeMapSession({ ...validSession, overlay_ids: [] })).toBeNull();
    expect(normalizeMapSession({ ...validSession, overlays: [] })).toBeNull();
    expect(normalizeMapSession({ ...validSession, requested_overlay_ids: [] })).toBeNull();
    expect(normalizeMapOverlayEntry({
      id: 'broken',
      label: 'Broken',
      provider: 'fixture',
      type: 'geojson',
      data: {
        type: 'FeatureCollection',
        features: [{
          type: 'Feature',
          geometry: { type: 'Point', coordinates: [181, 41] },
          properties: {},
        }],
      },
    })).toBeNull();
  });

  it('parseConversationSnapshotResponse accepts the current durable contract', () => {
    const parsed = parseConversationSnapshotResponse({
      conversation_id: 'conv-abc',
      title: 'Rome map',
      context_revision: 4,
      messages: [
        { role: 'user', content: 'Show Rome', created_at: '2026-08-31T10:00:00Z' },
        { role: 'assistant', content: 'Done', created_at: '2026-08-31T10:00:01Z' },
      ],
      memory_snapshot: { location_slots: [] },
      conversation_state: nativeConversationState('conv-abc'),
      map_session: null,
      active_run: {
        run_id: 'run-1',
        run_version: 2,
        state: 'running',
      },
    });

    expect(parsed.conversation_id).toBe('conv-abc');
    expect(parsed.messages.length).toBe(2);
    expect(parsed.messages[1].kind).toBe('normal');
    expect(parsed.active_run?.run_id).toBe('run-1');
  });

  it('parseConversationSnapshotResponse rejects legacy or malformed durable state', () => {
    expect(() => parseConversationSnapshotResponse({
      conversation_id: 'conv-abc',
      context_revision: 1,
      messages: [{ role: 'assistant', content: 'missing timestamp' }],
      memory_snapshot: {},
    })).toThrow();
    expect(() => parseConversationSnapshotResponse({
      conversation_id: 'conv-abc',
      context_revision: 1,
      messages: [],
      memory_snapshot: {},
      conversation_state: { schema_version: 2 },
    })).toThrow();
  });

  it('fetchConversationSnapshot uses the encoded conversation route', async () => {
    const fetchSpy = jasmine.createSpy('fetch').and.resolveTo(
      new Response(JSON.stringify({
        conversation_id: 'conv/abc',
        title: null,
        context_revision: 0,
        messages: [],
        memory_snapshot: {},
        conversation_state: nativeConversationState('conv/abc'),
        map_session: null,
        active_run: null,
      }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );
    (window.fetch as unknown) = fetchSpy;

    await fetchConversationSnapshot('conv/abc');

    expect(fetchSpy.calls.mostRecent().args[0]).toBe(
      `${API_BASE_URL}${API_CONVERSATION_PATH('conv/abc')}`,
    );
  });

  it('buildApiError builds ApiRequestError', async () => {
    const response = new Response(JSON.stringify({ detail: 'bad request' }), {
      status: 400,
      statusText: 'Bad Request',
      headers: { 'Content-Type': 'application/json' },
    });
    const err = await buildApiError(response);
    expect(err instanceof ApiRequestError).toBeTrue();
    expect(err.message).toBe('bad request');
    expect(err.status).toBe(400);
  });

  it('aborts a request at the endpoint timeout boundary', async () => {
    const fetchSpy = jasmine.createSpy('fetch').and.callFake(
      (_url: string, init: RequestInit) => new Promise((_resolve, reject) => {
        init.signal?.addEventListener('abort', () => {
          const error = new Error('aborted');
          error.name = 'AbortError';
          reject(error);
        }, { once: true });
      }),
    );
    (window.fetch as unknown) = fetchSpy;

    await expectAsync(executeApiRequest('/api/chat/settings', { method: 'PATCH' }, 1))
      .toBeRejectedWithError(ApiRequestError, 'Request timed out before completion.');
  });

  [
    {
      label: 'treats placeholder local Ollama descriptions as missing',
      payload: {
        description: 'local',
        metadata: {
          family: 'qwen2',
          parameter_size: '7.6B',
          quantization_level: 'Q4_K_M',
        },
      },
      expected: 'Optimized for qwen2 7.6B Q4_K_M.',
    },
    {
      label: 'treats Ollama technical summaries as generated metadata, not authored descriptions',
      payload: {
        description: 'qwen2 | 7.6B | Q4_K_M',
        metadata: {
          family: 'qwen2',
          parameter_size: '7.6B',
          quantization_level: 'Q4_K_M',
        },
      },
      expected: 'Optimized for qwen2 7.6B Q4_K_M.',
    },
    {
      label: 'keeps provider-authored model descriptions',
      payload: {
        description: 'A provider-authored summary.',
        metadata: {},
      },
      expected: 'A provider-authored summary.',
    },
  ].forEach(({ label, payload, expected }) => {
    it(label, () => {
      expect(buildModelDescription(payload)).toBe(expected);
    });
  });
});
