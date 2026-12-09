export type Phase =
  | 'listening'
  | 'understanding'
  | 'draft'
  | 'noSpeech'
  | 'quota'
  | 'fallback'
  | 'chat'
  | 'permission'
  | 'error'
  | 'search'
  | 'done';

export const HEIGHTS: Record<Phase, number> = {
  listening: 488,
  understanding: 420,
  draft: 724,
  noSpeech: 420,
  quota: 420,
  fallback: 520,
  chat: 420,
  permission: 420,
  error: 420,
  search: 620,
  done: 420,
};
