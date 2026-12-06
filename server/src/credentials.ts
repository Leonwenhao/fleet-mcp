import { createHash, timingSafeEqual } from 'node:crypto';
import { Buffer } from 'node:buffer';
import type { FleetConfig } from './config';
import { isPrincipal } from './snapshot';

export const REVOKED_PREFIX = 'revoked:';

// Fixed-length digests, including for unequal-length inputs. Never log either input.
export function secretMatches(actual: string | null, secret: string | undefined): boolean {
  if (!secret || actual === null) return false;
  return timingSafeEqual(
    createHash('sha256').update(actual).digest(),
    createHash('sha256').update(secret).digest(),
  );
}

export function bearerMatches(actual: string | null, secret: string): boolean {
  return !!actual?.startsWith('Bearer ') && secretMatches(actual.slice(7), secret);
}

// Group IPv6 clients by their /64 prefix so address rotation within one allocation shares a bucket.
export function normalizeIp(ip: string): string {
  const trimmed = ip.trim().toLowerCase().split('%')[0];
  if (!trimmed.includes(':')) return trimmed;
  const [head = '', tail = ''] = trimmed.split('::');
  const headParts = head ? head.split(':').filter(Boolean) : [];
  const tailParts = tail ? tail.split(':').filter(Boolean) : [];
  const missing = trimmed.includes('::') ? Math.max(0, 8 - headParts.length - tailParts.length) : 0;
  const full = [...headParts, ...Array<string>(missing).fill('0'), ...tailParts];
  if (full.length !== 8 || full.some(p => !/^[0-9a-f]{1,4}$/.test(p))) return trimmed;
  return full.slice(0, 4).map(p => p.padStart(4, '0')).join(':') + '::/64';
}

export function checkCode(code: string, mapping: string, config: FleetConfig): string | null {
  const digest = createHash('sha256').update(code).digest();
  const codes: unknown = JSON.parse(mapping);
  if (!codes || typeof codes !== 'object' || Array.isArray(codes)) throw Error('Invalid ACCESS_CODES configuration');
  let result: string | null = null;
  for (const [hex, principal] of Object.entries(codes)) {
    if (!/^[0-9a-f]{64}$/.test(hex) || !isPrincipal(principal, config)) throw Error('Invalid ACCESS_CODES configuration');
    if (timingSafeEqual(digest, Buffer.from(hex, 'hex'))) result = principal;
  }
  return code ? result : null;
}

const active = new Set<string>();
const windowSeconds = 15 * 60;

export async function checkAttempt(
  kv: Pick<KVNamespace, 'get' | 'put'>,
  ip: string,
  code: string,
  mapping: string,
  config: FleetConfig,
  now = Date.now(),
): Promise<string | null> {
  const bucket = normalizeIp(ip);
  const key = `fleet:login:${createHash('sha256').update(bucket).digest('hex')}`;
  if (active.has(key)) return null;
  active.add(key);
  try {
    const failures = (await kv.get<number[]>(key, 'json') ?? []).filter(at => at > now - windowSeconds * 1000);
    if (failures.length >= 5) return null;
    const principal = checkCode(code, mapping, config);
    if (!principal) {
      failures.push(now);
      await kv.put(key, JSON.stringify(failures), { expirationTtl: windowSeconds });
    }
    return principal;
  } finally {
    active.delete(key);
  }
}

export async function isTokenRevoked(
  kv: Pick<KVNamespace, 'get'>,
  principal: string,
  issuedAt: unknown,
): Promise<boolean> {
  const raw = await kv.get(REVOKED_PREFIX + principal);
  if (!raw) return false;
  const cutoff = Number(raw);
  if (!Number.isFinite(cutoff)) return true;
  return typeof issuedAt !== 'number' || issuedAt <= cutoff;
}
