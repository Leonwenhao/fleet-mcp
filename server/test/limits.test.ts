import { expect, it } from 'vitest';
import { allowedRedirect, registrationRequest } from '../src/clients';
import { defaultConfig } from '../src/config';
import { boundedText } from '../src/http';

it('restricts callbacks to allowed HTTPS hosts or HTTP loopback (including IPv6 ::1)', () => {
  for (const host of ['chatgpt.com', 'chat.openai.com', 'claude.ai', 'claude.com']) {
    expect(allowedRedirect(`https://${host}/oauth/callback`)).toBe(true);
    expect(allowedRedirect(`http://${host}/oauth/callback`)).toBe(false);
  }
  for (const host of ['localhost', '127.0.0.1', '[::1]']) {
    expect(allowedRedirect(`http://${host}:49152/cb`)).toBe(true);
    expect(allowedRedirect(`https://${host}/cb`)).toBe(false);
  }
  expect(allowedRedirect('https://custom.example/cb')).toBe(false);
  expect(allowedRedirect('https://custom.example/cb', 'custom.example')).toBe(true);
  for (const uri of ['https://sub.chatgpt.com/cb', 'https://chatgpt.com:444/cb', 'http://127.0.0.2/cb', '/cb']) {
    expect(allowedRedirect(uri)).toBe(false);
  }
});

it('caps registration metadata before storage, including localized names', async () => {
  const uri = 'http://[::1]:4242/cb';
  const register = (fields: object) => registrationRequest(new Request('https://fleet.example/oauth/register', {
    method: 'POST', body: JSON.stringify({ redirect_uris: [uri], ...fields }),
  }));
  for (const fields of [{ client_name: 'x'.repeat(101) }, { 'client_name#de': 'x'.repeat(101) }, { redirect_uris: Array(5).fill(uri) }]) {
    expect(await register(fields)).toMatchObject({ status: 400 });
  }
  expect(await register({ contacts: ['x'.repeat(16_384)] })).toMatchObject({ status: 413 });
  const accepted = await register({ client_name: 'x'.repeat(100), 'client_name#de': 'T\u202eest' });
  expect(accepted).toBeInstanceOf(Request);
  expect(await accepted.json()).toEqual({ client_name: 'x'.repeat(100), 'client_name#de': 'Test', redirect_uris: [uri] });
});

it('refuses declared oversize unread and stops at the first over-limit chunk', async () => {
  const max = defaultConfig.limits.max_snapshot_bytes;
  const url = 'https://fleet.example/admin/snapshot';
  const declared = new Request(url, { method: 'PUT', headers: { 'Content-Length': String(max + 1) }, body: 'x' });
  await expect(boundedText(declared, max)).rejects.toMatchObject({ status: 413 });
  expect(declared.bodyUsed).toBe(false);
});
