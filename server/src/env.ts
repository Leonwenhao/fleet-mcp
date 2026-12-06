import type { OAuthHelpers } from '@cloudflare/workers-oauth-provider';

export interface Env {
  OAUTH_KV: KVNamespace;
  OAUTH_RATE_LIMIT?: RateLimit;
  FLEET_KV: KVNamespace;
  ACCESS_CODES: string;
  FLEET_SYNC_TOKEN: string;
  PUBLIC_ORIGIN: string;
  FLEET_CONFIG?: string;
  ALLOWED_REDIRECT_HOSTS?: string;
  OAUTH_PROVIDER: OAuthHelpers;
}
