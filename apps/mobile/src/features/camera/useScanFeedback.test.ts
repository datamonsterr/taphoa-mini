import { act, renderHook, waitFor } from '@testing-library/react-native';
import { onlineManager } from '@tanstack/react-query';

import { registerAuthBridge } from '@/lib/api/clerkBridge';
import { setApiTransport } from '@/lib/api/client';

import { useScanFeedback } from './useScanFeedback';

const send = jest.fn<Promise<Response>, [Request]>();
let unregister: () => void;

beforeEach(() => {
  send.mockReset().mockImplementation(async () => new Response('{}'));
  setApiTransport(send as typeof fetch);
  unregister = registerAuthBridge({
    getToken: async () => 'token',
    getStoreId: () => 'store',
    membershipRequired: jest.fn(),
  });
});

afterEach(() => {
  onlineManager.setOnline(true);
  unregister();
  setApiTransport();
});

test('posts localized edits and keeps quantity and voice count audit events out of training labels', async () => {
  const observe = jest.fn();
  const { result } = await renderHook(() => useScanFeedback(observe));
  const common = { scanId: 'scan-1', source: 'ui_list' } as const;
  await act(async () => {
    result.current({
      ...common,
      type: 'swap',
      originalProductId: 'a',
      selectedProductId: 'b',
      proposalId: 'proposal-1',
    });
    result.current({ ...common, type: 'remove_fp', bbox: [10, 20, 30, 40] });
    result.current({
      ...common,
      type: 'add_missed',
      selectedProductId: 'd',
      bbox: [30, 40, 20, 20],
      quantity: 1,
    });
    result.current({
      ...common,
      type: 'qty_change',
      detectionId: 'det-1',
      proposalId: 'proposal-1',
      originalProductId: 'a',
      quantity: 4,
    });
    result.current({
      ...common,
      type: 'voice_glm',
      source: 'voice_glm',
      quantity: 2,
    });
  });

  expect(observe).toHaveBeenCalledTimes(5);
  await waitFor(() => expect(send).toHaveBeenCalledTimes(5));
  const bodies = await Promise.all(
    send.mock.calls.map(async ([request]) => {
      expect(new URL(request.url).pathname).toBe(
        '/v1/recognition/scans/scan-1/feedback',
      );
      expect(request.method).toBe('POST');
      expect(request.headers.get('X-Store-Id')).toBe('store');
      expect(request.headers.get('Authorization')).toBe('Bearer token');
      return request.json();
    }),
  );
  expect(bodies).toEqual([
    expect.objectContaining({
      op: 'swap_sku',
      proposal_id: 'proposal-1',
      from_product_id: 'a',
      to_product_id: 'b',
      cart_revision: 1,
      event_id: expect.any(String),
    }),
    expect.objectContaining({
      op: 'remove_fp',
      bbox: [10, 20, 30, 40],
      cart_revision: 2,
    }),
    expect.objectContaining({
      op: 'add_missed',
      to_product_id: 'd',
      bbox: [30, 40, 20, 20],
      cart_revision: 3,
    }),
    expect.objectContaining({
      op: 'undo',
      cart_revision: 4,
      reason: JSON.stringify({
        type: 'qty_change',
        source: 'ui_list',
        detection_id: 'det-1',
        quantity: 4,
      }),
    }),
    expect.objectContaining({
      op: 'undo',
      cart_revision: 5,
      reason: JSON.stringify({
        type: 'voice_glm',
        source: 'voice_glm',
        quantity: 2,
      }),
    }),
  ]);
  expect(bodies[3]).not.toHaveProperty('proposal_id');
  expect(bodies[4]).not.toHaveProperty('bbox');
});

test('offline or failed feedback never prevents the edit callback', async () => {
  send.mockRejectedValue(new Error('connection lost'));
  const observe = jest.fn();
  const { result } = await renderHook(() => useScanFeedback(observe));
  const event = {
    type: 'remove_fp',
    scanId: 'scan-2',
    source: 'ui_list',
  } as const;
  onlineManager.setOnline(false);
  await act(async () => result.current(event));
  expect(send).not.toHaveBeenCalled();
  onlineManager.setOnline(true);
  await act(async () => result.current(event));
  await waitFor(() => expect(send).toHaveBeenCalledTimes(1));
  expect(observe).toHaveBeenCalledTimes(2);
});

test('resolves the posted event id and undo targets that exact event', async () => {
  const { result } = await renderHook(() => useScanFeedback());
  const common = { scanId: 'scan-3', source: 'ui_list' } as const;
  let removed: string | undefined;
  await act(async () => {
    removed = await result.current({ ...common, type: 'remove_fp' });
  });
  expect(removed).toEqual(expect.any(String));
  await act(async () => {
    await result.current({ ...common, type: 'undo', targetEventId: removed });
  });
  const bodies = await Promise.all(send.mock.calls.map(([r]) => r.json()));
  expect(bodies[0].event_id).toBe(removed);
  expect(bodies[1]).toMatchObject({ op: 'undo', target_event_id: removed });
});

test('resolves undefined when nothing was posted', async () => {
  onlineManager.setOnline(false);
  const { result } = await renderHook(() => useScanFeedback());
  let id: string | undefined = 'x';
  await act(async () => {
    id = await result.current({
      type: 'remove_fp',
      scanId: 's',
      source: 'ui_list',
    });
  });
  expect(id).toBeUndefined();
});
