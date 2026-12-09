import { useEffect, useRef, useState } from 'react';

import { fill, useT } from '@/lib/i18n';

import type { ClientFeedbackEvent } from './liveMode';
import { strings } from './strings';

export function useLiveCameraUndo(
  emitFeedback: (event: ClientFeedbackEvent) => Promise<string | undefined>,
) {
  const t = useT(strings);
  const [undo, setUndo] = useState<{
    message: string;
    restore: () => void;
    event: ClientFeedbackEvent;
    removed?: Promise<string | undefined>;
  }>();
  const undoTimer = useRef<ReturnType<typeof setTimeout>>(undefined);
  useEffect(() => () => clearTimeout(undoTimer.current), []);
  const offerUndo = (
    message: string,
    restore: () => void,
    event: ClientFeedbackEvent,
    removed?: Promise<string | undefined>,
  ) => {
    clearTimeout(undoTimer.current);
    setUndo({ message, event, restore, removed });
    undoTimer.current = setTimeout(() => setUndo(undefined), 5000);
  };
  /**
   * Runs a removal, then offers a 5 s one-tap undo. `apply` returns the exact
   * inverse of what it removed (never a snapshot, so later scans survive) and
   * the pending `remove_fp` event id the undo must target.
   */
  const removeWithUndo = (
    name: string,
    apply: () => {
      restore: () => void;
      removed?: Promise<string | undefined>;
    },
    event?: ClientFeedbackEvent,
  ) => {
    const { restore, removed } = apply();
    offerUndo(
      fill(t('segmentRemoved'), { name }),
      restore,
      { type: 'undo', source: 'ui_list', ...event },
      removed,
    );
  };
  const runUndo = () => {
    if (!undo) return;
    clearTimeout(undoTimer.current);
    undo.restore();
    const { event, removed } = undo;
    setUndo(undefined);
    void (removed ?? Promise.resolve(undefined)).then((targetEventId) =>
      emitFeedback({ ...event, ...(targetEventId && { targetEventId }) }),
    );
  };
  return { undo, runUndo, removeWithUndo, offerUndo };
}
