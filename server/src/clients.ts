import { BodyError, boundedText } from './http';

const defaultHosted = ['chatgpt.com', 'chat.openai.com', 'claude.ai', 'claude.com'];
const maxName = 100;
const stripControls = (name: string) => name.replace(/[\p{Cc}\p{Cf}]/gu, '').trim();

export function displayName(name: string): string {
  return stripControls(name).slice(0, maxName) || 'Unnamed client';
}

function allowedHostSet(extra?: string): Set<string> {
  const set = new Set(defaultHosted);
  if (extra) {
    for (const raw of extra.split(',')) {
      const host = raw.trim().toLowerCase();
      if (host && /^[a-z0-9.-]+$/.test(host)) set.add(host);
    }
  }
  return set;
}

export function allowedRedirect(uri: unknown, extraHosts?: string): boolean {
  if (typeof uri !== 'string') return false;
  try {
    const url = new URL(uri);
    if (url.username || url.password || url.hash) return false;
    const hosted = allowedHostSet(extraHosts);
    if (url.protocol === 'https:' && !url.port && hosted.has(url.hostname)) return true;
    return url.protocol === 'http:' && (
      url.hostname === 'localhost' || url.hostname === '127.0.0.1' ||
      url.hostname === '[::1]' || url.hostname === '::1'
    );
  } catch {
    return false;
  }
}

// Cap registration metadata before passing it to the OAuth provider.
export async function registrationRequest(request: Request, extraHosts?: string): Promise<Request | Response> {
  const invalid = (description: string, status = 400) =>
    Response.json({ error: 'invalid_client_metadata', error_description: description }, { status });
  let parsed: unknown;
  try {
    parsed = JSON.parse(await boundedText(request, 16_384));
  } catch (e) {
    return e instanceof BodyError ? invalid(e.message, e.status) : invalid('Expected JSON metadata');
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return invalid('Expected a metadata object');
  const metadata = parsed as Record<string, unknown>;
  const redirects = metadata.redirect_uris;
  if (!Array.isArray(redirects) || !redirects.length || redirects.length > 4 ||
      !redirects.every(u => allowedRedirect(u, extraHosts))) {
    return invalid('Expected one to four allowed redirect URIs');
  }
  for (const key of Object.keys(metadata)) {
    if (key !== 'client_name' && !key.startsWith('client_name#')) continue;
    if (typeof metadata[key] !== 'string') return invalid('Expected a client name');
    const name = stripControls(metadata[key]);
    if (name.length > maxName) return invalid('Client name is too long');
    metadata[key] = name;
  }
  const headers = new Headers(request.headers);
  headers.delete('Content-Length');
  return new Request(request.url, { method: 'POST', headers, body: JSON.stringify(metadata) });
}
