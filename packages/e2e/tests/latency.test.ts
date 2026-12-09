import { describe, expect, it } from 'vitest';
import { createStore } from '../src/helpers.js';
import {
  HOT_QUANTILE,
  decideLatency,
  latencySampleCount,
  parseServerTimingApp,
  percentile,
} from '../src/latency.js';

/**
 * Hot-endpoint latency (epic E5). Excludes recognition, which has its own budget in
 * recognition-latency.test.ts. Sequential requests after a warm-up; p95 over HOT_SAMPLES.
 * Server time comes from the backend's `Server-Timing: app;dur=` header when every sample
 * has it (immune to network jitter); otherwise estimate it by subtracting a per-endpoint
 * /healthz median RTT from client time.
 */
const SAMPLES = latencySampleCount(process.env.HOT_SAMPLES, 30);
const BUDGET_MS = Number(process.env.HOT_P95_MS ?? 200);

// Refresh the baseline for each endpoint to follow changes in runner-to-edge RTT.
const BASELINE_SAMPLES = 5;

const endpoints = [
  '/v1/me',
  '/v1/store',
  '/v1/members',
  '/v1/products',
  '/v1/categories',
  '/v1/reports/today',
  '/v1/alerts',
  '/v1/sync/changes',
] as const;

describe('hot endpoint latency', () => {
  it(`network-adjusted p95 < ${BUDGET_MS} ms over ${SAMPLES} requests per endpoint`, async () => {
    const { session } = await createStore();
    const base = (process.env.BACKEND_URL ?? 'http://localhost:8080').replace(
      /\/$/,
      '',
    );
    const headers = { authorization: `Bearer ${session.access_token}` };
    const rows: string[] = [];
    const slow: string[] = [];
    for (const path of endpoints) {
      const warm = await fetch(base + path, { headers });
      expect(warm.status, `${path} warm-up`).toBeLessThan(500);
      await warm.arrayBuffer();
      const baselineSamples: number[] = [];
      for (let i = 0; i < BASELINE_SAMPLES; i += 1) {
        const start = performance.now();
        const response = await fetch(base + '/healthz');
        await response.arrayBuffer();
        baselineSamples.push(performance.now() - start);
        expect(response.status, '/healthz baseline').toBe(200);
      }
      const samples: number[] = [];
      const serverSamples: number[] = [];
      let allHaveServerTiming = true;
      for (let i = 0; i < SAMPLES; i += 1) {
        const start = performance.now();
        const response = await fetch(base + path, { headers });
        await response.arrayBuffer();
        samples.push(performance.now() - start);
        const serverMs = parseServerTimingApp(
          response.headers.get('server-timing'),
        );
        if (serverMs === undefined) allHaveServerTiming = false;
        else serverSamples.push(serverMs);
        expect(response.status, path).toBeLessThan(500);
      }
      const decision = decideLatency(samples, {
        budgetMs: BUDGET_MS,
        quantile: HOT_QUANTILE,
        baselineMs: percentile(baselineSamples, 0.5),
      });
      const serverP95 = allHaveServerTiming
        ? percentile(serverSamples, HOT_QUANTILE)
        : undefined;
      const passes =
        serverP95 === undefined ? decision.passes : serverP95 < BUDGET_MS;
      const diagnostic = `${path} ${serverP95 === undefined ? `estimated-server p95=${Math.round(decision.adjustedMs)}ms (no Server-Timing)` : `server p95=${Math.round(serverP95)}ms`} client p95=${Math.round(decision.clientMs)}ms network baseline p50=${Math.round(decision.baselineMs)}ms budget=${BUDGET_MS}ms`;
      rows.push(diagnostic);
      if (!passes) slow.push(diagnostic);
    }
    console.log(`hot endpoint latency (n=${SAMPLES}):\n${rows.join('\n')}`);
    expect(
      slow,
      `server p95 (Server-Timing, else client p95 minus /healthz RTT) must be < ${BUDGET_MS} ms`,
    ).toEqual([]);
  }, 240_000);
});
