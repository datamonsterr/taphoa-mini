import { act, renderHook, waitFor } from '@testing-library/react-native';

import { setApiTransport } from '@/lib/api/client';
import { registerAuthBridge } from '@/lib/api/clerkBridge';
import { speakVietnamese, stopSpeech } from '@/lib/speech';
import type { Scan } from '@/lib/api/types';

import { candidate, detection, scan } from './testing';
import { LIVE_AGENT_REPLY_MS, useLiveAgent } from './useLiveAgent';

jest.mock('@/lib/speech', () => ({
  speakVietnamese: jest.fn(),
  stopSpeech: jest.fn(),
}));

const transport = jest.fn<Promise<Response>, [Request]>();
const speak = jest.mocked(speakVietnamese);
const prompt = 'Có bao nhiêu sản phẩm trên bàn?';
const tea = detection('tea', {
  candidates: [candidate('tra', 5000, 0.92, 'Trà')],
});
const soda = detection('soda', {
  candidates: [candidate('nuoc', 10000, 0.7, 'Nước')],
});

beforeEach(() => {
  jest.clearAllMocks();
  transport.mockReset();
  setApiTransport(transport as typeof fetch);
});

afterEach(() => {
  jest.useRealTimers();
});

async function setup(initialScan?: Scan) {
  const onSelectCount = jest.fn();
  const hook = await renderHook(
    (current?: Scan) => useLiveAgent({ scan: current, onSelectCount }),
    { initialProps: initialScan },
  );
  return { ...hook, onSelectCount };
}

const finishSpeech = () => speak.mock.calls.at(-1)?.[1]?.();

test('sends scan context with auth, speaks the reply, and dismisses the bubble', async () => {
  jest.useFakeTimers();
  const unregister = registerAuthBridge({
    getToken: async () => 'agent-token',
    getStoreId: () => 'store-live',
    membershipRequired: jest.fn(),
  });
  try {
    transport.mockResolvedValue(
      Response.json({
        reply: 'Trà giá 5.000₫.',
        tts_reply: 'Trà giá năm nghìn đồng.',
      }),
    );
    const { result } = await setup(scan([tea]));
    expect(result.current.message?.text).toBe('Đã nhận diện 1 sản phẩm Trà.');
    await act(() => {
      result.current.submitUtterance('  Trà giá bao nhiêu?  ');
    });
    await waitFor(() =>
      expect(result.current.message?.text).toBe('Trà giá 5.000₫.'),
    );

    const request = transport.mock.calls[0]![0];
    expect(new URL(request.url).pathname).toBe('/v1/assistant/chat');
    expect(request.method).toBe('POST');
    expect(request.headers.get('authorization')).toBe('Bearer agent-token');
    expect(request.headers.get('x-store-id')).toBe('store-live');
    expect(await request.json()).toEqual({
      language: 'vi',
      content: 'Trà giá bao nhiêu?',
      scan_id: 'scan-1',
      detection_count: 1,
      detections: [
        {
          detection_id: 'tea',
          match_class: 'matched',
          confidence: 0.92,
          name: 'Trà',
        },
      ],
    });
    expect(speak).toHaveBeenCalledWith(
      'Trà giá năm nghìn đồng.',
      expect.any(Function),
    );
    expect(result.current.isSpeaking).toBe(true);
    await act(finishSpeech);
    expect(result.current.isSpeaking).toBe(false);
    await act(() => {
      jest.advanceTimersByTime(LIVE_AGENT_REPLY_MS);
    });
    expect(result.current.message).toBeNull();
  } finally {
    unregister();
  }
});

test('dismisses the summary of a single clear detection and keeps voice available', async () => {
  jest.useFakeTimers();
  const { result } = await setup(scan([tea]));
  expect(result.current.message).toEqual({
    kind: 'reply',
    text: 'Đã nhận diện 1 sản phẩm Trà.',
    autoDismiss: true,
  });
  expect(result.current.isSpeaking).toBe(false);
  await act(() => {
    jest.advanceTimersByTime(LIVE_AGENT_REPLY_MS);
  });
  expect(result.current.message).toBeNull();
});

test('keeps all six detections when the 5+ shortcut sets a lower bound', async () => {
  const items = [
    tea,
    soda,
    detection('third'),
    detection('fourth'),
    detection('fifth'),
    detection('sixth'),
  ];
  const { result, onSelectCount } = await setup(scan(items));
  await act(() => {
    result.current.selectCount(5);
  });
  expect(onSelectCount).toHaveBeenCalledWith(
    [tea, ...items.slice(2), soda],
    'tap',
    5,
  );
});

test('keeps the local count question available when a chat request fails', async () => {
  transport.mockResolvedValue(new Response(null, { status: 503 }));
  const { result } = await setup(scan([tea, soda]));
  await act(finishSpeech);
  await act(() => {
    result.current.submitUtterance('Có Trà không?');
  });
  await waitFor(() => expect(transport).toHaveBeenCalledTimes(1));
  expect(result.current.message?.text).toBe(prompt);
  expect(speak).toHaveBeenCalledTimes(1);
});

test('asks on multiple detections and synchronously selects the highest ranked count', async () => {
  const { result, onSelectCount } = await setup(scan([soda, tea]));
  expect(result.current.message).toMatchObject({
    kind: 'ask_count',
    text: prompt,
  });
  expect(speak).toHaveBeenCalledWith(prompt, expect.any(Function));
  await act(() => {
    expect(result.current.selectCount(0)).toBe(false);
    expect(result.current.selectCount(1)).toBe(true);
    expect(onSelectCount).toHaveBeenCalledWith([tea], 'tap', 1);
    expect(result.current.selectCount(1)).toBe(false);
  });
  expect(result.current.message).toBeNull();
  expect(onSelectCount).toHaveBeenCalledTimes(1);
  expect(stopSpeech).toHaveBeenCalledTimes(1);
  expect(transport).not.toHaveBeenCalled();
});

test('asks on a single ambiguous detection, blocks its own speech, and accepts spoken counts', async () => {
  const ambiguous = { ...tea, match: 'ambiguous' as const };
  const { result, onSelectCount } = await setup(scan([ambiguous]));
  expect(result.current.message?.kind).toBe('ask_count');
  await act(() => {
    result.current.submitUtterance('một món');
    expect(onSelectCount).not.toHaveBeenCalled();
  });
  await act(finishSpeech);
  await act(() => {
    result.current.submitUtterance('Mình thấy hai sản phẩm.');
    expect(onSelectCount).toHaveBeenCalledWith([ambiguous], 'voice', 2);
  });
  expect(result.current.message).toBeNull();
  expect(transport).not.toHaveBeenCalled();
});

test('uses a backend count card without treating a product question as a count', async () => {
  transport.mockResolvedValue(
    Response.json({
      live_card: {
        kind: 'ask_count',
        prompt: 'Có bao nhiêu món?',
        auto_dismiss: false,
        tts_reply: 'Bạn có bao nhiêu món?',
      },
    }),
  );
  const { result, onSelectCount } = await setup(scan([tea, soda]));
  await act(finishSpeech);
  await act(() => {
    result.current.submitUtterance('Trà với 2 loại giá sao?');
  });
  await waitFor(() =>
    expect(result.current.message).toEqual({
      kind: 'ask_count',
      text: prompt,
      autoDismiss: false,
    }),
  );
  expect(speak).toHaveBeenLastCalledWith(
    'Bạn có bao nhiêu món?',
    expect.any(Function),
  );
  expect(onSelectCount).not.toHaveBeenCalled();
  expect(transport).toHaveBeenCalledTimes(1);
});

test.each([404, 405])(
  'keeps scan context through the thread SSE fallback on HTTP %s',
  async (status) => {
    transport
      .mockResolvedValueOnce(new Response(null, { status }))
      .mockResolvedValueOnce(
        Response.json({ id: 'camera-thread' }, { status: 201 }),
      )
      .mockResolvedValueOnce(
        new Response(
          [
            'event: message.delta\ndata: {"text":"Có trà."}\n\n',
            'event: message.completed\ndata: {"message_id":"msg","model":"glm","usage":{}}\n\n',
          ].join(''),
          { headers: { 'Content-Type': 'text/event-stream' } },
        ),
      );
    const { result } = await setup(scan([tea]));
    await act(() => {
      result.current.submitUtterance('Thấy gì?');
    });
    await waitFor(() => expect(result.current.message?.text).toBe('Có trà.'));

    const [, create, send] = transport.mock.calls.map(([request]) => request);
    expect(new URL(create!.url).pathname).toBe('/v1/assistant/threads');
    expect(new URL(send!.url).pathname).toBe(
      '/v1/assistant/threads/camera-thread/messages',
    );
    const { content, language } = await send!.json();
    expect(content).toContain('Thấy gì?');
    expect(content).toContain('"scan_id":"scan-1"');
    expect(content).toContain('"name":"Trà"');
    expect(language).toBe('vi');
    expect(speak).toHaveBeenCalledWith('Có trà.', expect.any(Function));

    transport.mockResolvedValueOnce(
      new Response(
        [
          'event: action.proposed\ndata: {"kind":"cart_edit","payload":{"live_card":{"kind":"confirm","prompt":"Giữ một món.","tts_reply":"Đã giữ trà."}}}\n\n',
          'event: message.completed\ndata: {"message_id":"msg","model":"glm","usage":{}}\n\n',
        ].join(''),
        { headers: { 'Content-Type': 'text/event-stream' } },
      ),
    );
    await act(finishSpeech);
    await act(() => {
      result.current.submitUtterance('Giữ lại trà');
    });
    await waitFor(() =>
      expect(result.current.message?.text).toBe('Giữ một món.'),
    );
    expect(transport).toHaveBeenCalledTimes(4);
    expect(new URL(transport.mock.calls.at(-1)![0].url).pathname).toBe(
      '/v1/assistant/threads/camera-thread/messages',
    );
    expect(speak).toHaveBeenLastCalledWith('Đã giữ trà.', expect.any(Function));
  },
);

test('ignores an in-flight reply when the scan changes, and allows dismissing a new prompt', async () => {
  let reply!: (response: Response) => void;
  transport.mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        reply = resolve;
      }),
  );
  const { result, rerender } = await setup(scan([tea]));
  await act(() => {
    result.current.submitUtterance('Thấy gì?');
  });
  await waitFor(() => expect(transport).toHaveBeenCalledTimes(1));
  await rerender(scan([tea, soda], { id: 'scan-2' }));
  expect(transport.mock.calls[0]![0].signal.aborted).toBe(true);
  await act(() => {
    reply(Response.json({ reply: 'Kết quả cũ.' }));
  });
  expect(result.current.message?.text).toBe(prompt);
  expect(speak).toHaveBeenCalledTimes(1);
  await act(result.current.dismiss);
  expect(result.current.message).toBeNull();
  expect(result.current.isSpeaking).toBe(false);
});

test('reports service failure without retrying a turn on a server error', async () => {
  transport.mockResolvedValue(new Response(null, { status: 503 }));
  const { result } = await setup();
  await act(() => {
    result.current.submitUtterance('Xin chào');
  });
  await waitFor(() =>
    expect(result.current.message?.text).toBe(
      'Trợ lý chưa trả lời được. Bạn thử lại nhé.',
    ),
  );
  expect(transport).toHaveBeenCalledTimes(1);
  expect(speak).not.toHaveBeenCalled();
});
