import { onlineManager } from '@tanstack/react-query';
import { createAudioPlayer } from 'expo-audio';
import { File, Paths } from 'expo-file-system';
import * as Speech from 'expo-speech';
import { Platform } from 'react-native';

import { apiConfigured, apiFetch } from './api/client';
import { currentStoreId } from './api/clerkBridge';
import { retryAfterMs } from './api/errors';
import { newUuid } from './uuid';

const CACHE_LIMIT = 24;
type CachedAudio = { uri: string; file?: File };
const cache = new Map<string, CachedAudio>();
const cooldowns = new Map<string, number>();
let generation = 0;
let pending: AbortController | undefined;
let releasePlayer: (() => void) | undefined;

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
}

async function cacheAudio(response: Response): Promise<CachedAudio> {
  if (Platform.OS === 'web') {
    const blob = await response.blob();
    if (!blob.size) throw new Error('Empty speech audio');
    return { uri: URL.createObjectURL(blob) };
  }

  const bytes = await response.arrayBuffer();
  if (!bytes.byteLength) throw new Error('Empty speech audio');
  const file = new File(Paths.cache, `tts-${newUuid()}.mp3`);
  const audio = { uri: file.uri, file };
  try {
    await file.write(bytes);
    return audio;
  } catch (error) {
    discard(audio);
    throw error;
  }
}

function playCached(audio: CachedAudio, fallback: () => void) {
  if (Platform.OS === 'web') {
    const player = new Audio(audio.uri);
    const ended = () => {
      if (releasePlayer === release) closePlayer();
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
    else if (status.didJustFinish && releasePlayer === release) closePlayer();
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

/** Speak in Vietnamese, replacing any utterance and falling back to the device voice. */
export function speakVietnamese(text: string): void {
  stopSpeech();
  const storeId = currentStoreId();
  const device = () => Speech.speak(text, { language: 'vi-VN' });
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
      playCached(audio, fallback);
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

  const cooldownUntil = cooldowns.get(storeId);
  if (cooldownUntil && cooldownUntil > Date.now()) {
    device();
    return;
  }
  cooldowns.delete(storeId);

  const controller = new AbortController();
  pending = controller;
  void (async () => {
    try {
      const response = await requestBackend(text, storeId, controller.signal);
      if (mine !== generation) return;
      if (response.status === 429) {
        const header = response.headers.get('Retry-After');
        const until = retryAfterMs(response);
        const date = header ? Date.parse(header) : NaN;
        if (until !== undefined) cooldowns.set(storeId, Date.now() + until);
        else if (Number.isFinite(date)) cooldowns.set(storeId, date);
      }
      if (
        !response.ok ||
        response.headers.get('X-Tts-Fallback')?.toLowerCase() === 'device'
      ) {
        fallback();
        return;
      }
      const audio = await cacheAudio(response);
      if (mine !== generation) {
        discard(audio);
        return;
      }
      remember(key, audio);
      play(audio);
    } catch {
      fallback();
    } finally {
      if (pending === controller) pending = undefined;
    }
  })();
}
