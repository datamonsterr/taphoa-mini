import { onlineManager } from '@tanstack/react-query';
import { createAudioPlayer } from 'expo-audio';
import { Directory, File, Paths } from 'expo-file-system';
import * as Speech from 'expo-speech';
import { Platform } from 'react-native';

import { apiConfigured, apiFetch } from './api/client';
import { currentStoreId } from './api/clerkBridge';
import { retryAfterMs } from './api/errors';
import { newUuid } from './uuid';

const CACHE_LIMIT = 24;
const TTS_REQUEST_TIMEOUT_MS = 8000;
type CachedAudio = { uri: string; file?: File };
type Cooldown = { until: number; minBlockedLength: number };
const cache = new Map<string, CachedAudio>();
const cooldowns = new Map<string, Cooldown[]>();
let nativeCache: Directory | undefined;
let generation = 0;
let pending: AbortController | undefined;
let releasePlayer: (() => void) | undefined;
let finishSpeech: (() => void) | undefined;

function closePlayer() {
  const release = releasePlayer;
  releasePlayer = undefined;
  try {
    release?.();
  } catch {
    // A player interrupted by the OS may already be released.
  }
}

function discard(audio: CachedAudio) {
  try {
    if (!audio.file) URL.revokeObjectURL(audio.uri);
    else if (audio.file.exists) audio.file.delete();
  } catch {
    // The OS can evict temporary files before us.
  }
}

function dropCached(key: string) {
  const audio = cache.get(key);
  cache.delete(key);
  if (audio) discard(audio);
}

function remember(key: string, audio: CachedAudio) {
  cache.set(key, audio);
  if (cache.size > CACHE_LIMIT) dropCached(cache.keys().next().value!);
}

export function stopSpeech(): void {
  generation += 1;
  pending?.abort();
  pending = undefined;
  closePlayer();
  void Speech.stop().catch(() => {});
  finishSpeech?.();
}

function nativeCacheDirectory() {
  if (!nativeCache) {
    const root = Paths.cache;
    nativeCache = new Directory(root, 'tts-cache');
    try {
      if (nativeCache.exists) nativeCache.delete();
    } catch {
      // Cleanup must not prevent writing new audio to an accessible cache.
    }
    try {
      for (const entry of root.list()) {
        if (
          entry instanceof File &&
          /^tts-[\da-f-]{36}\.mp3$/i.test(entry.name)
        )
          discard({ uri: entry.uri, file: entry });
      }
    } catch {
      // Older versions stored temporary audio directly in Paths.cache.
    }
  }
  nativeCache.create({ idempotent: true });
  return nativeCache;
}

async function cacheAudio(response: Response): Promise<CachedAudio> {
  if (Platform.OS === 'web') {
    const blob = await response.blob();
    if (!blob.size) throw new Error('Empty speech audio');
    return { uri: URL.createObjectURL(blob) };
  }

  const bytes = await response.arrayBuffer();
  if (!bytes.byteLength) throw new Error('Empty speech audio');
  const file = new File(nativeCacheDirectory(), `tts-${newUuid()}.mp3`);
  const audio = { uri: file.uri, file };
  try {
    await file.write(bytes);
    return audio;
  } catch (error) {
    discard(audio);
    throw error;
  }
}

function playCached(
  audio: CachedAudio,
  fallback: () => void,
  finished: () => void,
) {
  if (Platform.OS === 'web') {
    const player = new Audio(audio.uri);
    const ended = () => {
      if (releasePlayer === release) {
        closePlayer();
        finished();
      }
    };
    const release = () => {
      player.removeEventListener('ended', ended);
      player.removeEventListener('error', fallback);
      player.pause();
    };
    releasePlayer = release;
    player.addEventListener('ended', ended);
    player.addEventListener('error', fallback);
    void player.play().catch(fallback);
    return;
  }

  const player = createAudioPlayer(audio.uri);
  let subscription: ReturnType<typeof player.addListener> | undefined;
  const release = () => {
    subscription?.remove();
    try {
      player.pause();
    } finally {
      player.remove();
    }
  };
  releasePlayer = release;
  subscription = player.addListener('playbackStatusUpdate', (status) => {
    if (status.error) fallback();
    else if (status.didJustFinish && releasePlayer === release) {
      closePlayer();
      finished();
    }
  });
  player.play();
}

function requestBackend(text: string, storeId: string, signal: AbortSignal) {
  return apiFetch('/v1/voice/tts', {
    method: 'POST',
    headers: {
      Accept: 'audio/mpeg',
      'Content-Type': 'application/json',
      'X-Store-Id': storeId,
    },
    body: JSON.stringify({
      text,
      language: 'vi',
      output_format: 'mp3_44100_64',
    }),
    signal,
  });
}

/** Speak in Vietnamese. `onFinish` runs once when playback ends or is interrupted. */
export function speakVietnamese(text: string, onFinish?: () => void): void {
  stopSpeech();
  const complete = () => {
    if (finishSpeech !== complete) return;
    finishSpeech = undefined;
    onFinish?.();
  };
  finishSpeech = complete;
  const storeId = currentStoreId();
  const device = () => {
    try {
      Speech.speak(text, {
        language: 'vi-VN',
        ...(onFinish && {
          onDone: complete,
          onError: complete,
          onStopped: complete,
        }),
      });
    } catch {
      complete();
    }
  };
  if (
    !storeId ||
    !apiConfigured() ||
    process.env.EXPO_PUBLIC_ELEVENLABS_TTS === '0' ||
    !onlineManager.isOnline() ||
    (typeof navigator !== 'undefined' && navigator.onLine === false)
  ) {
    device();
    return;
  }

  const mine = generation;
  const key = JSON.stringify([storeId, text]);
  let fellBack = false;
  const fallback = () => {
    if (mine !== generation || fellBack) return;
    fellBack = true;
    closePlayer();
    dropCached(key);
    device();
  };
  const play = (audio: CachedAudio) => {
    try {
      playCached(audio, fallback, complete);
    } catch {
      fallback();
    }
  };

  const cached = cache.get(key);
  if (cached) {
    if (!cached.file || cached.file.exists) {
      cache.delete(key);
      remember(key, cached);
      play(cached);
      return;
    }
    dropCached(key);
  }

  const length = [...text].length;
  const now = Date.now();
  const activeCooldowns = (cooldowns.get(storeId) ?? []).filter(
    ({ until }) => until > now,
  );
  if (activeCooldowns.length) cooldowns.set(storeId, activeCooldowns);
  else cooldowns.delete(storeId);
  if (
    activeCooldowns.some(({ minBlockedLength }) => length >= minBlockedLength)
  ) {
    device();
    return;
  }

  const controller = new AbortController();
  pending = controller;
  const timeout = setTimeout(() => {
    controller.abort();
    fallback();
  }, TTS_REQUEST_TIMEOUT_MS);
  controller.signal.addEventListener('abort', () => clearTimeout(timeout), {
    once: true,
  });
  void (async () => {
    try {
      const response = await requestBackend(text, storeId, controller.signal);
      if (mine !== generation || controller.signal.aborted) return;
      if (response.status === 429) {
        const header = response.headers.get('Retry-After');
        const delay = retryAfterMs(response);
        const until =
          delay === undefined ? Date.parse(header ?? '') : Date.now() + delay;
        if (until > Date.now()) {
          cooldowns.set(storeId, [
            ...activeCooldowns.filter((cooldown) => cooldown.until > until),
            { until, minBlockedLength: length },
          ]);
        }
      }
      if (
        !response.ok ||
        response.headers.get('X-Tts-Fallback')?.toLowerCase() === 'device'
      ) {
        fallback();
        return;
      }
      const audio = await cacheAudio(response);
      if (mine !== generation || controller.signal.aborted) {
        discard(audio);
        return;
      }
      remember(key, audio);
      play(audio);
    } catch {
      fallback();
    } finally {
      clearTimeout(timeout);
      if (pending === controller) pending = undefined;
    }
  })();
}
