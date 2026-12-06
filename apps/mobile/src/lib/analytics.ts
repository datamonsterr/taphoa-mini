import type { components } from '@taphoa/api-client';
import type { ClientFeedbackEvent } from '@/features/camera/liveMode';

export type NextStepKind =
  | 'receipt_detected'
  | 'unknown_product'
  | 'restock'
  | 'draft_receipts'
  | 'overdue_debts'
  | 'day_close'
  | 'review_queue'
  | 'digest'
  | 'setup'
  | 'margin_alert'
  | 'voice_sale';

export type SignInMethod = 'email_code' | 'google';

/** Where a voice sale started. */
export type VoiceEntry =
  | 'bubble'
  | 'tile'
  | 'shortcut'
  | 'control'
  | 'action_button'
  | 'siri'
  | 'longpress'
  | 'chip';

type AssistantStreamErrorCode =
  components['schemas']['AssistantStreamError']['code'];

/**
 * Product event properties supplied by the app. The provider registers common
 * properties (member_id, role, environment, app_version, language) and the store
 * group; the sink forwards event properties unchanged. Props must never carry
 * names, emails, phone numbers, bank numbers, tokens, or OCR text.
 */
export type AppEventProps = {
  $screen: { $screen_name: string };
  signed_in: { method: SignInMethod };
  signed_out: { method: SignInMethod };
  account_switched: { with_pin: boolean };
  assistant_opened: {
    entry: 'button' | 'chip' | 'receipt' | 'digest' | 'push';
  };
  assistant_message_sent: { input: 'text' | 'voice'; thread_turn: number };
  assistant_reply_received: {
    latency_ms: number;
    tools_count: number;
    error_code: AssistantStreamErrorCode | null;
  };
  assistant_feedback_given: { rating: 'up' | 'down' };
  next_step_shown: { kind: NextStepKind; position: number };
  next_step_tapped: { kind: NextStepKind; position: number };
  digest_opened: { entry: 'card' | 'push' };
  voice_input_used: {
    duration_ms: number;
    language: 'vi-VN' | 'en-US';
    ok: boolean;
    engine: 'device' | 'server';
  };
  voice_setup_completed: {
    platform: 'android' | 'ios';
    kind: 'bubble' | 'tile' | 'control' | 'action_button' | 'siri';
  };
  voice_sale_started: { entry: VoiceEntry };
  voice_sale_confirmed: {
    edited: boolean;
    line_count: number;
    payment_method: 'cash' | 'transfer' | 'credit';
    total: number;
  };
  voice_sale_abandoned: { stage: 'listening' | 'draft' | 'pay' };
  /** Gate C1: shutter press to saved product, one-trip enrollment only. */
  one_trip_enrollment_completed: {
    duration_ms: number;
    shot_count: number;
    voice_used: boolean;
  };
  'enroll.video_completed': {
    duration_ms: number;
    keyframe_count: number;
    capture_ms: number;
    voice_used: boolean;
  };
  /** Gate C3: shutter press to scan result (or error) on the camera screen. */
  scan_tap_to_result: {
    duration_ms: number;
    ok: boolean;
    detection_count: number;
  };
  live_camera_feedback: ClientFeedbackEvent;
};

export type AppEventName = keyof AppEventProps;

export interface AnalyticsSink {
  capture<E extends AppEventName>(event: E, props: AppEventProps[E]): void;
}

const noopSink: AnalyticsSink = { capture: () => {} };
let currentSink: AnalyticsSink = noopSink;

type QueuedEvent = {
  event: AppEventName;
  props: AppEventProps[AppEventName];
};

const MAX_QUEUED_EVENTS = 200;
const queuedEvents: QueuedEvent[] = [];

export function setAnalyticsSink(sink: AnalyticsSink | null): void {
  currentSink = sink ?? noopSink;
  if (sink) {
    const drained = queuedEvents.splice(0, queuedEvents.length);
    for (const item of drained) {
      try {
        sink.capture(item.event, item.props);
      } catch {
        // Analytics must never interrupt the app's user-facing flow.
      }
    }
  } else {
    queuedEvents.length = 0;
  }
}

export function capture<E extends AppEventName>(
  event: E,
  props: AppEventProps[E],
): void {
  try {
    if (currentSink === noopSink) {
      if (queuedEvents.length < MAX_QUEUED_EVENTS) {
        queuedEvents.push({ event, props });
      }
      return;
    }
    currentSink.capture(event, props);
  } catch {
    // Analytics must never interrupt the app's user-facing flow.
  }
}
