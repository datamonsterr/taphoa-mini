import { waitFor } from '@testing-library/react-native';
import { onlineManager } from '@tanstack/react-query';
import { createAudioPlayer } from 'expo-audio';
import * as Speech from 'expo-speech';
import { Platform } from 'react-native';

import * as api from './api/client';
import { registerAuthBridge } from './api/clerkBridge';
import { speakVietnamese, stopSpeech } from './speech';

const mockWrite = jest.fn().mockResolvedValue(undefined);
const mockDelete = jest.fn();
jest.mock('expo-file-system', () => ({
  Paths: { cache: 'file:///cache' },
  File: class {
    readonly exists = true;
    readonly uri: string;
    constructor(parent: string, name: string) {
      this.uri = `${parent}/${name}`;
    }
    write = mockWrite;
    delete = mockDelete;
  },
}));

const transport = jest.fn<ReturnType<typeof fetch>, Parameters<typeof fetch>>();
const mockedPlayer = jest.mocked(createAudioPlayer);
const player = () => mockedPlayer.mock.results.at(-1)?.value;
const audioResponse = () =>
  new Response(new Uint8Array([73, 68, 51]), {
    headers: { 'Content-Type': 'audio/mpeg' },
  });

const flag = process.env.EXPO_PUBLIC_ELEVENLABS_TTS;
const baseUrl = process.env.EXPO_PUBLIC_API_URL;
let unregister: () => void;
beforeEach(() => {
  jest.clearAllMocks();
  transport.mockReset().mockImplementation(async () => audioResponse());
  api.setApiTransport(transport);
  process.env.EXPO_PUBLIC_ELEVENLABS_TTS = '1';
  process.env.EXPO_PUBLIC_API_URL = 'https://example.test';
  onlineManager.setOnline(true);
  unregister = registerAuthBridge({
    getToken: async () => 'tts-test-token',
    getStoreId: () => 'store-tts',
    membershipRequired: jest.fn(),
  });
});

afterEach(() => {
  stopSpeech();
  unregister();
  onlineManager.setOnline(true);
  if (flag === undefined) delete process.env.EXPO_PUBLIC_ELEVENLABS_TTS;
  else process.env.EXPO_PUBLIC_ELEVENLABS_TTS = flag;
  if (baseUrl === undefined) delete process.env.EXPO_PUBLIC_API_URL;
  else process.env.EXPO_PUBLIC_API_URL = baseUrl;
  jest.restoreAllMocks();
});

test('requests authenticated Vietnamese MP3 and immediately reuses cached native audio', async () => {
  const phrase = 'Tổng cộng mười hai nghìn đồng';
  speakVietnamese(phrase);
  await waitFor(() => expect(player()?.play).toHaveBeenCalledTimes(1));
  const request = transport.mock.calls[0]![0] as Request;
  expect(request.url).toBe('https://example.test/v1/voice/tts');
  expect(request.method).toBe('POST');
  expect(request.headers.get('Authorization')).toBe('Bearer tts-test-token');
  expect(request.headers.get('X-Store-Id')).toBe('store-tts');
  expect(await request.json()).toMatchObject({ text: phrase, language: 'vi' });
  expect(mockWrite).toHaveBeenCalledTimes(1);
  expect(mockedPlayer).toHaveBeenCalledWith(
    expect.stringMatching(/^file:\/\/\/cache\/.+\.mp3$/),
  );
  const first = player();

  speakVietnamese(phrase);
  expect(player()?.play).toHaveBeenCalledTimes(1);
  expect(player()).not.toBe(first);
  expect(mockedPlayer.mock.calls[1]).toEqual(mockedPlayer.mock.calls[0]);
  expect(transport).toHaveBeenCalledTimes(1);
  expect(Speech.speak).not.toHaveBeenCalled();
  expect(first?.pause).toHaveBeenCalled();
  expect(first?.remove).toHaveBeenCalled();
});

test.each(['offline', 'feature flag', 'unconfigured'] as const)(
  'uses device speech immediately when %s',
  (reason) => {
    if (reason === 'offline') onlineManager.setOnline(false);
    if (reason === 'feature flag') process.env.EXPO_PUBLIC_ELEVENLABS_TTS = '0';
    if (reason === 'unconfigured')
      jest.spyOn(api, 'apiConfigured').mockReturnValue(false);
    speakVietnamese('Mười đồng');
    expect(Speech.speak).toHaveBeenCalledWith('Mười đồng', {
      language: 'vi-VN',
    });
    expect(transport).not.toHaveBeenCalled();
  },
);

test('429 uses device speech and suppresses fresh requests until Retry-After has elapsed', async () => {
  const now = jest.spyOn(Date, 'now').mockReturnValue(1000000);
  transport.mockResolvedValueOnce(
    new Response(null, {
      status: 429,
      headers: { 'Retry-After': '2', 'X-Tts-Fallback': 'device' },
    }),
  );
  speakVietnamese('Đã đủ hạn mức');
  await waitFor(() =>
    expect(Speech.speak).toHaveBeenLastCalledWith('Đã đủ hạn mức', {
      language: 'vi-VN',
    }),
  );
  now.mockReturnValue(1001999);
  speakVietnamese('Trong thời gian đợi');
  expect(Speech.speak).toHaveBeenLastCalledWith('Trong thời gian đợi', {
    language: 'vi-VN',
  });
  expect(transport).toHaveBeenCalledTimes(1);
  now.mockReturnValue(1002000);
  speakVietnamese('Có thể thử lại');
  await waitFor(() => expect(player()?.play).toHaveBeenCalled());
  expect(transport).toHaveBeenCalledTimes(2);
});

test.each([503, 200])(
  'uses device speech on server fallback (%i)',
  async (status) => {
    transport.mockResolvedValueOnce(
      new Response(null, {
        status,
        headers: status === 200 ? { 'X-Tts-Fallback': 'device' } : {},
      }),
    );
    speakVietnamese(`Đọc trên thiết bị ${status}`);
    await waitFor(() =>
      expect(Speech.speak).toHaveBeenCalledWith(`Đọc trên thiết bị ${status}`, {
        language: 'vi-VN',
      }),
    );
    expect(mockedPlayer).not.toHaveBeenCalled();
  },
);

test('falls back on network and native playback errors', async () => {
  transport.mockRejectedValueOnce(new TypeError('network disconnected'));
  speakVietnamese('Lỗi mạng');
  await waitFor(() =>
    expect(Speech.speak).toHaveBeenLastCalledWith('Lỗi mạng', {
      language: 'vi-VN',
    }),
  );

  speakVietnamese('Lỗi loa');
  await waitFor(() => expect(player()?.play).toHaveBeenCalled());
  const active = player()!;
  const listener = jest.mocked(active.addListener).mock
    .calls[0]?.[1] as (status: { error: string }) => void;
  listener({ error: 'player failure' });
  expect(active.pause).toHaveBeenCalled();
  expect(active.remove).toHaveBeenCalled();
  expect(Speech.speak).toHaveBeenLastCalledWith('Lỗi loa', {
    language: 'vi-VN',
  });
});

test('stopSpeech aborts a fetch and ignores late synthesis without device fallback', async () => {
  let respond!: (response: Response) => void;
  transport.mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        respond = resolve;
      }),
  );
  speakVietnamese('Đã dừng đọc');
  await waitFor(() => expect(transport).toHaveBeenCalled());
  const request = transport.mock.calls[0]![0] as Request;
  expect(request.signal.aborted).toBe(false);
  stopSpeech();
  expect(request.signal.aborted).toBe(true);
  expect(Speech.stop).toHaveBeenCalled();
  respond(audioResponse());
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(mockedPlayer).not.toHaveBeenCalled();
  expect(Speech.speak).not.toHaveBeenCalled();
});

test('uses a cached object URL with web Audio playback', async () => {
  jest.replaceProperty(Platform, 'OS', 'web');
  const originalAudio = Object.getOwnPropertyDescriptor(globalThis, 'Audio');
  const play = jest.fn().mockResolvedValue(undefined);
  const pause = jest.fn();
  const mockAudio = jest.fn(function () {
    return {
      play,
      pause,
      addEventListener: jest.fn(),
      removeEventListener: jest.fn(),
    };
  });
  Object.defineProperty(globalThis, 'Audio', {
    configurable: true,
    value: mockAudio,
  });
  const objectUrl = jest
    .spyOn(URL, 'createObjectURL')
    .mockReturnValue('blob:tts');
  try {
    speakVietnamese('Nghe trên web');
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    expect(mockAudio).toHaveBeenCalledWith('blob:tts');
    expect(objectUrl).toHaveBeenCalledTimes(1);
    speakVietnamese('Nghe trên web');
    expect(play).toHaveBeenCalledTimes(2);
    expect(transport).toHaveBeenCalledTimes(1);
    stopSpeech();
    expect(pause).toHaveBeenCalledTimes(2);
    expect(mockedPlayer).not.toHaveBeenCalled();
  } finally {
    if (originalAudio)
      Object.defineProperty(globalThis, 'Audio', originalAudio);
    else Reflect.deleteProperty(globalThis, 'Audio');
  }
});
