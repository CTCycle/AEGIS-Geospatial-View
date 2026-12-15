
export type CloudCredentialProvider = 'openai' | 'google' | 'deepseek' | 'opencode' | 'opencode-go';
export type ModelProviderFilter = 'all' | 'ollama' | CloudCredentialProvider;
export type ApiKeyValidationErrors = Partial<Record<CloudCredentialProvider, string>>;
