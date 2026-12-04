import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import type { Detection, Scan } from '@/lib/api/types';
import { speakVietnamese, stopSpeech } from '@/lib/speech';

import { sendLiveChat, type LiveChatThread } from './liveChatApi';

export const LIVE_AGENT_REPLY_MS = 5000;
export const LIVE_AGENT_COUNT_PILL_MAX = 5;
const MAX_COUNT = 50;
const COUNT_PROMPT = 'Có bao nhiêu sản phẩm trên bàn?';
const CHAT_UNAVAILABLE = 'Trợ lý chưa trả lời được. Bạn thử lại nhé.';

export type LiveAgentMessage = {
  kind: 'reply' | 'ask_count';
  text: string;
  autoDismiss: boolean;
  reply?: string;
};

export type LiveCountSource = 'tap' | 'voice';

type LiveAgentOptions = {
  scan?: Scan | null;
  onSelectCount: (
    selected: Detection[],
    source: LiveCountSource,
    requestedCount: number,
  ) => void;
};

const units = new Map([
  ['mot', 1],
  ['hai', 2],
  ['ba', 3],
  ['bon', 4],
  ['tu', 4],
  ['nam', 5],
  ['lam', 5],
  ['sau', 6],
  ['bay', 7],
  ['tam', 8],
  ['chin', 9],
]);

function validCount(count: number) {
  return Number.isInteger(count) && count >= 1 && count <= MAX_COUNT;
}

function spokenCount(text: string): number | undefined {
  const normalized = text
    .toLowerCase()
    .normalize('NFD')
    .replace(/\p{M}/gu, '')
    .replace(/[.!?,]+$/u, '')
    .replace(/\s+/g, ' ')
    .trim();
  const phrase = normalized
    .replace(
      /^(?:(?:minh |toi )?(?:co|thay|lay|chon|giu) |chi (?:co |lay )?)/u,
      '',
    )
    .replace(/(?: (?:mon|san pham|cai|goi|chai))?(?: thoi| a| nhe)?$/u, '');
  if (/^\d+$/u.test(phrase)) {
    const count = Number(phrase);
    return validCount(count) ? count : undefined;
  }
  const [first = '', second, third, extra] = phrase.split(' ');
  if (!second) return first === 'muoi' ? 10 : units.get(first);
  if (first === 'muoi' && !third && units.has(second))
    return 10 + units.get(second)!;
  if (!extra && second === 'muoi' && (!third || units.has(third))) {
    const count =
      (units.get(first) ?? 0) * 10 + (third ? (units.get(third) ?? 0) : 0);
    if (count >= 20 && validCount(count)) return count;
  }
}

const matchRank = { matched: 2, ambiguous: 1, unknown: 0 };

function confidence({ candidates, score, match }: Detection): number {
  const value = candidates[0]?.similarity ?? (match === 'unknown' ? 0 : score);
  return Number.isFinite(value) ? Math.max(0, Math.min(1, value)) : 0;
}

export function useLiveAgent({ scan, onSelectCount }: LiveAgentOptions) {
  const scanId = scan?.id;
  const first = scan?.detections[0];
  const needsCount = Boolean(
    scan &&
    (scan.detections.length > 1 || (first && first.match !== 'matched')),
  );
  const name = first?.candidates[0]?.name?.trim();
  const detectedSummary =
    first && !needsCount
      ? `Đã nhận diện 1 sản phẩm${name ? ` ${name}` : ''}.`
      : null;
  const scene = useMemo(() => {
    const message: LiveAgentMessage | null = needsCount
      ? { kind: 'ask_count', text: COUNT_PROMPT, autoDismiss: false }
      : detectedSummary
        ? { kind: 'reply', text: detectedSummary, autoDismiss: true }
        : null;
    return { scanId, message, isSpeaking: needsCount };
  }, [detectedSummary, needsCount, scanId]);
  const [display, setDisplay] = useState(() => ({ ...scene, scene }));
  if (display.scene !== scene) setDisplay({ ...scene, scene });

  const currentMessage = useRef(scene.message);
  const request = useRef<AbortController | null>(null);
  const thread = useRef<LiveChatThread | undefined>(undefined);
  const speech = useRef<object | null>(null);

  const show = useCallback(
    (next: LiveAgentMessage | null, isSpeaking?: boolean) => {
      currentMessage.current = next;
      setDisplay((current) => ({
        ...current,
        message: next,
        isSpeaking: isSpeaking ?? current.isSpeaking,
      }));
    },
    [],
  );

  const stopWork = useCallback(() => {
    request.current?.abort();
    request.current = null;
    if (speech.current) {
      speech.current = null;
      stopSpeech();
    }
  }, []);

  const dismiss = useCallback(() => {
    stopWork();
    show(null, false);
  }, [show, stopWork]);

  const speak = useCallback((text: string) => {
    const turn = {};
    speech.current = turn;
    speakVietnamese(text, () => {
      if (speech.current !== turn) return;
      speech.current = null;
      setDisplay((current) => ({ ...current, isSpeaking: false }));
    });
  }, []);

  useEffect(() => {
    currentMessage.current = scene.message;
    if (scene.message?.kind === 'ask_count') speak(scene.message.text);
    return stopWork;
  }, [scene, speak, stopWork]);

  const message = display.message;
  useEffect(() => {
    if (!message?.autoDismiss) return;
    const timer = setTimeout(() => {
      if (currentMessage.current === message) show(null);
    }, LIVE_AGENT_REPLY_MS);
    return () => clearTimeout(timer);
  }, [message, show]);

  const choose = useCallback(
    (count: number, source: LiveCountSource) => {
      const active = currentMessage.current;
      if (!scan || active?.kind !== 'ask_count' || !validCount(count))
        return false;

      const ranked = [...scan.detections].sort(
        (a, b) =>
          confidence(b) - confidence(a) ||
          matchRank[b.match] - matchRank[a.match],
      );
      const selected =
        source === 'tap' && count === LIVE_AGENT_COUNT_PILL_MAX
          ? ranked
          : ranked.slice(0, count);
      dismiss();
      onSelectCount(selected, source, count);
      return true;
    },
    [dismiss, onSelectCount, scan],
  );

  const selectCount = useCallback(
    (count: number) => choose(count, 'tap'),
    [choose],
  );

  const submitUtterance = useCallback(
    (utterance: string) => {
      const content = utterance.trim();
      if (!content) return false;
      // Consume recognition emitted during playback, including before React renders isSpeaking.
      if (speech.current) return true;
      const count = spokenCount(content);
      if (count !== undefined && choose(count, 'voice')) return true;

      request.current?.abort();
      const controller = new AbortController();
      request.current = controller;
      const signal = controller.signal;
      const input = {
        content,
        language: 'vi' as const,
        scan_id: scanId,
        detection_count: scan?.detections.length,
        detections: scan?.detections.slice(0, MAX_COUNT).map((detection) => ({
          detection_id: detection.id,
          match_class: detection.match,
          confidence: confidence(detection),
          name:
            detection.match === 'unknown'
              ? undefined
              : detection.candidates[0]?.name?.slice(0, 80),
        })),
      };
      void (async () => {
        try {
          const reply = await sendLiveChat(input, thread, signal);
          if (signal.aborted) return;
          const text = reply.card?.prompt || reply.text || reply.speech;
          if (!text) throw new Error('Empty assistant reply');
          const asksCount =
            !!scan &&
            (reply.card?.kind === 'ask_count' ||
              currentMessage.current?.kind === 'ask_count');
          show(
            asksCount
              ? {
                  kind: 'ask_count',
                  text: COUNT_PROMPT,
                  autoDismiss: false,
                  reply: reply.card?.kind === 'ask_count' ? undefined : text,
                }
              : {
                  kind: 'reply',
                  text,
                  autoDismiss: reply.card?.auto_dismiss ?? true,
                },
            true,
          );
          speak(reply.card?.tts_reply || reply.speech || reply.text || text);
        } catch {
          if (signal.aborted || currentMessage.current?.kind === 'ask_count')
            return;
          show({ kind: 'reply', text: CHAT_UNAVAILABLE, autoDismiss: true });
        } finally {
          if (request.current === controller) request.current = null;
        }
      })();
      return true;
    },
    [choose, scan, scanId, show, speak],
  );

  return {
    message,
    submitUtterance,
    selectCount,
    dismiss,
    isSpeaking: display.isSpeaking,
  };
}
