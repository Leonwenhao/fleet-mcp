import { AuthorizationError, CimdFetchError, authorizationErrorRedirect, type ConsentDescription } from '@cloudflare/workers-oauth-provider';
import { loadConfig } from './config';
import { checkAttempt } from './credentials';
import { allowedRedirect, displayName } from './clients';
import type { Env } from './env';
import { BodyError, boundedText, fault } from './http';

const escape = (text: string) => text.replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);

function page(d: ConsentDescription, handle: string): string {
  return `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Authorize fleet-mcp access</title></head><body><main>
<h1>Allow ${escape(displayName(d.clientName))} to read your project cards?</h1>
<p>${d.clientDomain ? `Published by <strong>${escape(d.clientDomain)}</strong>.` : 'This app registered itself. Its name is not verified.'} Access will go to <strong>${escape(d.redirectHost)}</strong>.</p>
${d.redirectIsLoopback ? '<p>This sends access to an app on your computer. Continue only if you started this sign-in.</p>' : ''}
<p>The app can read the projects shared with you. It cannot modify them. Access can continue after you leave.</p><p>Scopes: ${d.scope.map(escape).join(', ')}.</p>
<form method="post" action="/authorize"><input type="hidden" name="handle" value="${escape(handle)}">
<label for="code">Personal access code</label> <input required type="password" id="code" name="code" autocomplete="current-password" maxlength="256">
<p><button type="submit" name="decision" value="allow">Allow read access</button> <button type="submit" name="decision" value="deny" formnovalidate>Deny</button></p></form></main></body></html>`;
}

export async function authorize(req: Request, env: Env): Promise<Response> {
  const oauth = env.OAUTH_PROVIDER;
  const extraHosts = env.ALLOWED_REDIRECT_HOSTS;
  try {
    if (req.method === 'GET') {
      if (!allowedRedirect(new URL(req.url).searchParams.get('redirect_uri'), extraHosts)) {
        return fault(400, 'invalid redirect URI');
      }
      const auth = await oauth.parseAuthRequest(req);
      if (!auth.codeChallenge || auth.codeChallengeMethod !== 'S256') {
        return new Response('S256 PKCE is required.', { status: 400 });
      }
      if (auth.scope.some(s => s !== 'mcp:read' && s !== 'offline_access')) {
        return Response.redirect(authorizationErrorRedirect(auth, 'invalid_scope'), 302);
      }
      auth.scope = [...new Set(['mcp:read', ...auth.scope])];
      const details = await oauth.describeConsent(auth);
      const consent = await oauth.beginConsent(auth);
      consent.headers.set('Content-Security-Policy', "default-src 'none'; frame-ancestors 'none'; base-uri 'none'");
      consent.headers.set('Content-Type', 'text/html; charset=utf-8');
      consent.headers.set('Referrer-Policy', 'same-origin');
      return new Response(page(details, consent.handle), { headers: consent.headers });
    }
    if (req.method !== 'POST') return new Response(null, { status: 405, headers: { Allow: 'GET, POST' } });
    const origin = req.headers.get('Origin');
    if (origin !== null && origin !== env.PUBLIC_ORIGIN) return fault(403, 'authorization failed');
    if (req.headers.get('Content-Type')?.split(';')[0].trim() !== 'application/x-www-form-urlencoded') {
      return fault(415, 'unsupported form');
    }
    const form = new URLSearchParams(await boundedText(req, 4096));
    const handle = form.get('handle') ?? '';
    if (form.get('decision') === 'deny') {
      const denied = await oauth.denyConsent(req, handle);
      if (!allowedRedirect(denied.request.redirectUri, extraHosts)) return fault(400, 'invalid redirect URI');
      return new Response(null, { status: 303, headers: denied.headers });
    }
    if (form.get('decision') !== 'allow') return fault(400, 'authorization failed');
    const approved = await oauth.approveConsent(req, handle);
    if (!allowedRedirect(approved.request.redirectUri, extraHosts)) return fault(400, 'invalid redirect URI');
    const ip = req.headers.get('CF-Connecting-IP');
    const config = await loadConfig(env);
    const principal = ip && await checkAttempt(env.OAUTH_KV, ip, form.get('code') ?? '', env.ACCESS_CODES, config);
    if (!principal) {
      return new Response('Authorization failed. Start sign-in again or try again later.', { status: 403, headers: approved.headers });
    }
    if (!URL.canParse(approved.request.clientId) && !await oauth.updateClient(approved.request.clientId, {})) {
      return fault(400, 'client registration expired; restart sign-in');
    }
    const { redirectTo } = await oauth.completeAuthorization({
      request: approved.request,
      userId: principal,
      metadata: {},
      scope: approved.request.scope,
      props: { principal, issuedAt: Date.now() },
    });
    approved.headers.set('Location', redirectTo);
    return new Response(null, { status: 303, headers: approved.headers });
  } catch (e) {
    if (e instanceof AuthorizationError && e.redirectTo) return Response.redirect(e.redirectTo, 302);
    if (e instanceof AuthorizationError || e instanceof CimdFetchError) return fault(400, 'invalid or expired authorization request');
    if (e instanceof BodyError) return fault(e.status, e.message);
    throw e;
  }
}
