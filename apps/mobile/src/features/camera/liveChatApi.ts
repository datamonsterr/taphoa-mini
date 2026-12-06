import { apiFetch, getApiClient } from '@/lib/api/client';
import { bridgeUserId, currentStoreId } from '@/lib/api/clerkBridge';
import { unwrap } from '@/lib/api/errors';
import type { Detection } from '@/lib/api/types';

type LiveChatInput = {
  content: string;
  language: 'vi';
  scan_id?: string;
  detection_count?: number;
  detections?: {
    detection_id: string;
    match_class: Detection['match'];
    confidence: number;
    name?: string;
  }[];
};

type LiveCard = {
  kind: 'ask_count' | 'detected_list' | 'confirm';
  prompt: string;
  auto_dismiss?: boolean;
  tts_reply?: string;
};

type LiveChatReply = {
  text?: string;
  speech?: string;
  card?: LiveCard;
};

export type LiveChatThread = {
  id: string;
  store: string | null;
  user: string | null | undefined;
};

function record(value: unknown): Record<string, unknown> | undefined {
  if (typeof value === 'object' && value !== null)
    return value as Record<string, unknown>;
}

function textField(value: unknown): string | undefined {
  return (typeof value === 'string' && value.trim()) || undefined;
}

function readCard(value: unknown): LiveCard | undefined {
  const fields = record(value);
  if (!fields) return;
  const kind = fields.kind;
  if (kind !== 'ask_count' && kind !== 'detected_list' && kind !== 'confirm')
    return;
  const prompt = textField(fields.prompt);
  if (!prompt) return;
  return {
    kind,
    prompt,
    auto_dismiss:
      typeof fields.auto_dismiss === 'boolean'
        ? fields.auto_dismiss
        : undefined,
    tts_reply: textField(fields.tts_reply),
  };
}

function fallbackContent(input: LiveChatInput) {
  if (!input.scan_id) return input.content.slice(0, 4000);

  // Keep the stored turn under the thread endpoint's 4,000 character limit.
  const summary = {
    scan_id: input.scan_id,
    detection_count: input.detection_count,
  };
  const detail = JSON.stringify({
    ...summary,
    detections: input.detections?.slice(0, 10),
  });
  const context = detail.length <= 2500 ? detail : JSON.stringify(summary);
  return `${input.content.slice(0, 3950 - context.length)}\n\nLượt quét camera hiện tại: ${context}`;
}

export async function sendLiveChat(
  input: LiveChatInput,
  thread: { current: LiveChatThread | undefined },
  signal: AbortSignal,
): Promise<LiveChatReply> {
  const store = currentStoreId();
  const user = bridgeUserId();
  const ensureCurrent = () => {
    if (
      signal.aborted ||
      store !== currentStoreId() ||
      user !== bridgeUserId()
    ) {
      throw new Error('Assistant request ended');
    }
  };

  const api = getApiClient();
  let activeThread = thread.current;
  if (
    !activeThread ||
    activeThread.store !== store ||
    activeThread.user !== user
  ) {
    const response = await apiFetch('/v1/assistant/chat', {
      method: 'POST',
      headers: {
        Accept: 'application/json',
        'Content-Type': 'application/json',
        ...(store && { 'X-Store-Id': store }),
      },
      body: JSON.stringify(input),
      signal,
    });
    ensureCurrent();
    if (response.ok) {
      const reply = record(await response.json());
      ensureCurrent();
      return {
        text: textField(reply?.reply) ?? textField(reply?.content),
        speech: textField(reply?.tts_reply),
        card: readCard(reply?.live_card),
      };
    }
    if (response.status !== 404 && response.status !== 405)
      throw new Error(`Assistant HTTP ${response.status}`);

    // Reuse the fallback thread while the actor and store stay the same.
    const created = await unwrap(
      api.raw.POST('/v1/assistant/threads', {
        body: { title: 'Trợ lý camera', context: { screen: 'camera' } },
        signal,
      }),
    );
    ensureCurrent();
    activeThread = { id: created.id, store, user };
    thread.current = activeThread;
  }
  const turn = await api.sendAssistantMessage(
    activeThread.id,
    { content: fallbackContent(input), language: input.language },
    { signal },
  );
  if (!turn.events) throw new Error(`Assistant HTTP ${turn.response.status}`);

  let text = '';
  let card: LiveCard | undefined;
  for await (const event of turn.events) {
    if (event.event === 'message.delta') text += event.data.text;
    if (event.event === 'card')
      card = readCard(record(event.data)?.live_card ?? event.data) ?? card;
    if (event.event === 'action.proposed')
      card = readCard(record(event.data.payload)?.live_card) ?? card;
    if (event.event === 'error') throw new Error(event.data.code);
  }
  ensureCurrent();
  return { text: text.trim(), card };
}
