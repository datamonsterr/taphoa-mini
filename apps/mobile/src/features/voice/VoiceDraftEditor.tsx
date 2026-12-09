import type { ComponentProps } from 'react';

import { CatalogSearch } from './CatalogSearch';
import { DraftView } from './DraftView';
import { PriceEditor } from './PriceEditor';

/** Which sub-view of the draft is open: a price keypad, or the catalog search for one line. */
export type Editing = { kind: 'price' | 'search'; id: string } | null;

export function VoiceDraftEditor({
  draft,
  dispatch,
  editing,
  setEditing,
  ...draftViewProps
}: ComponentProps<typeof DraftView> & {
  editing: Editing;
  setEditing: (editing: Editing) => void;
}) {
  const editedLine = editing
    ? draft?.lines.find((l) => l.id === editing.id)
    : undefined;
  if (editing?.kind === 'price' && editedLine)
    return (
      <PriceEditor
        name={editedLine.product?.name || editedLine.spoken}
        initial={editedLine.unitPrice}
        onCancel={() => setEditing(null)}
        onSave={(price) => {
          dispatch({ type: 'price', id: editedLine.id, price });
          setEditing(null);
        }}
      />
    );
  if (editing?.kind === 'search' && editedLine)
    return (
      <CatalogSearch
        initialQuery={editedLine.spoken}
        onPick={(product) => {
          dispatch({ type: 'resolve', id: editedLine.id, product });
          setEditing(null);
        }}
      />
    );

  return <DraftView {...draftViewProps} draft={draft} dispatch={dispatch} />;
}
