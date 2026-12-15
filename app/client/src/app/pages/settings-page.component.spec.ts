import { TestBed } from '@angular/core/testing';
import { Component, ChangeDetectionStrategy } from '@angular/core';
import { provideRouter, Router } from '@angular/router';

import { ApiClientService } from '../core/api-client.service';
import { defaultAppState } from '../core/app-state';
import { AppStateStoreService } from '../core/app-state-store.service';
import { UserFacingErrorService } from '../core/user-facing-error.service';
import { CapabilityDescriptor, RuntimeSettingsResponse } from '../core/types';
import { SettingsPageComponent } from './settings-page.component';

@Component({ changeDetection: ChangeDetectionStrategy.Eager,
 template: '' })
class TestRouteComponent {}

const libraryResponse = (overrides: Partial<{ cloud: unknown[]; local: unknown[]; sources: Record<string, unknown> }> = {}) => ({
  cloud: overrides.cloud ?? [],
  local: overrides.local ?? [],
  sources: overrides.sources ?? { ollama: { ok: true, reachable: true, model_count: 0, message: null } },
});

describe('pages/settings-page.component', () => {
  let router: Router;
  let store: jasmine.SpyObj<AppStateStoreService>;
  let errors: jasmine.SpyObj<UserFacingErrorService>;
  let apiClient: jasmine.SpyObj<ApiClientService>;
  let fetchChatSettingsMock: jasmine.Spy;
  let fetchChatModelsMock: jasmine.Spy;
  let updateChatSettingsMock: jasmine.Spy;
  let checkOllamaHealthMock: jasmine.Spy;
  let refreshOllamaModelsMock: jasmine.Spy;
  let pullOllamaModelMock: jasmine.Spy;
  let fetchGeospatialProviderAccountSetupsMock: jasmine.Spy;
  let fetchRuntimeSettingsMock: jasmine.Spy;
  let updateRuntimeSettingsMock: jasmine.Spy;
  let fetchDatabaseSettingsMock: jasmine.Spy;
  let testDatabaseConnectionMock: jasmine.Spy;
  let updateDatabaseSettingsMock: jasmine.Spy;

  const runtimeSettingsResponse = (): RuntimeSettingsResponse => ({
    schema_version: 1,
    nominatim: { base_url: 'https://nominatim.example/search', user_agent: 'AEGIS-test', timeout: 10 },
    map: { default_basemap_id: 'osm_default' },
    chat: { application_timezone: 'UTC' },
    openmeteo: { weather_base_url: 'https://weather.example', air_quality_base_url: 'https://air.example', user_agent: 'AEGIS-test', timeout: 15, cache_ttl_s: 600, min_call_interval_s: 0.15 },
    overpass: { base_url: 'https://overpass.example', user_agent: 'AEGIS-test', timeout: 20, cache_ttl_s: 600, min_call_interval_s: 0.2, default_radius_m: 2500, default_limit: 30 },
    rainviewer: { metadata_url: 'https://rain.example', user_agent: 'AEGIS-test', timeout: 15, cache_ttl_s: 300, min_call_interval_s: 0.2, tile_smooth: 1, tile_snow: 1 },
    gibs: { timeout: 30, capabilities_ttl_s: 3600 },
    agent_execution: {
      initial_run_seconds: 90, simple_seconds: 150, complex_seconds: 300, context_assembly_seconds: 5,
      native_model_call_seconds: 60, tool_execution_seconds: 45, tool_absolute_seconds: 90, map_assembly_seconds: 20,
      persistence_seconds: 5, render_ack_seconds: 90, max_tool_result_chars: 4096, max_iterations: 12,
      max_render_attempts: 3, max_discovery_attempts: 2, max_no_progress_corrections: 2, max_unproductive_steps: 3, simple_max_model_calls: 4, complex_max_model_calls: 10,
      simple_max_tool_calls: 6, complex_max_tool_calls: 20, simple_max_state_transitions: 32,
      complex_max_state_transitions: 64, max_parallel_tool_calls: 8, max_consecutive_tool_failures: 3,
      max_same_failed_fingerprint: 2, max_route_corrections: 1, max_validation_corrections: 2,
      model_max_attempts: 2, provider_max_attempts: 2, retry_backoff_base_seconds: 0.25,
      retry_backoff_max_seconds: 2, provider_request_seconds: 10,
      vision_policy: 'disabled', vision_max_calls: 2,
      max_output_tokens: 16384,
    },
    restart_required: false,
    message: null,
  });

  beforeEach(async () => {
    store = jasmine.createSpyObj<AppStateStoreService>('AppStateStoreService', ['getSettingsPage', 'updateSettingsPage']);
    store.getSettingsPage.and.returnValue(defaultAppState().settingsPage);
    errors = jasmine.createSpyObj<UserFacingErrorService>('UserFacingErrorService', ['toUserFacingError', 'normalizeDisplayText', 'isLowLevelConnectionError']);
    errors.toUserFacingError.and.callFake((_: unknown, fallback: string) => fallback);
    errors.normalizeDisplayText.and.callFake((value: string) => value);
    errors.isLowLevelConnectionError.and.returnValue(true);

    apiClient = jasmine.createSpyObj<ApiClientService>('ApiClientService', [
      'fetchChatSettings',
      'fetchChatModels',
      'updateChatSettings',
      'checkOllamaHealth',
      'refreshOllamaModels',
      'pullOllamaModel',
      'fetchGeospatialProviderAccountSetups',
      'fetchCatalog',
      'fetchRuntimeSettings',
      'updateRuntimeSettings',
      'fetchDatabaseSettings',
      'testDatabaseConnection',
      'updateDatabaseSettings',
    ]);
    fetchChatSettingsMock = jasmine.createSpy('fetchChatSettings').and.resolveTo({
      active_provider_mode: 'cloud',
      agent_model_provider: '',
      agent_model_name: '',
      ollama_url: 'http://127.0.0.1:11434',
      openai_base_url: null,
      google_base_url: null,
      deepseek_base_url: null,
      credentials: {},
      credential_health: {},
    });
    fetchChatModelsMock = jasmine.createSpy('fetchChatModels').and.resolveTo(libraryResponse({
      cloud: [{ id: 'gpt-4.1-mini', name: 'gpt-4.1-mini', description: 'cloud', provider: 'openai', capabilities: [], metadata: {} }],
      local: [{ id: 'llama3.2', name: 'llama3.2', description: 'local', provider: 'ollama', capabilities: [], metadata: {} }],
      sources: { ollama: { ok: true, reachable: true, model_count: 1, message: null } },
    }));
    updateChatSettingsMock = jasmine.createSpy('updateChatSettings').and.callFake(async (payload) => payload as never);
    checkOllamaHealthMock = jasmine.createSpy('checkOllamaHealth').and.resolveTo({ ok: true, detail: 'ok' });
    refreshOllamaModelsMock = jasmine.createSpy('refreshOllamaModels').and.resolveTo({ status: 'ok' });
    pullOllamaModelMock = jasmine.createSpy('pullOllamaModel').and.resolveTo({});
    fetchGeospatialProviderAccountSetupsMock = jasmine.createSpy('fetchGeospatialProviderAccountSetups').and.resolveTo({ providers: [] });
    fetchRuntimeSettingsMock = jasmine.createSpy('fetchRuntimeSettings').and.resolveTo(runtimeSettingsResponse());
    updateRuntimeSettingsMock = jasmine.createSpy('updateRuntimeSettings').and.callFake(async () => runtimeSettingsResponse());
    fetchDatabaseSettingsMock = jasmine.createSpy('fetchDatabaseSettings').and.resolveTo({
      backend: 'sqlite',
      database_path: 'C:\\aegis-test\\active.db',
      sqlite_lock_timeout_seconds: 60,
      active: true,
    });
    testDatabaseConnectionMock = jasmine.createSpy('testDatabaseConnection').and.rejectWith(new Error('connection unavailable'));
    updateDatabaseSettingsMock = jasmine.createSpy('updateDatabaseSettings').and.rejectWith(new Error('connection unavailable'));

    apiClient.fetchChatSettings.and.callFake(() => fetchChatSettingsMock());
    apiClient.fetchChatModels.and.callFake((provider) => fetchChatModelsMock(provider));
    apiClient.updateChatSettings.and.callFake((payload) => updateChatSettingsMock(payload));
    apiClient.checkOllamaHealth.and.callFake(() => checkOllamaHealthMock());
    apiClient.refreshOllamaModels.and.callFake(() => refreshOllamaModelsMock());
    apiClient.pullOllamaModel.and.callFake((model) => pullOllamaModelMock(model));
    apiClient.fetchGeospatialProviderAccountSetups.and.callFake(() => fetchGeospatialProviderAccountSetupsMock());
    apiClient.fetchCatalog.and.resolveTo({ capabilities: [], basemaps: [], overlays: [], tools: [] });
    apiClient.fetchRuntimeSettings.and.callFake(() => fetchRuntimeSettingsMock());
    apiClient.updateRuntimeSettings.and.callFake((payload) => updateRuntimeSettingsMock(payload));
    apiClient.fetchDatabaseSettings.and.callFake(() => fetchDatabaseSettingsMock());
    apiClient.testDatabaseConnection.and.callFake((payload) => testDatabaseConnectionMock(payload));
    apiClient.updateDatabaseSettings.and.callFake((payload) => updateDatabaseSettingsMock(payload));

    await TestBed.configureTestingModule({
      imports: [SettingsPageComponent],
      providers: [
        provideRouter([{ path: 'settings', component: TestRouteComponent }]),
        { provide: ApiClientService, useValue: apiClient },
        { provide: AppStateStoreService, useValue: store },
        { provide: UserFacingErrorService, useValue: errors },
      ],
    }).compileComponents();
    router = TestBed.inject(Router);
  });

  it('parses only the UI catalog query params', () => {
    window.history.replaceState({}, '', '/settings?q=gpt&mode=cloud');
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    const component = fixture.componentInstance;
    expect(component.searchText).toBe('gpt');
    expect(component.settings.active_provider_mode).toBe('cloud');
  });

  it('loadData success and failure paths', async () => {
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    expect(fetchChatSettingsMock).toHaveBeenCalled();
    expect(fetchChatModelsMock).toHaveBeenCalled();

    fetchChatSettingsMock.and.rejectWith(new Error('boom'));
    const fixture2 = TestBed.createComponent(SettingsPageComponent);
    fixture2.detectChanges();
    await fixture2.whenStable();
    expect(fixture2.componentInstance.statusText).toContain('Could not load model settings right now.');
  });

  it('provider/search filters apply correctly', async () => {
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const component = fixture.componentInstance;
    component.setProviderFilter('openai');
    component.setSearchText('gpt');
    expect(component.displayedModels.length).toBe(1);
  });

  it('capability filters narrow models and context sort orders them', async () => {
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const component = fixture.componentInstance;
    const all = component.displayedModels;
    expect(all.length).toBeGreaterThan(0);

    component.toggleCapabilityFilter('supports_embeddings');
    expect(component.displayedModels.every((model) => model.supports_embeddings === true)).toBeTrue();
    component.toggleCapabilityFilter('supports_embeddings');
    expect(component.displayedModels.length).toBe(all.length);

    component.setSortKey('context');
    const contexts = component.displayedModels.map((model) => model.context_window_tokens ?? 0);
    expect(contexts).toEqual([...contexts].sort((a, b) => b - a));
    component.resetModelFilters();
    expect(component.hasActiveModelFilters).toBeFalse();
  });

  it('loads DeepSeek models when the DeepSeek filter is selected with a saved key', async () => {
    window.history.replaceState({}, '', '/settings');
    fetchChatSettingsMock.and.resolveTo({
      active_provider_mode: 'cloud',
      agent_model_provider: 'openai',
      agent_model_name: 'gpt-4.1-mini',
      ollama_url: 'http://127.0.0.1:11434',
      openai_base_url: null,
      google_base_url: null,
      deepseek_base_url: null,
      credentials: { deepseek: { api_key: true } },
      credential_health: { deepseek: { api_key: 'healthy' } },
    });
    fetchChatModelsMock.and.callFake(async (provider?: string) => (
      provider === 'deepseek'
        ? libraryResponse({
          cloud: [{ id: 'deepseek-v4-flash', name: 'deepseek-v4-flash', description: 'deepseek', provider: 'deepseek', capabilities: ['tools', 'structured_output'], supports_tools: true, supports_structured_output: true, metadata: {} }],
          local: [{ id: 'llama3.2', name: 'llama3.2', description: 'local', provider: 'ollama', capabilities: [], metadata: {} }],
          sources: {
            ollama: { ok: true, reachable: true, model_count: 1, message: null },
            deepseek: { ok: true, model_count: 1, message: null },
          },
        })
        : libraryResponse({
          cloud: [{ id: 'gpt-4.1-mini', name: 'gpt-4.1-mini', description: 'cloud', provider: 'openai', capabilities: [], metadata: {} }],
          local: [{ id: 'llama3.2', name: 'llama3.2', description: 'local', provider: 'ollama', capabilities: [], metadata: {} }],
          sources: { ollama: { ok: true, reachable: true, model_count: 1, message: null } },
        })
    ));
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();

    await fixture.componentInstance.setProviderFilter('deepseek');
    await fixture.whenStable();

    expect(fetchChatModelsMock).toHaveBeenCalledWith('deepseek');
    expect(fixture.componentInstance.displayedModels.some((model) => model.provider === 'deepseek')).toBeTrue();
  });

  it('surfaces DeepSeek load failures instead of showing a silent empty state', async () => {
    fetchChatSettingsMock.and.resolveTo({
      active_provider_mode: 'cloud',
      agent_model_provider: 'deepseek',
      agent_model_name: 'deepseek-chat',
      ollama_url: 'http://127.0.0.1:11434',
      openai_base_url: null,
      google_base_url: null,
      deepseek_base_url: null,
      credentials: { deepseek: { api_key: true } },
      credential_health: { deepseek: { api_key: 'healthy' } },
    });
    fetchChatModelsMock.and.callFake(async (provider?: string) => (
      provider === 'deepseek'
        ? libraryResponse({
          cloud: [],
          local: [],
          sources: {
            ollama: { ok: false, reachable: false, model_count: 0, message: 'Unable to reach Ollama.' },
            deepseek: { ok: false, model_count: 0, message: 'Could not load DeepSeek models right now.' },
          },
        })
        : libraryResponse({
          cloud: [{ id: 'gpt-4.1-mini', name: 'gpt-4.1-mini', description: 'cloud', provider: 'openai', capabilities: [], metadata: {} }],
          local: [],
          sources: { ollama: { ok: false, reachable: false, model_count: 0, message: 'Unable to reach Ollama.' } },
        })
    ));

    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    fixture.componentInstance.setProviderFilter('deepseek');
    await fixture.whenStable();
    fixture.detectChanges();

    expect(fixture.componentInstance.deepSeekLoadFailed).toBeTrue();
    expect(fixture.componentInstance.statusText).toContain('Could not load DeepSeek models right now.');
    expect(fixture.nativeElement.textContent).toContain('DeepSeek models could not be loaded.');
  });

  it('keeps the All provider filter active after the initial model load', async () => {
    window.history.replaceState({}, '', '/settings');
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    fixture.detectChanges();

    const buttons = Array.from(
      fixture.nativeElement.querySelectorAll('.provider-filter-toggle button'),
    ) as HTMLButtonElement[];
    const activeButton = buttons.find((button) => button.classList.contains('active'));

    expect(activeButton?.textContent?.trim()).toBe('All');
    expect(fixture.componentInstance.displayedModels.length).toBeGreaterThan(0);
  });

  it('does not show an unavailable Ollama assignment warning when nothing is selected', async () => {
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();

    expect(fixture.componentInstance.unavailableAssignedOllamaModels).toEqual([]);
    expect(fixture.nativeElement.textContent).not.toContain('Assigned local model unavailable.');
  });

  it('keeps richer Ollama library descriptions for installed models', async () => {
    window.history.replaceState({}, '', '/settings');
    fetchChatModelsMock.and.resolveTo(libraryResponse({
      cloud: [{
        id: 'gemma4',
        name: 'gemma4',
        description: 'Detailed library description for the installed model family.',
        provider: 'ollama',
        capabilities: ['chat'],
        metadata: { source: 'library' },
      }],
      local: [{
        id: 'gemma4:31b',
        name: 'gemma4:31b',
        description: 'local',
        provider: 'ollama',
        capabilities: [],
        metadata: { quantization: 'Q4_K_M' },
      }],
      sources: { ollama: { ok: true, reachable: true, model_count: 1, message: null } },
    }));
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const model = fixture.componentInstance.displayedModels.find((item) => item.id === 'gemma4:31b');
    expect(model?.description).toContain('Detailed library description');
  });

  it('does not treat cloud DeepSeek models as local when names overlap', async () => {
    window.history.replaceState({}, '', '/settings');
    fetchChatSettingsMock.and.resolveTo({
      active_provider_mode: 'cloud',
      agent_model_provider: '',
      agent_model_name: '',
      ollama_url: 'http://127.0.0.1:11434',
      openai_base_url: null,
      google_base_url: null,
      deepseek_base_url: null,
      credentials: { deepseek: { api_key: true } },
      credential_health: { deepseek: { api_key: 'healthy' } },
    });
    fetchChatModelsMock.and.callFake(async (provider?: string) => (
      provider === 'deepseek'
        ? libraryResponse({
          cloud: [{
            id: 'deepseek-chat',
            name: 'deepseek-chat',
            description: 'cloud deepseek',
            provider: 'deepseek',
            capabilities: ['tools', 'structured_output'],
            supports_tools: true,
            supports_structured_output: true,
            metadata: {},
          }],
          local: [{
            id: 'deepseek-chat',
            name: 'deepseek-chat',
            description: 'local',
            provider: 'ollama',
            capabilities: ['tools', 'structured_output'],
            supports_tools: true,
            supports_structured_output: true,
            metadata: {},
          }],
          sources: {
            ollama: { ok: true, reachable: true, model_count: 1, message: null },
            deepseek: { ok: true, model_count: 1, message: null },
          },
        })
        : libraryResponse({
          cloud: [],
          local: [{
            id: 'deepseek-chat',
            name: 'deepseek-chat',
            description: 'local',
            provider: 'ollama',
            capabilities: ['tools', 'structured_output'],
            supports_tools: true,
            supports_structured_output: true,
            metadata: {},
          }],
          sources: { ollama: { ok: true, reachable: true, model_count: 1, message: null } },
        })
    ));

    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    await fixture.componentInstance.setProviderFilter('deepseek');
    await fixture.whenStable();

    const deepseekModel = fixture.componentInstance.displayedModels.find((model) => model.provider === 'deepseek');
    expect(deepseekModel).toBeDefined();
    expect(fixture.componentInstance.requiresPull(deepseekModel!)).toBeFalse();
    const summary = fixture.componentInstance.selectedAgentModelSummary;
    expect(summary?.provider === 'deepseek' ? summary.installedLocally : true).toBeTrue();
  });

  it('provides fallback descriptions for installed local models', async () => {
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const localModel = {
      id: 'qwen2.5:7b',
      name: 'qwen2.5:7b',
      description: 'local',
      provider: 'ollama',
      capabilities: [],
      metadata: {},
    };
    expect(fixture.componentInstance.modelDescription(localModel)).toContain('Installed Ollama model');
  });

  it('applyAgentModelSelection updates settings and status text', async () => {
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const component = fixture.componentInstance;
    await component.applyAgentModelSelection({
      id: 'gpt-4.1',
      name: 'gpt-4.1',
      description: 'agent model',
      provider: 'openai',
      capabilities: ['tools', 'structured_output'],
      supports_tools: true,
      supports_structured_output: true,
      metadata: {},
    });
    expect(updateChatSettingsMock).toHaveBeenCalled();
    expect(component.statusText).toContain('Selected');
  });

  it('applyAgentModelSelection updates the selected card state before the save completes', async () => {
    let resolveUpdate: ((value: unknown) => void) | undefined;
    updateChatSettingsMock.and.returnValue(new Promise((resolve) => {
      resolveUpdate = resolve;
    }));

    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const component = fixture.componentInstance;
    const model = {
      id: 'gpt-4.1',
      name: 'gpt-4.1',
      description: 'agent model',
      provider: 'openai',
      capabilities: ['tools', 'structured_output'],
      supports_tools: true,
      supports_structured_output: true,
      metadata: {},
    };

    const selectionPromise = component.applyAgentModelSelection(model);

    expect(component.isAgentModelSelected(model)).toBeTrue();
    expect(component.statusText).toContain('Selecting gpt-4.1 as agent model...');

    resolveUpdate?.({
      active_provider_mode: 'cloud',
      agent_model_provider: 'openai',
      agent_model_name: 'gpt-4.1',
      ollama_url: 'http://127.0.0.1:11434',
      openai_base_url: null,
      google_base_url: null,
      deepseek_base_url: null,
      credentials: {},
      credential_health: {},
    });
    await selectionPromise;

    expect(component.statusText).toContain('Selected gpt-4.1 as agent model');
  });

  it('pulls a missing Ollama model before assigning it', async () => {
    fetchChatModelsMock.and.resolveTo(libraryResponse({
      cloud: [{ id: 'llama3.1', name: 'llama3.1', description: 'library', provider: 'ollama', capabilities: ['structured_output', 'tools'], supports_tools: true, supports_structured_output: true, metadata: {} }],
      local: [],
      sources: { ollama: { ok: true, reachable: true, model_count: 0, message: null } },
    }));
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const component = fixture.componentInstance;
    component.setProviderFilter('ollama');

    fetchChatModelsMock.and.resolveTo(libraryResponse({
      cloud: [{ id: 'llama3.1', name: 'llama3.1', description: 'library', provider: 'ollama', capabilities: ['structured_output', 'tools'], supports_tools: true, supports_structured_output: true, metadata: {} }],
      local: [{ id: 'llama3.1', name: 'llama3.1', description: 'local', provider: 'ollama', capabilities: ['structured_output', 'tools'], supports_tools: true, supports_structured_output: true, metadata: {} }],
      sources: { ollama: { ok: true, reachable: true, model_count: 1, message: null } },
    }));

    await component.applyAgentModelSelection({
      id: 'llama3.1',
      name: 'llama3.1',
      description: 'library',
      provider: 'ollama',
      capabilities: ['structured_output', 'tools'],
      supports_tools: true,
      supports_structured_output: true,
      metadata: {},
    });

    expect(pullOllamaModelMock).toHaveBeenCalledWith('llama3.1');
    expect(refreshOllamaModelsMock).toHaveBeenCalled();
    expect(updateChatSettingsMock).toHaveBeenCalled();
    expect(component.statusText).toContain('Selected llama3.1 as agent model');
  });

  it('applyAgentModelSelection does not send read-only credential health fields', async () => {
    fetchChatSettingsMock.and.resolveTo({
      active_provider_mode: 'local',
      agent_model_provider: 'ollama',
      agent_model_name: 'llama3.2',
      ollama_url: 'http://127.0.0.1:11434',
      openai_base_url: null,
      google_base_url: null,
      deepseek_base_url: null,
      credentials: { openai: { api_key: true }, google: { api_key: true } },
      credential_health: { openai: { api_key: 'unreadable' }, google: { api_key: 'healthy' } },
    });
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();

    await fixture.componentInstance.applyAgentModelSelection({
      id: 'llama3.2',
      name: 'llama3.2',
      description: 'agent model',
      provider: 'ollama',
      capabilities: ['tools', 'structured_output'],
      supports_tools: true,
      supports_structured_output: true,
      metadata: {},
    });

    const payload = updateChatSettingsMock.calls.mostRecent().args[0];
    expect(payload.credential_health).toBeUndefined();
    expect(payload.credentials.openai.api_key).toBeUndefined();
    expect(payload.credentials.google.api_key).toBeUndefined();
  });

  it('API key validation rules enforce OpenAI, Google, and DeepSeek prefixes', async () => {
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const component = fixture.componentInstance;
    component.setCloudCredentialValue('openai', 'bad-openai-key');
    component.setCloudCredentialValue('google', 'bad-google-key');
    component.setCloudCredentialValue('deepseek', 'bad-deepseek-key');
    await component.saveCloudProvider('openai');
    await component.saveCloudProvider('google');
    await component.saveCloudProvider('deepseek');
    expect(component.keyValidationErrors.openai).toContain('sk-');
    expect(component.keyValidationErrors.google).toContain('AIza');
    expect(component.keyValidationErrors.deepseek).toContain('sk-');
  });

  it('saves one model-provider credential through the shared settings owner', async () => {
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const component = fixture.componentInstance;
    const updated = {
      ...component.settings,
      credentials: { 'opencode-go': { api_key: true } },
      credential_health: { 'opencode-go': { api_key: 'healthy' } },
    };
    updateChatSettingsMock.and.resolveTo(updated);
    component.opencodeGoKey = 'go-secret-value-12345';

    await component.saveCloudProvider('opencode-go');

    const payload = updateChatSettingsMock.calls.mostRecent().args[0];
    expect(payload.credentials).toEqual({ 'opencode-go': { api_key: 'go-secret-value-12345' } });
    expect(payload.credential_health).toBeUndefined();
    expect(component.settings.credentials['opencode-go']?.api_key).toBeTrue();
    expect(component.opencodeGoKey).toBe('');
    expect(component.modelProviderHealth('opencode-go')).toContain('readable');
  });

  it('sends a model-provider key only when Save key is clicked', async () => {
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const component = fixture.componentInstance;
    component.activeSection = 'model-providers';
    fixture.detectChanges();
    updateChatSettingsMock.and.resolveTo({
      ...component.settings,
      credentials: { 'opencode-go': { api_key: true } },
      credential_health: { 'opencode-go': { api_key: 'healthy' } },
    });
    const root = fixture.nativeElement as HTMLElement;
    const input = root.querySelector('#settings-key-opencode-go_api_key') as HTMLInputElement;
    const saveButton = input.parentElement!.querySelector('button') as HTMLButtonElement;
    expect(saveButton.textContent).toContain('Save key');
    expect(saveButton.disabled).toBeTrue();

    jasmine.clock().install();
    try {
      input.value = 'latest-key-value-12345';
      input.dispatchEvent(new Event('input'));
      input.dispatchEvent(new Event('change'));
      input.dispatchEvent(new Event('blur'));
      jasmine.clock().tick(5000);
    } finally {
      jasmine.clock().uninstall();
    }
    fixture.detectChanges();
    expect(updateChatSettingsMock).not.toHaveBeenCalled();
    expect(component.opencodeGoKey).toBe('latest-key-value-12345');
    expect(saveButton.disabled).toBeFalse();

    saveButton.click();
    await fixture.whenStable();
    await new Promise<void>((resolve) => window.setTimeout(resolve, 0));

    expect(updateChatSettingsMock).toHaveBeenCalledTimes(1);
    expect(updateChatSettingsMock.calls.mostRecent().args[0].credentials).toEqual({
      'opencode-go': { api_key: 'latest-key-value-12345' },
    });
    expect(component.opencodeGoKey).toBe('');
    expect(component.statusText).toContain('saved');
  });

  it('keeps a credential draft visible and reports when saving the key fails', async () => {
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const component = fixture.componentInstance;
    updateChatSettingsMock.and.rejectWith(new Error('write failed'));

    component.onCloudCredentialInput('opencode-go', 'pending-key-value-12345');
    component.commitCloudCredential('opencode-go');
    await fixture.whenStable();
    await new Promise<void>((resolve) => window.setTimeout(resolve, 0));

    expect(component.opencodeGoKey).toBe('pending-key-value-12345');
    expect(component.settings.credentials['opencode-go']).toBeUndefined();
    expect(component.statusText).toContain('Could not save the OpenCode Go key');
  });

  it('keeps blank key drafts unchanged and persists a direct clear action', async () => {
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const component = fixture.componentInstance;
    const configured = {
      ...component.settings,
      credentials: { 'opencode-go': { api_key: true } },
      credential_health: { 'opencode-go': { api_key: 'healthy' } },
    };
    component.settings = configured;
    component.opencodeGoKey = '  ';
    const updateCallsBeforeBlankSave = updateChatSettingsMock.calls.count();

    await component.saveCloudProvider('opencode-go');

    expect(updateChatSettingsMock.calls.count()).toBe(updateCallsBeforeBlankSave);
    expect(component.keyValidationErrors['opencode-go']).toBeUndefined();
    expect(component.isCloudCredentialConfigured('opencode-go')).toBeTrue();

    updateChatSettingsMock.and.resolveTo({
      ...configured,
      credentials: {},
      credential_health: {},
    });
    await component.clearCloudProvider('opencode-go');

    const clearPayload = updateChatSettingsMock.calls.mostRecent().args[0];
    expect(clearPayload.credentials).toEqual({ 'opencode-go': { api_key: '' } });
    expect(component.settings.credentials['opencode-go']).toBeUndefined();
  });

  it('saveOllamaSettings sends a sanitized update payload', async () => {
    fetchChatSettingsMock.and.resolveTo({
      active_provider_mode: 'local',
      agent_model_provider: 'ollama',
      agent_model_name: 'llama3.2',
      ollama_url: 'http://127.0.0.1:11434',
      openai_base_url: null,
      google_base_url: null,
      deepseek_base_url: null,
      credentials: { openai: { api_key: true }, google: { api_key: true } },
      credential_health: { openai: { api_key: 'unreadable' }, google: { api_key: 'healthy' } },
    });
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();

    fixture.componentInstance.ollamaUrlDraft = 'http://localhost:11435';
    await fixture.componentInstance.saveOllamaSettings();

    const payload = updateChatSettingsMock.calls.mostRecent().args[0];
    expect(payload.ollama_url).toBe('http://localhost:11435');
    expect(payload.credentials).toEqual({});
    expect(payload.credential_health).toBeUndefined();
  });

  it('autosaves Ollama URL edits without waiting for blur', async () => {
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const component = fixture.componentInstance;
    updateChatSettingsMock.and.resolveTo({ ...component.settings, ollama_url: 'http://localhost:11435' });

    jasmine.clock().install();
    try {
      component.onOllamaUrlDraftChanged('http://localhost:11435');
      jasmine.clock().tick(399);
      expect(updateChatSettingsMock).not.toHaveBeenCalled();
      jasmine.clock().tick(1);
    } finally {
      jasmine.clock().uninstall();
    }
    await fixture.whenStable();
    await new Promise<void>((resolve) => window.setTimeout(resolve, 0));

    expect(updateChatSettingsMock).toHaveBeenCalledTimes(1);
    expect(updateChatSettingsMock.calls.mostRecent().args[0]).toEqual({
      ollama_url: 'http://localhost:11435',
      credentials: {},
    });
  });

  it('keeps database configuration draft-only until the explicit switch action', async () => {
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const component = fixture.componentInstance;
    component.activeSection = 'database';
    component.databaseSettingsDraft.database_path = 'C:\\aegis-test\\target.db';
    component.onDatabaseSettingsDraftChanged();
    fixture.detectChanges();

    const buttons = Array.from(fixture.nativeElement.querySelectorAll('button')) as HTMLButtonElement[];
    buttons.find((button) => button.textContent?.includes('Test connection'))?.click();
    await fixture.whenStable();
    expect(testDatabaseConnectionMock).toHaveBeenCalledTimes(1);
    expect(updateDatabaseSettingsMock).not.toHaveBeenCalled();
    expect(component.databaseSettings?.database_path).toBe('C:\\aegis-test\\active.db');

    buttons.find((button) => button.textContent?.includes('Apply and switch'))?.click();
    await fixture.whenStable();
    expect(updateDatabaseSettingsMock).toHaveBeenCalledTimes(1);
    expect(updateDatabaseSettingsMock.calls.mostRecent().args[0].database_path).toBe('C:\\aegis-test\\target.db');
    expect(component.databaseSettings?.database_path).toBe('C:\\aegis-test\\active.db');
    expect(component.databaseSettingsError).toContain('Could not switch the active database');
  });

  it('reserves Save, Apply, and Cancel actions for the database category', async () => {
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const ordinarySections = [
      'models',
      'model-providers',
      'geospatial-access',
      'application',
      'map-search',
      'data-sources',
      'agent-runtime',
    ] as const;
    for (const section of ordinarySections) {
      fixture.componentInstance.activeSection = section;
      fixture.detectChanges();
      const labels = Array.from(fixture.nativeElement.querySelectorAll('button') as NodeListOf<HTMLButtonElement>)
        .map((button) => button.textContent?.trim() ?? '');
      expect(labels.some((label) => label !== 'Save key' && /^(save|apply|cancel)\b/i.test(label))).withContext(section).toBeFalse();
    }
    fixture.componentInstance.activeSection = 'database';
    fixture.detectChanges();
    expect(fixture.nativeElement.textContent).toContain('Apply and switch');
  });

  it('autosaves only changed runtime settings after the debounce', async () => {
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const component = fixture.componentInstance;

    jasmine.clock().install();
    try {
      component.onRuntimeSettingChanged();
      jasmine.clock().tick(500);
      expect(updateRuntimeSettingsMock).not.toHaveBeenCalled();

      component.runtimeSettingsDraft.overpass.default_limit = 23;
      component.onRuntimeSettingChanged();
      component.onRuntimeSettingChanged();
      jasmine.clock().tick(500);
    } finally {
      jasmine.clock().uninstall();
    }
    await fixture.whenStable();

    expect(updateRuntimeSettingsMock).toHaveBeenCalledTimes(1);
    expect(updateRuntimeSettingsMock.calls.mostRecent().args[0]).toEqual({
      overpass: { default_limit: 23 },
    });
  });

  it('offers the available catalog basemaps as the default basemap', async () => {
    const basemap = (id: string, name: string, available: boolean): CapabilityDescriptor => ({
      id, name, kind: 'basemap', is_available: available,
      render: { status: available ? 'available' : 'unavailable' },
    } as CapabilityDescriptor);
    apiClient.fetchCatalog.and.resolveTo({
      capabilities: [], overlays: [], tools: [],
      basemaps: [basemap('osm_default', 'OpenStreetMap', true), basemap('osm_dark', 'Dark', true), basemap('keyed', 'Keyed', false)],
    });
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    fixture.componentInstance.setSettingsSection('map-search');
    fixture.detectChanges();
    await fixture.whenStable();

    const select = fixture.nativeElement.querySelector('#settings-panel-map-search select') as HTMLSelectElement;
    expect(Array.from(select.options).map((option) => option.value)).toEqual(['osm_default', 'osm_dark']);
    expect(select.value).toBe('osm_default');

    select.value = 'osm_dark';
    select.dispatchEvent(new Event('change'));
    await fixture.componentInstance.saveRuntimeSettings();
    expect(updateRuntimeSettingsMock.calls.mostRecent().args[0]).toEqual({ map: { default_basemap_id: 'osm_dark' } });
  });

  it('keeps the restart notice after a later hot-applied agent settings save', async () => {
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const component = fixture.componentInstance;
    const defaults = runtimeSettingsResponse();
    updateRuntimeSettingsMock.and.returnValues(
      Promise.resolve({
        ...defaults,
        gibs: { ...defaults.gibs, timeout: 45 },
        restart_required: true,
      }),
      Promise.resolve({
        ...defaults,
        gibs: { ...defaults.gibs, timeout: 45 },
        agent_execution: { ...defaults.agent_execution, max_iterations: 13 },
        restart_required: true,
      }),
      Promise.resolve({
        ...defaults,
        agent_execution: { ...defaults.agent_execution, max_iterations: 13 },
        restart_required: false,
      }),
    );

    component.runtimeSettingsDraft.gibs.timeout = 45;
    await component.saveRuntimeSettings();
    expect(component.runtimeRestartRequired).toBeTrue();

    component.runtimeSettingsDraft.agent_execution.max_iterations = 13;
    await component.saveRuntimeSettings();
    expect(component.runtimeRestartRequired).toBeTrue();

    component.runtimeSettingsDraft.gibs.timeout = defaults.gibs.timeout;
    await component.saveRuntimeSettings();
    expect(component.runtimeRestartRequired).toBeFalse();
  });

  it('keeps rapid runtime edits ordered and exposes failed writes beside the draft', async () => {
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const component = fixture.componentInstance;
    let resolveFirst: (value: RuntimeSettingsResponse) => void = () => undefined;
    updateRuntimeSettingsMock.and.callFake((patch) => {
      if (updateRuntimeSettingsMock.calls.count() === 1) {
        return new Promise<RuntimeSettingsResponse>((resolve) => { resolveFirst = resolve; });
      }
      const next = runtimeSettingsResponse();
      return Promise.resolve({ ...next, overpass: { ...next.overpass, ...patch.overpass } });
    });

    component.runtimeSettingsDraft.overpass.default_limit = 18;
    const firstWrite = component.saveRuntimeSettings();
    component.runtimeSettingsDraft.overpass.default_limit = 19;
    await component.saveRuntimeSettings();
    resolveFirst({ ...runtimeSettingsResponse(), overpass: { ...runtimeSettingsResponse().overpass, default_limit: 18 } });
    await firstWrite;
    await fixture.whenStable();

    expect(updateRuntimeSettingsMock.calls.count()).toBe(2);
    expect(updateRuntimeSettingsMock.calls.mostRecent().args[0]).toEqual({ overpass: { default_limit: 19 } });
    expect(component.runtimeSettings.overpass.default_limit).toBe(19);

    updateRuntimeSettingsMock.and.rejectWith(new Error('write failed'));
    component.runtimeSettingsDraft.overpass.default_limit = 20;
    await component.saveRuntimeSettings();
    expect(component.runtimeSettingsError).toContain('Could not save runtime settings');
    expect(component.runtimeSettingsDraft.overpass.default_limit).toBe(20);
    expect(component.runtimeSettings.overpass.default_limit).toBe(19);
  });

  it('shows backend runtime validation beside the rejected timezone and numeric field', async () => {
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const component = fixture.componentInstance;
    errors.toUserFacingError.and.callFake((error: unknown, fallback: string) => (
      error instanceof Error ? error.message : fallback
    ));

    component.activeSection = 'application';
    component.runtimeSettingsDraft.chat.application_timezone = 'Mars/Olympus_Mons';
    updateRuntimeSettingsMock.and.rejectWith(new Error(
      "Invalid application runtime settings: 1 validation error for AppSettings\nchat.application_timezone\n  Value error, Enter a valid IANA timezone such as Europe/Rome. [type=value_error, input_value='Mars/Olympus_Mons', input_type=str]",
    ));
    await component.saveRuntimeSettings();
    fixture.detectChanges();

    const timezoneInput = fixture.nativeElement.querySelector('#application-timezone') as HTMLInputElement;
    expect(timezoneInput.getAttribute('aria-invalid')).toBe('true');
    expect(timezoneInput.getAttribute('aria-describedby')).toBe('application-timezone-error');
    expect(fixture.nativeElement.querySelector('#application-timezone-error')?.textContent).toContain('Europe/Rome');

    component.activeSection = 'agent-runtime';
    component.runtimeSettingsDraft.chat.application_timezone = 'UTC';
    component.runtimeSettingsDraft.agent_execution.initial_run_seconds = 0;
    updateRuntimeSettingsMock.and.rejectWith(new Error(
      'Invalid application runtime settings: 1 validation error for AppSettings\nagent_execution.initial_run_seconds\n  Input should be greater than or equal to 1 [type=greater_than_equal, input_value=0, input_type=int]',
    ));
    await component.saveRuntimeSettings();
    fixture.detectChanges();

    const budgetInput = fixture.nativeElement.querySelector('#initial-run-seconds') as HTMLInputElement;
    expect(budgetInput.getAttribute('aria-invalid')).toBe('true');
    expect(budgetInput.getAttribute('aria-describedby')).toBe('initial-run-seconds-error');
    expect(fixture.nativeElement.querySelector('#initial-run-seconds-error')?.textContent).toContain('1 or greater');
  });

  it('reports unreadable credential health in model provider state', async () => {
    fetchChatSettingsMock.and.resolveTo({
      active_provider_mode: 'cloud',
      agent_model_provider: 'openai',
      agent_model_name: 'gpt-4.1-mini',
      ollama_url: 'http://127.0.0.1:11434',
      openai_base_url: null,
      google_base_url: null,
      deepseek_base_url: null,
      credentials: { openai: { api_key: true } },
      credential_health: { openai: { api_key: 'unreadable' } },
    });
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();

    expect(fixture.componentInstance.credentialHealthForTemplate('openai')).toBe('unreadable');
  });

  it('Ollama health success and degraded failure message formatting', async () => {
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const component = fixture.componentInstance;
    await component.checkOllamaConnection();
    expect(component.statusText).toContain('Ollama:');
    expect(fixture.nativeElement.textContent).toContain('Connection is healthy.');

    checkOllamaHealthMock.and.rejectWith(new Error('connection refused'));
    await component.checkOllamaConnection();
    expect(component.statusText).toContain('Unable to reach Ollama');
    expect(fixture.nativeElement.textContent).toContain('Unable to reach Ollama');
  });

  it('refresh library and pull model flows update status', async () => {
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const component = fixture.componentInstance;
    await component.refreshOllamaLibrary();
    expect(component.statusText).toContain('refreshed');
    await component.pullLocalModel({ id: 'llama3.2', name: 'llama3.2', description: '', provider: 'ollama', capabilities: [], metadata: {} });
    expect(component.statusText).toContain('Pulled');
  });

  it('prevents overlapping refresh requests', async () => {
    let releaseRefresh: (() => void) | undefined;
    refreshOllamaModelsMock.and.returnValue(new Promise((resolve) => {
      releaseRefresh = () => resolve({ status: 'ok' });
    }));
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const component = fixture.componentInstance;

    const firstRefresh = component.refreshOllamaLibrary();
    const secondRefresh = component.refreshOllamaLibrary();

    expect(refreshOllamaModelsMock).toHaveBeenCalledTimes(1);
    expect(component.isRefreshingOllama).toBeTrue();

    releaseRefresh?.();
    await Promise.all([firstRefresh, secondRefresh]);
    expect(component.isRefreshingOllama).toBeFalse();
  });

  it('re-enables refresh and renders the error when refresh fails', async () => {
    refreshOllamaModelsMock.and.rejectWith(new Error('Request timed out before completion.'));
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const component = fixture.componentInstance;

    await component.refreshOllamaLibrary();

    expect(component.isRefreshingOllama).toBeFalse();
    expect(fixture.nativeElement.textContent).not.toContain('Refreshing Ollama library');
  });

  it('reports an unavailable Ollama catalog when the refresh API returns HTTP success', async () => {
    refreshOllamaModelsMock.and.resolveTo({
      status: 'unavailable',
      message: 'Unable to reach the local Ollama server.',
    });
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();

    await fixture.componentInstance.refreshOllamaLibrary();

    expect(fixture.componentInstance.statusText).toContain('Unable to reach Ollama');
  });

  it('syncQueryState and persistence update URL and store', async () => {
    window.history.replaceState({}, '', '/settings');
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const component = fixture.componentInstance;
    component.setSearchText('gpt');
    await fixture.whenStable();
    expect(window.location.pathname).toBe('/settings');
    expect(window.location.search).toBe('?q=gpt');
    expect(store.updateSettingsPage).toHaveBeenCalled();
  });

  it('exposes an accessible label on the model search input', async () => {
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const input = fixture.nativeElement.querySelector('input.model-search-bar') as HTMLInputElement | null;
    expect(input).not.toBeNull();
    expect(input?.getAttribute('aria-label')).toBe('Search models');
  });

  it('gives credential fields unique label associations', async () => {
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    fixture.componentInstance.activeSection = 'model-providers';
    fixture.detectChanges();

    const inputs = Array.from(fixture.nativeElement.querySelectorAll('input[type="password"]')) as HTMLInputElement[];
    const ids = inputs.map((input) => input.id);
    expect(ids.length).toBeGreaterThan(0);
    expect(new Set(ids).size).toBe(ids.length);
    ids.forEach((id) => {
      expect(fixture.nativeElement.querySelector(`label[for="${id}"]`)).not.toBeNull();
    });
  });

  it('renders model cards through the extracted model card component host', async () => {
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelectorAll('article.model-row').length).toBeGreaterThan(0);
  });

  it('normalizes the Settings query and exposes all eight persistent sections', async () => {
    window.history.replaceState({}, '', '/settings?tab=unknown');
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    fixture.detectChanges();

    const sections = Array.from(fixture.nativeElement.querySelectorAll('.settings-sidebar__item')) as HTMLButtonElement[];
    expect(fixture.componentInstance.activeSection).toBe('models');
    expect(sections).toHaveSize(8);
    expect(sections[0].getAttribute('aria-current')).toBe('page');
    expect(fixture.nativeElement.querySelector('[role="tab"]')).toBeNull();
  });

  it('moves Settings sections with clicks and router history', async () => {
    window.history.replaceState({}, '', '/settings');
    const navigateSpy = spyOn(router, 'navigateByUrl').and.resolveTo(true);
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    const sections = Array.from(fixture.nativeElement.querySelectorAll('.settings-sidebar__item')) as HTMLButtonElement[];
    sections[1].click();
    fixture.detectChanges();
    expect(fixture.componentInstance.activeSection).toBe('model-providers');
    expect(navigateSpy).toHaveBeenCalledWith('/settings?tab=model-providers');

    sections[6].click();
    fixture.detectChanges();
    expect(fixture.componentInstance.activeSection).toBe('agent-runtime');
    expect(navigateSpy).toHaveBeenCalledWith('/settings?tab=agent-runtime');
  });

  it('restores the active Settings section when browser history changes the URL', async () => {
    window.history.replaceState({}, '', '/settings?tab=agent-runtime');
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    expect(fixture.componentInstance.activeSection).toBe('agent-runtime');

    window.history.pushState({}, '', '/settings?tab=data-sources');
    window.dispatchEvent(new PopStateEvent('popstate'));
    fixture.detectChanges();

    expect(fixture.componentInstance.activeSection).toBe('data-sources');
    const activeButton = fixture.nativeElement.querySelector(
      '.settings-sidebar__item[aria-current="page"]',
    ) as HTMLButtonElement | null;
    expect(activeButton?.textContent?.trim()).toBe('Data Sources');
    window.history.replaceState({}, '', '/');
  });

  it('renders manifest-driven geospatial access providers in the shared Settings page', async () => {
    fetchGeospatialProviderAccountSetupsMock.and.resolveTo({
      providers: [{
        providerId: 'tomtom',
        name: 'TomTom',
        requiresCredentials: true,
        authMode: 'api-key',
        docsUrl: 'https://developer.tomtom.com/',
        configured: false,
        instructions: ['Create a key in the provider portal.'],
        automation: {
          support: 'manual_only',
          signupUrl: 'https://developer.tomtom.com/',
          developerPortalUrl: 'https://developer.tomtom.com/',
          docsUrl: 'https://developer.tomtom.com/',
          requiredFields: [],
          userActionNotes: ['Paste the key back into AEGIS.'],
          safetyNotes: ['AEGIS never collects provider passwords.'],
          experimental: true,
          experimentalLabel: 'Manual setup guidance',
        },
        credentialStorageKey: 'tomtom',
        credentialLabel: 'api_key',
        keyFormatHint: 'TomTom API key',
        validationSupported: true,
      }],
    });
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    fixture.componentInstance.activeSection = 'geospatial-access';
    fixture.detectChanges();

    expect(fixture.nativeElement.textContent).toContain('TomTom');
    expect(fixture.nativeElement.textContent).toContain('Save key');
    expect(fixture.nativeElement.querySelector('input[type="password"]')).not.toBeNull();
  });

  it('keeps eight Settings destinations and collapses advanced Agent Runtime controls', async () => {
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    fixture.componentInstance.activeSection = 'agent-runtime';
    fixture.detectChanges();

    const destinations = Array.from(
      fixture.nativeElement.querySelectorAll('.settings-sidebar__item') as NodeListOf<HTMLButtonElement>,
    ).map((button) => button.textContent?.trim());
    expect(destinations).toEqual([
      'Models',
      'Model Providers',
      'Geospatial Access',
      'Application',
      'Map & Search',
      'Data Sources',
      'Agent Runtime',
      'Database',
    ]);

    const disclosures = Array.from(
      fixture.nativeElement.querySelectorAll('details.runtime-settings__disclosure') as NodeListOf<HTMLDetailsElement>,
    );
    expect(disclosures.map((item) => item.querySelector('summary')?.textContent?.trim())).toEqual([
      'Timeouts and retries',
      'Advanced limits',
      'Vision inspection',
    ]);
    expect(disclosures.every((item) => !item.open)).toBeTrue();
    expect(fixture.nativeElement.textContent).toContain('Execution budgets');
    expect(fixture.nativeElement.textContent).toContain('Failure recovery');
  });

  it('navigateBack preserves state before routing', async () => {
    const navigateSpy = spyOn(router, 'navigateByUrl').and.resolveTo(true);
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    fixture.componentInstance.navigateBack();
    expect(store.updateSettingsPage).toHaveBeenCalled();
    expect(navigateSpy).toHaveBeenCalledWith('/');
  });
  it('saves only changed execution fields and restores defaults in the draft', async () => {
    const fixture = TestBed.createComponent(SettingsPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    fixture.componentInstance.runtimeSettingsDraft.agent_execution.max_discovery_attempts = 5;
    await fixture.componentInstance.saveRuntimeSettings();
    expect(updateRuntimeSettingsMock).toHaveBeenCalledWith({agent_execution: {max_discovery_attempts: 5}});
    fixture.componentInstance.restoreAgentExecutionDefaults();
    expect(fixture.componentInstance.runtimeSettingsDraft.agent_execution.max_discovery_attempts).toBe(4);
  });
});
