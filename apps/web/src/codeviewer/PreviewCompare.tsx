import { Alert, ImageThumb } from "@protolabsai/ui/data";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { api } from "../lib/api";
import { flipVariation, ORIGINAL, variantName, type VariationSet } from "../chat/variations";
import "../chat/variations.css";

// Compare (docs/design/engineer-workspace.md §4.8, Josh's decision 4): at FULL width only, the
// Preview shows every version of the set side by side as a grid of frames. Each cell is a DS
// `ImageThumb` labelled "3 · Bigger call to action"; choosing one flips to it through the same
// switch route as the chat's variations row (shared state in chat/variations.ts). The selected
// cell has the thumb's accent border, keyboard focus the DS ring.
//
// Screenshots: the journal holds one Preview pair per turn (GET /api/fs/undo/preview), whose
// `before` is the pre-turn page, i.e. "Original". The variations routes serve no per-version
// shot yet, so the other cells show the thumb's empty frame and their label.

export function PreviewCompare({ set }: { set: VariationSet }) {
  const qc = useQueryClient();
  const { sessionId, turn, row, variants, index, pending, outcome } = set;
  // The same query (key and all) the chat's turn result reads.
  const shots = useQuery({
    queryKey: ["fs-undo-preview", sessionId, turn],
    queryFn: () => api.fsUndoPreview(sessionId, turn),
    enabled: Boolean(row.project && row.preview) && row.undone_paths.length === 0,
    retry: false,
    staleTime: Infinity,
  });
  const before = shots.data?.before ?? undefined;

  return (
    <div className="preview-compare-wrap" data-testid="preview-compare">
      {outcome?.kind === "conflict" ? (
        <Alert status="warning" title="Can't switch: files changed after this turn.">
          <p className="variations-row__alert-text">Switching would overwrite that later change. Nothing was changed.</p>
          <ul className="variations-row__conflicts" aria-label="Conflicting files">
            {outcome.conflicts.map((c) => (
              <li key={c.path} className="variations-row__path" title={c.reason}>{c.path}</li>
            ))}
          </ul>
        </Alert>
      ) : null}
      <ul className="preview-compare" aria-label="Compare variations">
        {variants.map((v, i) => {
          const label = `${i + 1} · ${variantName(v, i)}`;
          return (
            <li key={v.id}>
              <figure className="preview-compare__cell">
                <ImageThumb
                  src={v.id === ORIGINAL ? before : undefined}
                  alt={label}
                  selected={i === index}
                  onSelect={() => {
                    if (i !== index && !pending) void flipVariation(qc, set, v.id);
                  }}
                />
                <figcaption aria-hidden>{label}</figcaption>
              </figure>
            </li>
          );
        })}
      </ul>
    </div>
  );
}
