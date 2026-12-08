import { Container } from '@cloudflare/containers';
import { createHash, timingSafeEqual } from 'node:crypto';

interface Env {
  EDGE_INFER_TOKEN?: string;
  INFER: {
    getByName(name: string): {
      fetch(request: Request): Promise<Response>;
      getState(): Promise<{ status: string }>;
    };
  };
}

const budgetMs = 9_000;
const deadlineHeader = 'x-taphoa-deadline';

export class InferenceContainer extends Container<Env> {
  defaultPort = 8080;
  sleepAfter = '15m';
  enableInternet = false;
  pingEndpoint = 'localhost/healthz';
  envVars = {
    INFERENCE_TOKEN: this.env.EDGE_INFER_TOKEN ?? '',
    OMP_NUM_THREADS: '4',
    EDGE_ORT_THREADS: '4',
  };

  override async fetch(request: Request): Promise<Response> {
    // Use the same deadline for Durable Object startup and the container request.
    const remaining = Number(request.headers.get(deadlineHeader)) - Date.now();
    if (!Number.isFinite(remaining) || remaining <= 0) {
      return new Response(null, { status: 504 });
    }
    const signal = AbortSignal.any([
      request.signal,
      AbortSignal.timeout(remaining),
    ]);
    const forwarded = new Request(request, { signal });
    forwarded.headers.delete(deadlineHeader);
    return this.containerFetch(forwarded, this.defaultPort);
  }
}

function authorized(header: string | null, secret: string): boolean {
  if (!header?.startsWith('Bearer ')) return false;
  const digest = (value: string) => createHash('sha256').update(value).digest();
  return timingSafeEqual(digest(header.slice(7)), digest(secret));
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const path = new URL(request.url).pathname;
    const health = path === '/healthz';
    if (!health && !path.startsWith('/v1/') && !path.startsWith('/v2/')) {
      return new Response(null, { status: 404 });
    }
    if (health && request.method !== 'GET' && request.method !== 'HEAD') {
      return new Response(null, {
        status: 405,
        headers: { Allow: 'GET, HEAD' },
      });
    }

    const authorization = request.headers.get('Authorization');
    if (!health || authorization !== null) {
      const secret = env.EDGE_INFER_TOKEN;
      if (!secret || [...secret].length < 32)
        return new Response(null, { status: 503 });
      if (!authorized(authorization, secret)) {
        return new Response(null, {
          status: 401,
          headers: { 'WWW-Authenticate': 'Bearer' },
        });
      }
    }

    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const deadline = Date.now() + budgetMs;
    const timeout = new Promise<Response>((resolve) => {
      timer = setTimeout(() => {
        resolve(new Response(null, { status: 504 }));
        controller.abort();
      }, budgetMs);
    });
    try {
      const container = env.INFER.getByName('primary');
      if (health) {
        const state = container.getState().then(({ status }) => {
          const headers = {
            'Cache-Control': 'no-store',
            'Content-Type': 'application/json',
          };
          const body =
            request.method === 'HEAD'
              ? null
              : JSON.stringify({ state: status });
          return new Response(body, { headers });
        });
        return await Promise.race([state, timeout]);
      }
      const signal = AbortSignal.any([request.signal, controller.signal]);
      const forwarded = new Request(request, { signal });
      forwarded.headers.set(deadlineHeader, String(deadline));
      return await Promise.race([container.fetch(forwarded), timeout]);
    } catch {
      return new Response(null, { status: 503 });
    } finally {
      clearTimeout(timer);
    }
  },
} satisfies ExportedHandler<Env>;
