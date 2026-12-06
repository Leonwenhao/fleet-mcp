import { createHash, randomBytes } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { build } from 'esbuild';
import { Miniflare, convertV4MiniflareOptions } from 'miniflare';
import { expect, it } from 'vitest';
import fixture from './fixtures/snapshot.json';
import { defaultConfig } from '../src/config';

it('runs config upload, snapshot rotation, equal-ts no-op, OAuth PKCE, scoped MCP tools, refresh, and immediate revoke', async () => {
  const { compatibility_date, compatibility_flags, ratelimits: [limiter] } = JSON.parse(
    readFileSync(new URL('../wrangler.example.jsonc', import.meta.url), 'utf8'),
  );
  const origin = 'https://fleet.example';
  const redirect = 'https://chatgpt.com/callback';
  const token = randomBytes(32).toString('hex');
  const code = randomBytes(32).toString('hex');
  const bundle = await build({
    entryPoints: ['src/index.ts'],
    bundle: true,
    write: false,
    format: 'esm',
    platform: 'browser',
    target: 'es2022',
    external: ['node:*', 'cloudflare:*'],
  });
  const mf = new Miniflare(convertV4MiniflareOptions({
    modules: true,
    script: bundle.outputFiles[0].text,
    compatibilityDate: compatibility_date,
    compatibilityFlags: compatibility_flags,
    cf: false,
    host: '127.0.0.1',
    stripCfConnectingIp: false,
    ratelimits: { [limiter.name]: { namespace_id: limiter.namespace_id, simple: limiter.simple } },
    kvNamespaces: ['FLEET_KV', 'OAUTH_KV'],
    bindings: {
      PUBLIC_ORIGIN: origin,
      FLEET_SYNC_TOKEN: token,
      ACCESS_CODES: JSON.stringify({ [createHash('sha256').update(code).digest('hex')]: 'guest' }),
    },
  }));

  const request = (path: string, method = 'GET', headers: Record<string, string> = {}, body?: string) =>
    mf.dispatchFetch(origin + path, { method, headers, body, redirect: 'manual' });
  const json = { 'Content-Type': 'application/json' };
  const form = { 'Content-Type': 'application/x-www-form-urlencoded' };
  const authHeader = { Authorization: `Bearer ${token}` };

  try {
    // 1. Health before first snapshot
    const empty = await request('/health');
    expect(empty.status).toBe(503);
    expect(await empty.json()).toEqual({ ok: false, generated_at: null, age_minutes: null, stale: true });

    // 2. Upload runtime policy (adds guest principal restricted to web-app)
    const runtimeConfig = {
      ...defaultConfig,
      principals: {
        owner: { projects: ['web-app', 'mobile'] },
        guest: { projects: ['web-app'] },
      },
    };
    const cfgRes = await request('/admin/config', 'PUT', { ...json, ...authHeader }, JSON.stringify(runtimeConfig));
    expect(cfgRes.status).toBe(200);

    // 3. Snapshot upload, rotation, equal-ts no-op, and 409 rejection
    const at = (delta: number) => new Date(Date.now() + delta).toISOString().replace(/\.\d{3}Z$/, 'Z');
    const initial = { ...fixture, generated_at: at(-60_000) };
    const rawInitial = JSON.stringify(initial);
    expect((await request('/admin/snapshot', 'PUT', { ...json, ...authHeader }, rawInitial)).status).toBe(200);
    const next = { ...fixture, generated_at: at(0) };
    const rawNext = JSON.stringify(next);
    expect((await request('/admin/snapshot', 'PUT', { ...json, ...authHeader }, rawNext)).status).toBe(200);
    // Re-uploading the exact same timestamp is a no-op and preserves snapshot:previous = rawInitial
    const sameRes = await request('/admin/snapshot', 'PUT', { ...json, ...authHeader }, rawNext);
    expect(await sameRes.json()).toMatchObject({ ok: true, unchanged: true });
    const store = await mf.getKVNamespace('FLEET_KV');
    expect(await store.get('snapshot:previous')).toBe(rawInitial);
    // Older timestamp rejected with 409
    expect((await request('/admin/snapshot', 'PUT', { ...json, ...authHeader }, rawInitial)).status).toBe(409);
    // Health now 200 with stale: false
    expect(await (await request('/health')).json()).toMatchObject({ ok: true, stale: false });

    // 4. OAuth 2.1 DCR + PKCE + consent
    const reg = await request('/oauth/register', 'POST', { ...json, 'CF-Connecting-IP': '192.0.2.1' }, JSON.stringify({
      client_name: 'ChatGPT',
      redirect_uris: [redirect],
      grant_types: ['authorization_code', 'refresh_token'],
      response_types: ['code'],
      token_endpoint_auth_method: 'none',
    }));
    expect(reg.status).toBe(201);
    const { client_id } = await reg.json() as { client_id: string };
    const verifier = randomBytes(32).toString('base64url');
    const authQuery = new URLSearchParams({
      client_id,
      redirect_uri: redirect,
      response_type: 'code',
      resource: `${origin}/mcp`,
      state: 's1',
      scope: 'mcp:read offline_access',
      code_challenge_method: 'S256',
      code_challenge: createHash('sha256').update(verifier).digest('base64url'),
    });
    const consent = await request('/authorize?' + authQuery, 'GET', { 'CF-Connecting-IP': '192.0.2.1' });
    expect(consent.status).toBe(200);
    expect(consent.headers.get('Referrer-Policy')).toBe('same-origin');
    const html = await consent.text();
    const handle = /name="handle" value="([^"]+)"/.exec(html)![1];
    const cookie = consent.headers.get('Set-Cookie')!.split(';')[0];
    const granted = await request('/authorize', 'POST', { ...form, Cookie: cookie, 'CF-Connecting-IP': '192.0.2.1' },
      new URLSearchParams({ handle, decision: 'allow', code }).toString());
    expect(granted.status).toBe(303);
    const authCode = new URL(granted.headers.get('Location')!).searchParams.get('code')!;
    const tokRes = await request('/oauth/token', 'POST', form, new URLSearchParams({
      client_id,
      grant_type: 'authorization_code',
      code: authCode,
      code_verifier: verifier,
      redirect_uri: redirect,
      resource: `${origin}/mcp`,
    }).toString());
    const tokens = await tokRes.json() as { access_token: string; refresh_token: string };
    expect(tokens.access_token && tokens.refresh_token).toBeTruthy();

    // 5. Scoped MCP calls (guest cannot see mobile)
    const rpc = (method: string, params: unknown, access = tokens.access_token) =>
      request('/mcp', 'POST', { ...json, Accept: 'application/json, text/event-stream', Authorization: `Bearer ${access}` },
        JSON.stringify({ jsonrpc: '2.0', id: 1, method, params }));
    const list = await (await rpc('tools/list', {})).json() as { result: { tools: { name: string }[] } };
    expect(list.result.tools.map(t => t.name).sort()).toEqual(['changes_since', 'fetch', 'open_asks', 'overview', 'project', 'search']);
    const searchHidden = await (await rpc('tools/call', { name: 'search', arguments: { query: 'canary' } })).json();
    expect(searchHidden).toMatchObject({ result: { structuredContent: { results: [] } } });

    // 6. Immediate revocation via POST /admin/revoke cuts off BOTH active access token and refresh token
    const revRes = await request('/admin/revoke', 'POST', { ...json, ...authHeader }, JSON.stringify({ principal: 'guest' }));
    expect(revRes.status).toBe(200);
    expect((await rpc('tools/list', {})).status).toBe(401);
    const refreshAfter = await request('/oauth/token', 'POST', form, new URLSearchParams({
      grant_type: 'refresh_token',
      client_id,
      refresh_token: tokens.refresh_token,
    }).toString());
    expect(refreshAfter.status).toBe(400);
  } finally {
    await mf.dispose();
  }
}, 30_000);
