import { afterEach, describe, expect, it, vi } from 'vitest';
import worker, { InferenceContainer } from './index';

const { containerFetch } = vi.hoisted(() => ({
  containerFetch: vi.fn(
    async (_request: Request, _port: number) => new Response(),
  ),
}));
vi.mock('@cloudflare/containers', () => ({
  Container: class {
    constructor(
      _state: unknown,
      readonly env: unknown,
    ) {}

    containerFetch = containerFetch;
  },
}));

const token = 'a-fake-inference-token-at-least-32-chars';
const auth = `Bearer ${token}`;

function setup() {
  const fetch = vi.fn(async (_request: Request) => new Response());
  const getState = vi.fn(async () => ({
    status: 'stopped',
    exitCode: 123,
    lastChange: 456,
  }));
  const getByName = vi.fn((_name: string) => ({ fetch, getState }));
  const env = { EDGE_INFER_TOKEN: token, INFER: { getByName } };
  return { env, fetch, getState, getByName };
}

function request(path: string, authorization?: string, init?: RequestInit) {
  const headers = new Headers(init?.headers);
  if (authorization !== undefined) headers.set('authorization', authorization);
  return new Request(`https://infer.example${path}`, { ...init, headers });
}

afterEach(() => vi.useRealTimers());

describe('edge inference Worker', () => {
  it.each([
    undefined,
    token,
    'Bearer wrong',
    `${auth}x`,
    `Bearer x${token.slice(1)}`,
  ])(
    'rejects invalid authorization (%s) before looking up the container',
    async (credentials) => {
      const { env, getByName } = setup();
      const response = await worker.fetch(
        request('/v1/segment', credentials),
        env,
      );
      expect(response.status).toBe(401);
      expect(response.headers.get('WWW-Authenticate')).toBe('Bearer');
      expect(getByName).not.toHaveBeenCalled();
    },
  );

  it('fails closed for a missing or too-short secret', async () => {
    const { env, getByName } = setup();
    for (const secret of [undefined, 'short']) {
      const response = await worker.fetch(
        request('/v2/capabilities', 'Bearer short'),
        {
          ...env,
          EDGE_INFER_TOKEN: secret,
        },
      );
      expect(response.status).toBe(503);
    }
    expect(getByName).not.toHaveBeenCalled();
  });

  it.each(['/v1/segment', '/v2/capabilities'])(
    'routes authenticated %s to the same named instance',
    async (path) => {
      const { env, fetch, getState, getByName } = setup();
      expect((await worker.fetch(request(path, auth), env)).status).toBe(200);
      expect(getByName).toHaveBeenCalledExactlyOnceWith('primary');
      expect(fetch.mock.calls[0]?.[0].url).toBe(`https://infer.example${path}`);
      expect(getState).not.toHaveBeenCalled();
    },
  );

  it.each([
    '/',
    '/v1',
    '/v3/segment',
    '/v21/capabilities',
    '/healthz/internal',
  ])('returns 404 outside the routes (%s)', async (path) => {
    const { env, getByName } = setup();
    expect((await worker.fetch(request(path, auth), env)).status).toBe(404);
    expect(getByName).not.toHaveBeenCalled();
  });

  it('returns only state for an authorized caller without warming the container', async () => {
    const { env, fetch, getState } = setup();
    const response = await worker.fetch(request('/healthz?deep=1', auth), env);
    expect(response.status).toBe(200);
    expect(response.headers.get('Cache-Control')).toBe('no-store');
    expect(await response.json()).toEqual({ state: 'stopped' });
    expect(getState).toHaveBeenCalledOnce();
    expect(fetch).not.toHaveBeenCalled();
  });

  it('rejects missing or invalid credentials and disallowed methods on /healthz', async () => {
    const { env, getByName } = setup();
    for (const method of ['GET', 'HEAD', 'POST']) {
      const response = await worker.fetch(
        request('/healthz', undefined, { method }),
        env,
      );
      expect(response.status).toBe(401);
      expect(response.headers.get('WWW-Authenticate')).toBe('Bearer');
    }
    expect(
      (await worker.fetch(request('/healthz', 'Bearer wrong'), env)).status,
    ).toBe(401);
    expect(
      (await worker.fetch(request('/healthz', auth, { method: 'POST' }), env))
        .status,
    ).toBe(405);
    expect(getByName).not.toHaveBeenCalled();
  });

  it('proxies binary bytes, method, query, and headers in both directions', async () => {
    const { env, fetch } = setup();
    const bytes = Uint8Array.of(0, 255, 128, 10, 0, 42);
    const upstream = new Response(bytes, {
      status: 422,
      headers: {
        'content-type': 'application/octet-stream',
        'x-model': 'test',
      },
    });
    const container = new InferenceContainer(
      {} as ConstructorParameters<typeof InferenceContainer>[0],
      env,
    );
    fetch.mockImplementation((input) => container.fetch(input));
    containerFetch.mockResolvedValueOnce(upstream);
    const input = request('/v1/segment?trace=https://example.com/a', auth, {
      method: 'POST',
      headers: {
        'content-type': 'application/octet-stream',
        'x-request-id': 'test',
      },
      body: bytes,
    });
    const response = await worker.fetch(input, env);
    const [forwarded] = containerFetch.mock.calls.at(-1)!;
    expect(forwarded.url).toBe(input.url);
    expect(forwarded.method).toBe(input.method);
    for (const [key, value] of input.headers)
      expect(forwarded.headers.get(key)).toBe(value);
    expect(new Uint8Array(await forwarded.arrayBuffer())).toEqual(bytes);
    expect(response).toBe(upstream);
    expect(new Uint8Array(await response.arrayBuffer())).toEqual(bytes);
  });

  it('removes the internal deadline before forwarding and uses the inference port', async () => {
    const { env, fetch } = setup();
    const container = new InferenceContainer(
      {} as ConstructorParameters<typeof InferenceContainer>[0],
      env,
    );
    fetch.mockImplementation((input) => container.fetch(input));
    const input = request('/v2/capabilities', auth, {
      headers: { 'x-taphoa-deadline': '0', 'cf-container-target-port': '1234' },
    });
    expect((await worker.fetch(input, env)).status).toBe(200);
    const [forwarded, port] = containerFetch.mock.calls.at(-1)!;
    expect(port).toBe(8080);
    expect(forwarded.headers.get('x-taphoa-deadline')).toBeNull();
    expect(forwarded.headers.get('authorization')).toBe(auth);
  });

  it('times out a stalled upstream before the Railway client deadline', async () => {
    vi.useFakeTimers();
    const { env, fetch } = setup();
    fetch.mockImplementation(() => new Promise(() => {}));
    const pending = worker.fetch(request('/v1/segment', auth), env);
    await vi.advanceTimersByTimeAsync(9_000);
    expect((await pending).status).toBe(504);
    expect(fetch.mock.calls[0]?.[0].signal.aborted).toBe(true);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('returns 503 for a failed binding call and clears its timer', async () => {
    vi.useFakeTimers();
    const { env, fetch } = setup();
    fetch.mockRejectedValue(new Error('private error'));
    const response = await worker.fetch(request('/v1/segment', auth), env);
    expect(response.status).toBe(503);
    expect(await response.text()).not.toContain('private error');
    expect(vi.getTimerCount()).toBe(0);
  });
});
