import { Injectable } from '@angular/core';

import {
  checkOllamaHealth,
  createConversation,
  fetchCatalog,
  fetchChatModels,
  fetchConversationSnapshot,
  fetchConversations,
  fetchConversationRunTrace,
  fetchChatSettings,
  fetchRuntimeSettings,
  fetchGeospatialProviderAccountSetups,
  postChatAttachment,
  pullOllamaModel,
  refreshOllamaModels,
  updateChatSettings,
  updateRuntimeSettings,
  fetchDatabaseSettings,
  testDatabaseConnection,
  updateDatabaseSettings,
  type ChatAttachmentPayload,
} from './api';
import {
  CatalogResponse,
  ConversationCreateRequest,
  ConversationCreateResponse,
  ConversationSnapshotResponse,
  ConversationListResponse,
  RunTraceResponse,
  GenericObjectResponse,
  GeospatialProviderAccountSetupListResponse,
  ModelLibraryResponse,
  ModelSettingsResponse,
  ModelSettingsUpdateRequest,
  RuntimeSettingsResponse,
  RuntimeSettingsUpdateRequest,
  DatabaseSettingsRequest,
  DatabaseSettingsResponse,
  DatabaseConnectionTestResponse,
  OllamaHealthResponse,
} from './types';

@Injectable({ providedIn: 'root' })
export class ApiClientService {
  fetchCatalog(): Promise<CatalogResponse> {
    return fetchCatalog();
  }

  fetchGeospatialProviderAccountSetups(): Promise<GeospatialProviderAccountSetupListResponse> {
    return fetchGeospatialProviderAccountSetups();
  }

  createConversation(payload: ConversationCreateRequest): Promise<ConversationCreateResponse> {
    return createConversation(payload);
  }

  fetchConversationSnapshot(conversationId: string): Promise<ConversationSnapshotResponse> {
    return fetchConversationSnapshot(conversationId);
  }

  fetchConversations(
    params: { query?: string; limit?: number; cursor?: string } = {},
  ): Promise<ConversationListResponse> {
    return fetchConversations(params);
  }

  fetchConversationRunTrace(
    conversationId: string,
    runId: string,
    params: { limit?: number; cursor?: string } = {},
  ): Promise<RunTraceResponse> {
    return fetchConversationRunTrace(conversationId, runId, params);
  }

  uploadChatAttachment(payload: ChatAttachmentPayload): Promise<string> {
    return postChatAttachment(payload);
  }

  fetchChatModels(provider?: 'deepseek' | 'opencode' | 'opencode-go'): Promise<ModelLibraryResponse> {
    return fetchChatModels(provider);
  }

  fetchChatSettings(): Promise<ModelSettingsResponse> {
    return fetchChatSettings();
  }

  updateChatSettings(payload: ModelSettingsUpdateRequest): Promise<ModelSettingsResponse> {
    return updateChatSettings(payload);
  }

  fetchRuntimeSettings(): Promise<RuntimeSettingsResponse> {
    return fetchRuntimeSettings();
  }

  updateRuntimeSettings(payload: RuntimeSettingsUpdateRequest): Promise<RuntimeSettingsResponse> {
    return updateRuntimeSettings(payload);
  }

  fetchDatabaseSettings(): Promise<DatabaseSettingsResponse> {
    return fetchDatabaseSettings();
  }

  testDatabaseConnection(payload: DatabaseSettingsRequest): Promise<DatabaseConnectionTestResponse> {
    return testDatabaseConnection(payload);
  }

  updateDatabaseSettings(payload: DatabaseSettingsRequest): Promise<DatabaseSettingsResponse> {
    return updateDatabaseSettings(payload);
  }

  refreshOllamaModels(): Promise<GenericObjectResponse> {
    return refreshOllamaModels();
  }

  pullOllamaModel(model: string): Promise<GenericObjectResponse> {
    return pullOllamaModel(model);
  }

  checkOllamaHealth(): Promise<OllamaHealthResponse> {
    return checkOllamaHealth();
  }
}
