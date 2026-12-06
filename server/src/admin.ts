import { CONFIG_KEY, loadConfig, validateConfig } from './config';
import { bearerMatches, REVOKED_PREFIX } from './credentials';
import type { Env } from './env';
import { BodyError, boundedText, fault } from './http';
import { CURRENT, PREVIOUS, freshness, validateSnapshot, type Summary } from './snapshot';

export async function publishConfig(request: Request, env: Env): Promise<Response> {
  if (request.method !== 'PUT') return new Response(null, { status: 405, headers: { Allow: 'PUT' } });
  if (!bearerMatches(request.headers.get('Authorization'), env.FLEET_SYNC_TOKEN)) return fault(401, 'unauthorized');
  if (request.headers.get('Content-Type')?.split(';')[0].trim().toLowerCase() !== 'application/json') {
    return fault(415, 'expected application/json');
  }
  if (env.FLEET_CONFIG) return fault(409, 'config is pinned via FLEET_CONFIG environment variable');
  try {
    const text = await boundedText(request, 65_536);
    const parsed: unknown = JSON.parse(text);
    validateConfig(parsed);
    await env.FLEET_KV.put(CONFIG_KEY, JSON.stringify(parsed));
    return Response.json({
      ok: true,
      projects: Object.keys(parsed.projects).length,
      principals: Object.keys(parsed.principals).length,
    });
  } catch (e) {
    return fault(
      e instanceof BodyError ? e.status : 400,
      e instanceof SyntaxError ? 'invalid JSON' : e instanceof Error ? e.message : 'invalid config',
    );
  }
}

export async function publish(request: Request, env: Env): Promise<Response> {
  if (request.method !== 'PUT') return new Response(null, { status: 405, headers: { Allow: 'PUT' } });
  if (!bearerMatches(request.headers.get('Authorization'), env.FLEET_SYNC_TOKEN)) return fault(401, 'unauthorized');
  if (request.headers.get('Content-Type')?.split(';')[0].trim().toLowerCase() !== 'application/json') {
    return fault(415, 'expected application/json');
  }
  const config = await loadConfig(env);
  let text: string, summary: Summary;
  try {
    text = await boundedText(request, config.limits.max_snapshot_bytes);
    const incoming: unknown = JSON.parse(text);
    validateSnapshot(incoming, config);
    if (Date.parse(incoming.generated_at) > Date.now() + 5 * 60_000) {
      return fault(400, 'snapshot timestamp is too far in the future');
    }
    summary = { generated_at: incoming.generated_at, docs: incoming.docs.length };
  } catch (e) {
    return fault(
      e instanceof BodyError ? e.status : 400,
      e instanceof SyntaxError ? 'invalid JSON' : e instanceof Error ? e.message : 'invalid snapshot',
    );
  }
  const old = await env.FLEET_KV.getWithMetadata<Summary>(CURRENT, 'stream');
  if (old.value) {
    if (!old.metadata) {
      await old.value.cancel();
      return fault(503, 'snapshot metadata unavailable');
    }
    if (old.metadata.generated_at > summary.generated_at) {
      await old.value.cancel();
      return fault(409, 'older than current snapshot');
    }
    if (old.metadata.generated_at === summary.generated_at) {
      await old.value.cancel();
      return Response.json({ ok: true, ...summary, unchanged: true });
    }
    await env.FLEET_KV.put(PREVIOUS, old.value, { metadata: old.metadata });
  }
  await env.FLEET_KV.put(CURRENT, text, { metadata: summary });
  return Response.json({ ok: true, ...summary });
}

async function deletePrefix(kv: KVNamespace, prefix: string): Promise<number> {
  let deleted = 0;
  let cursor: string | undefined;
  for (;;) {
    const page = await kv.list({ prefix, cursor });
    for (const key of page.keys) {
      await kv.delete(key.name);
      deleted++;
    }
    if (page.list_complete) break;
    cursor = page.cursor;
  }
  return deleted;
}

export async function revoke(request: Request, env: Env): Promise<Response> {
  if (request.method !== 'POST') return new Response(null, { status: 405, headers: { Allow: 'POST' } });
  if (!bearerMatches(request.headers.get('Authorization'), env.FLEET_SYNC_TOKEN)) return fault(401, 'unauthorized');
  if (request.headers.get('Content-Type')?.split(';')[0].trim().toLowerCase() !== 'application/json') {
    return fault(415, 'expected application/json');
  }
  let principal: string;
  try {
    const body = JSON.parse(await boundedText(request, 4096)) as Record<string, unknown>;
    if (typeof body?.principal !== 'string' || !/^[A-Za-z0-9._-]+$/.test(body.principal)) {
      return fault(400, 'invalid principal');
    }
    principal = body.principal;
  } catch (e) {
    return fault(e instanceof BodyError ? e.status : 400, e instanceof SyntaxError ? 'invalid JSON' : 'invalid body');
  }
  const now = Date.now();
  await env.FLEET_KV.put(REVOKED_PREFIX + principal, String(now));
  const deleted =
    await deletePrefix(env.OAUTH_KV, `grant:${principal}:`) +
    await deletePrefix(env.OAUTH_KV, `token:${principal}:`);
  return Response.json({
    ok: true,
    principal,
    deleted,
    revoked_before: new Date(now).toISOString().replace(/\.\d{3}Z$/, 'Z'),
  });
}

export async function health(request: Request, env: Env): Promise<Response> {
  if (request.method !== 'GET') return new Response(null, { status: 405, headers: { Allow: 'GET' } });
  const config = await loadConfig(env);
  const old = await env.FLEET_KV.getWithMetadata<Summary>(CURRENT, 'stream');
  await old.value?.cancel();
  const meta = old.metadata;
  const fresh = meta ? freshness(meta.generated_at, config.limits.stale_after_minutes, Date.now()) : null;
  return Response.json(
    {
      ok: !!meta,
      generated_at: meta?.generated_at ?? null,
      age_minutes: fresh?.age_minutes ?? null,
      stale: fresh ? fresh.stale : true,
    },
    { status: meta ? 200 : 503, headers: { 'Cache-Control': 'no-store' } },
  );
}
