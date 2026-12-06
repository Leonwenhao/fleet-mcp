import { OAuthProvider, insufficientScope, type OAuthResourceContext } from '@cloudflare/workers-oauth-provider';
import { health, publish, publishConfig, revoke } from './admin';
import { authorize } from './authorize';
import { registrationRequest } from './clients';
import { loadConfig } from './config';
import { isTokenRevoked, normalizeIp } from './credentials';
import type { Env } from './env';
import { mcp } from './mcp';
import { isPrincipal } from './snapshot';

function provider(origin: string, pendingRegistration = false) {
  return new OAuthProvider<Env>({
    apiRoute: '/mcp',
    authorizeEndpoint: '/authorize',
    tokenEndpoint: '/oauth/token',
    clientRegistrationEndpoint: '/oauth/register',
    scopesSupported: ['mcp:read', 'offline_access'],
    requiredScopes: ['mcp:read'],
    resourceMetadata: { resource: `${origin}/mcp`, authorization_servers: [origin], resource_name: 'fleet-mcp' },
    clientIdMetadataDocumentEnabled: true,
    ...(pendingRegistration ? { clientRegistrationTTL: 1800 } : {}),
    apiHandler: {
      async fetch(req, env, ctx) {
        if (new URL(req.url).pathname !== '/mcp') return new Response(null, { status: 404 });
        const session = ctx as OAuthResourceContext<{ principal?: unknown; issuedAt?: unknown }>;
        if (!session.auth.scope.includes('mcp:read')) return insufficientScope(session.auth, ['mcp:read']);
        const config = await loadConfig(env);
        if (!isPrincipal(session.props?.principal, config)) return new Response(null, { status: 403 });
        if (await isTokenRevoked(env.FLEET_KV, session.props.principal, session.props.issuedAt)) {
          return Response.json({ error: 'invalid_token', error_description: 'Token has been revoked' }, { status: 401 });
        }
        return mcp(req, env, session.props.principal, config);
      },
    },
    defaultHandler: {
      async fetch(req, env) {
        switch (new URL(req.url).pathname) {
          case '/authorize': return authorize(req, env);
          case '/health': return health(req, env);
          case '/admin/config': return publishConfig(req, env);
          case '/admin/snapshot': return publish(req, env);
          case '/admin/revoke': return revoke(req, env);
          default: return new Response(null, { status: 404 });
        }
      },
    },
  });
}

let cached: { origin: string; oauth: OAuthProvider<Env>; registration: OAuthProvider<Env> } | undefined;
let warnedAboutLimiter = false;

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (url.origin !== env.PUBLIC_ORIGIN) return new Response(null, { status: 404 });
    const registering = request.method === 'POST' && url.pathname === '/oauth/register';
    if (registering || (request.method === 'GET' && url.pathname === '/authorize')) {
      if (env.OAUTH_RATE_LIMIT) {
        const ip = normalizeIp(request.headers.get('CF-Connecting-IP') || 'unknown');
        if (!(await env.OAUTH_RATE_LIMIT.limit({ key: `${url.pathname}:${ip}` })).success) {
          return Response.json(
            { error: 'temporarily_unavailable' },
            { status: 429, headers: { 'Retry-After': '60', 'Cache-Control': 'no-store' } },
          );
        }
      } else if (!warnedAboutLimiter) {
        warnedAboutLimiter = true;
        console.warn('OAUTH_RATE_LIMIT is missing; registration and consent starts are not rate limited.');
      }
    }
    if (cached?.origin !== url.origin) {
      cached = { origin: url.origin, oauth: provider(url.origin), registration: provider(url.origin, true) };
    }
    if (registering) {
      const checked = await registrationRequest(request, env.ALLOWED_REDIRECT_HOSTS);
      return checked instanceof Response ? checked : cached.registration.fetch(checked, env, ctx);
    }
    return cached.oauth.fetch(request, env, ctx);
  },
} satisfies ExportedHandler<Env>;
