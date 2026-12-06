import { expect, it } from 'vitest';
import fixture from './fixtures/snapshot.json';
import { defaultConfig, type FleetConfig } from '../src/config';
import { parseSections } from '../src/sections';
import { freshness, validateSnapshot, type Snapshot } from '../src/snapshot';
import { runTool, type ToolName } from '../src/tools';

const teamConfig: FleetConfig = {
  ...defaultConfig,
  principals: {
    owner: { projects: ['web-app', 'mobile'] },
    guest: { projects: ['web-app'] },
  },
};

const snapshot = fixture as Snapshot;
const now = Date.parse(fixture.generated_at);
const origin = 'https://fleet.example';
const call = (name: ToolName, args: Record<string, string> = {}, principal = 'guest', data = snapshot) =>
  runTool(data, principal, teamConfig, name, args, origin, now);

it('never exposes a forbidden project through any tool or synthetic id', () => {
  const probes: [ToolName, Record<string, string>][] = [
    ['overview', {}],
    ['open_asks', {}],
    ['search', { query: 'canary' }],
    ['changes_since', { since: '2026-01-01T00:00:00Z' }],
    ['fetch', { id: 'overview' }],
    ['project', { id: 'mobile' }],
    ['fetch', { id: 'mobile' }],
    ['fetch', { id: 'mobile/STATE' }],
  ];
  for (const [name, args] of probes) {
    const result = call(name, args, 'guest');
    expect(JSON.stringify(result)).not.toMatch(/canary|mobile/i);
    if (args.id?.startsWith('mobile')) expect(result).toEqual(call(name, { id: 'absent' }, 'guest'));
  }
  expect(call('fetch', { id: 'mobile/STATE' }, 'owner').structuredContent?.text).toContain('Restricted canary');
});

it('parses unordered bullets, ordered lists, indented lists, nested lines, and CommonMark fences', () => {
  const md = [
    '##  Open asks ',
    '  - Indented ask',
    '    with detail',
    '  - Second ask',
    '## Next',
    '1. First step',
    '2) Second step',
    '  ~~~~',
    '  ~~~',
    '## Fake',
    '  ~~~~',
    '## Status',
    '- Real status',
  ].join('\n');
  const parsed = parseSections(md);
  expect(parsed.get('Open asks')).toEqual(['Indented ask\n    with detail', 'Second ask']);
  expect(parsed.get('Next')).toEqual(['First step', 'Second step']);
  expect(parsed.has('Fake')).toBe(false);
  expect(parsed.get('Status')).toEqual(['Real status']);
});

it('surfaces git drift, card age, and lint_errors in overview and project', () => {
  const withWarn = structuredClone(snapshot);
  withWarn.projects[0].lint_errors = ['cards/web-app/docs/bad.md:1: secret: looks like a token'];
  const ov = (call('overview', {}, 'guest', withWarn).content[0] as { text: string }).text;
  expect(ov).toContain('30m ago');
  expect(ov).toContain('Git ahead of card: branch main, commit 2026-12-06T11:50:00Z ("Ship OAuth revocation"), 2 uncommitted');
  expect(ov).toContain('Lint warnings (1):');
  expect(ov).toContain('Approve launch date');
  const proj = (call('project', { id: 'web-app' }, 'guest', withWarn).content[0] as { text: string }).text;
  expect(proj).toContain('## Lint warnings');
});

it('returns ChatGPT-compatible search and fetch JSON shapes with fallback URLs', () => {
  const found = call('search', { query: 'launch demo' }, 'guest');
  expect(found.structuredContent).toEqual({
    results: [
      { id: 'web-app/docs/launch-notes', title: 'Launch demo notes', url: 'https://github.com/example/cards/blob/main/web-app/docs/launch-notes.md' },
    ],
  });
  const fetched = call('fetch', { id: 'web-app/STATE' }, 'guest');
  expect(fetched.structuredContent).toMatchObject({
    id: 'web-app/STATE',
    url: `${origin}/mcp#web-app/STATE`,
    metadata: { project: 'web-app', kind: 'state', stale: false },
  });
});

it('validates snapshots and checks exact staleness threshold', () => {
  expect(() => validateSnapshot(snapshot, teamConfig)).not.toThrow();
  const limit = teamConfig.limits.stale_after_minutes * 60_000;
  expect(freshness(snapshot.generated_at, teamConfig.limits.stale_after_minutes, now + limit).stale).toBe(false);
  expect(freshness(snapshot.generated_at, teamConfig.limits.stale_after_minutes, now + limit + 1).stale).toBe(true);
});
