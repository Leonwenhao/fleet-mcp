export class BodyError extends Error {
  constructor(readonly status: number, message: string) { super(message); }
}

// Content-Length is optional. Check actual bytes before decoding any over-limit chunk.
export async function boundedText(request: Request, max: number): Promise<string> {
  if (Number(request.headers.get('Content-Length')) > max) throw new BodyError(413, 'request too large');
  if (!request.body) throw new BodyError(400, 'missing body');
  const reader = request.body.getReader(), decoder = new TextDecoder('utf-8', { fatal: true });
  const parts: string[] = [];
  let bytes = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      bytes += value.byteLength;
      if (bytes > max) throw new BodyError(413, 'request too large');
      parts.push(decoder.decode(value, { stream: true }));
    }
    parts.push(decoder.decode());
    return parts.join('');
  } catch (e) {
    await reader.cancel().catch(() => {});
    throw e instanceof BodyError ? e : new BodyError(400, 'invalid UTF-8 body');
  } finally { reader.releaseLock(); }
}

export function fault(status: number, error: string): Response {
  return Response.json({ ok: false, error }, { status, headers: { 'Cache-Control': 'no-store' } });
}
