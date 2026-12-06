import exampleConfig from '../../fleet.example.json';
import type { Env } from './env';

export interface ProjectConfig {
  title: string;
  repo_dir?: string;
  docs_base_url?: string;
}

export interface FleetConfig {
  name: string;
  cards_dir?: string;
  ask_sections: Record<string, string>;
  projects: Record<string, ProjectConfig>;
  principals: Record<string, { projects: string[] }>;
  limits: {
    max_doc_bytes: number;
    max_snapshot_bytes: number;
    stale_after_minutes: number;
    upload_heartbeat_minutes: number;
  };
}

export const CONFIG_KEY = 'config:policy';
export const defaultConfig: FleetConfig = exampleConfig as FleetConfig;

const obj = (v: unknown): v is Record<string, unknown> => v !== null && typeof v === 'object' && !Array.isArray(v);
const str = (v: unknown): v is string => typeof v === 'string' && v.trim().length > 0;
const posInt = (v: unknown): v is number => typeof v === 'number' && Number.isInteger(v) && v > 0;

export function validateConfig(raw: unknown): asserts raw is FleetConfig {
  if (!obj(raw)) throw Error('config must be an object');
  if (!str(raw.name)) throw Error('config missing name');
  if (!obj(raw.ask_sections) || !Object.keys(raw.ask_sections).length) throw Error('config missing ask_sections');
  for (const [k, v] of Object.entries(raw.ask_sections)) {
    if (!str(k) || !str(v)) throw Error('invalid ask_sections entry');
  }
  if (!obj(raw.projects) || !Object.keys(raw.projects).length) throw Error('config missing projects');
  const projectIds = new Set<string>();
  for (const [pid, proj] of Object.entries(raw.projects)) {
    if (!/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(pid) || !obj(proj) || !str(proj.title)) throw Error(`invalid project ${pid}`);
    if (proj.docs_base_url !== undefined && (!str(proj.docs_base_url) || !proj.docs_base_url.startsWith('https://'))) {
      throw Error(`invalid docs_base_url for ${pid}`);
    }
    projectIds.add(pid);
  }
  if (!obj(raw.principals) || !Object.keys(raw.principals).length) throw Error('config missing principals');
  for (const [name, pol] of Object.entries(raw.principals)) {
    if (!str(name) || !obj(pol) || !Array.isArray(pol.projects)) throw Error(`invalid principal ${name}`);
    for (const pid of pol.projects) {
      if (typeof pid !== 'string' || !projectIds.has(pid)) throw Error(`unknown project ${String(pid)} in principal ${name}`);
    }
  }
  if (!obj(raw.limits) || !posInt(raw.limits.max_doc_bytes) || !posInt(raw.limits.max_snapshot_bytes) ||
      !posInt(raw.limits.stale_after_minutes) || !posInt(raw.limits.upload_heartbeat_minutes)) {
    throw Error('invalid limits');
  }
}

export async function loadConfig(env: Pick<Env, 'FLEET_CONFIG' | 'FLEET_KV'>): Promise<FleetConfig> {
  if (env.FLEET_CONFIG) {
    const parsed: unknown = JSON.parse(env.FLEET_CONFIG);
    validateConfig(parsed);
    return parsed;
  }
  const stored = await env.FLEET_KV.get<unknown>(CONFIG_KEY, 'json');
  if (stored !== null) {
    validateConfig(stored);
    return stored;
  }
  return defaultConfig;
}
