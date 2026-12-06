import { createHash, randomBytes } from 'node:crypto';
import { expect, it } from 'vitest';
import { defaultConfig, type FleetConfig } from '../src/config';
import { bearerMatches, checkAttempt, checkCode, isTokenRevoked, normalizeIp } from '../src/credentials';

const teamConfig: FleetConfig = {
  ...defaultConfig,
  principals: {
    owner: { projects: ['web-app', 'mobile'] },
    guest: { projects: ['web-app'] },
  },
};

it('binds exact codes to configured principals and fails closed on invalid config', () => {
  const ownerCode = randomBytes(32).toString('hex');
  const guestCode = randomBytes(32).toString('hex');
  const hash = (s: string) => createHash('sha256').update(s).digest('hex');
  const mapping = JSON.stringify({ [hash(ownerCode)]: 'owner', [hash(guestCode)]: 'guest' });
  expect(checkCode(ownerCode, mapping, teamConfig)).toBe('owner');
  expect(checkCode(guestCode, mapping, teamConfig)).toBe('guest');
  expect(checkCode(ownerCode + ' ', mapping, teamConfig)).toBeNull();
  expect(() => checkCode(ownerCode, JSON.stringify({ [hash(ownerCode)]: 'unknown' }), teamConfig)).toThrow();
  expect(bearerMatches(null, '')).toBe(false);
  expect(bearerMatches(`Bearer ${ownerCode}`, guestCode)).toBe(false);
  expect(bearerMatches(`Bearer ${ownerCode}`, ownerCode)).toBe(true);
});

it('buckets IPv6 addresses by /64 and blocks a 6th attempt in the same /64', async () => {
  expect(normalizeIp('2001:db8:1:2::1')).toBe('2001:0db8:0001:0002::/64');
  expect(normalizeIp('2001:db8:1:2::ffff')).toBe('2001:0db8:0001:0002::/64');
  expect(normalizeIp('192.0.2.1')).toBe('192.0.2.1');
  const values = new Map<string, string>();
  const kv = {
    get: async (k: string) => JSON.parse(values.get(k) ?? 'null'),
    put: async (k: string, v: string) => { values.set(k, v); },
  } as Pick<KVNamespace, 'get' | 'put'>;
  const code = randomBytes(32).toString('hex');
  const mapping = JSON.stringify({ [createHash('sha256').update(code).digest('hex')]: 'owner' });
  for (let i = 0; i < 5; i++) {
    expect(await checkAttempt(kv, `2001:db8:1:2::${i + 1}`, '', mapping, teamConfig, i * 1000)).toBeNull();
  }
  // Same /64, different host address: still blocked!
  expect(await checkAttempt(kv, '2001:db8:1:2::99', code, mapping, teamConfig, 5000)).toBeNull();
  // Different /64: succeeds
  expect(await checkAttempt(kv, '2001:db8:1:3::1', code, mapping, teamConfig, 5000)).toBe('owner');
});

it('revokes tokens issued at or before the revoked cutoff', async () => {
  const values = new Map<string, string>();
  const kv = { get: async (k: string) => values.get(k) ?? null } as Pick<KVNamespace, 'get'>;
  expect(await isTokenRevoked(kv, 'guest', 1000)).toBe(false);
  values.set('revoked:guest', '2000');
  expect(await isTokenRevoked(kv, 'guest', 1000)).toBe(true);
  expect(await isTokenRevoked(kv, 'guest', 2000)).toBe(true);
  expect(await isTokenRevoked(kv, 'guest', undefined)).toBe(true);
  expect(await isTokenRevoked(kv, 'guest', 2001)).toBe(false);
});
