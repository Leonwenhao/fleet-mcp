import { McpServer } from '@modelcontextprotocol/sdk/server/mcp.js';
import { WebStandardStreamableHTTPServerTransport } from '@modelcontextprotocol/sdk/server/webStandardStreamableHttp.js';
import { CfWorkerJsonSchemaValidator } from '@modelcontextprotocol/sdk/validation/cfworker';
import type { CallToolResult } from '@modelcontextprotocol/sdk/types.js';
import { z } from 'zod';
import type { FleetConfig } from './config';
import type { Env } from './env';
import { CURRENT, notice, type Snapshot } from './snapshot';
import { runTool, type ToolName } from './tools';

const validator = new CfWorkerJsonSchemaValidator();
const annotations = { readOnlyHint: true, destructiveHint: false, openWorldHint: false };
const none = z.strictObject({});
const byId = z.strictObject({ id: z.string().min(1).max(2048) });
const byPerson = z.strictObject({ who: z.string().min(1).max(64).optional() });
const byQuery = z.strictObject({ query: z.string().max(512) });
const byTime = z.strictObject({ since: z.iso.datetime({ offset: true }) });

export async function mcp(request: Request, env: Env, principal: string, config: FleetConfig): Promise<Response> {
  const origin = request.headers.get('Origin');
  if (origin && origin !== env.PUBLIC_ORIGIN) return new Response(null, { status: 403 });
  if (request.method !== 'POST') return new Response(null, { status: 405, headers: { Allow: 'POST' } });
  const server = new McpServer(
    { name: config.name, version: '1.0.0' },
    { jsonSchemaValidator: validator, maxToolInputElements: 8 },
  );
  let loaded: Promise<Snapshot | null> | undefined;
  async function call(name: ToolName, args: Record<string, string | undefined>): Promise<CallToolResult> {
    const data = await (loaded ??= env.FLEET_KV.get<Snapshot>(CURRENT, 'json'));
    if (!data) {
      return {
        isError: true,
        _meta: { fleet: { generated_at: null, age_minutes: null, stale: true, notice } },
        content: [{ type: 'text', text: 'Snapshot unavailable.' }],
      };
    }
    return runTool(data, principal, config, name, args, env.PUBLIC_ORIGIN);
  }
  const askList = Object.keys(config.ask_sections).join(', ');
  server.registerTool('overview', { description: 'Summarize visible project status, card freshness, git drift, and open asks.', inputSchema: none, annotations }, () => call('overview', {}));
  server.registerTool('project', { description: 'Read one project card, git summary, lint warnings, and document list.', inputSchema: byId, annotations }, args => call('project', args));
  server.registerTool('open_asks', { description: `List open asks across projects (optional who: ${askList}).`, inputSchema: byPerson, annotations }, args => call('open_asks', args));
  server.registerTool('search', { description: 'Find project documents matching every query word.', inputSchema: byQuery, annotations }, args => call('search', args));
  server.registerTool('fetch', { description: 'Fetch a document, overview, or project by stable ID.', inputSchema: byId, annotations }, args => call('fetch', args));
  server.registerTool('changes_since', { description: 'List document changes and updated cards strictly after an ISO timestamp.', inputSchema: byTime, annotations }, args => call('changes_since', args));
  const transport = new WebStandardStreamableHTTPServerTransport({
    sessionIdGenerator: undefined,
    enableJsonResponse: true,
    maxRequestBodySize: 16 * 1024,
  });
  await server.connect(transport);
  try {
    return await transport.handleRequest(request);
  } finally {
    await server.close();
  }
}
