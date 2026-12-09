import { useEffect, useRef, useState } from 'react';

import type { ClientFeedbackEvent } from './liveMode';

export function useLiveCameraUndo(
  emitFeedback: (event: ClientFeedbackEvent) => Promise<string | undefined>,
) {
  const [undo, setUndo] = useState<{
    message: string;
    restore: () => void;
    event: ClientFeedbackEvent;
    removed?: Promise<string | undefined>;
  }>();
  const undoTimer = useRef<ReturnType<typeof setTimeout>>(undefined);
  useEffect(() => () => clearTimeout(undoTimer.current), []);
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
    clearTimeout(undoTimer.current);
    setUndo({
      message: `Đã bỏ ${name}`,
      event: { type: 'undo', source: 'ui_list', ...event },
      restore,
      removed,
    });
    undoTimer.current = setTimeout(() => setUndo(undefined), 5000);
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
  return { undo, runUndo, removeWithUndo };
}
