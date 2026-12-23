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
// Only the journal's before-shot corresponds to a known version (Original). Its after-shot
// can't stand in for any saved version. Skip the read entirely for metadata-only lists.
export function useComparisonFrames(set: VariationSet | null): string[] | null {
  const { sessionId, turn, row, variants = [] } = set ?? {};
  const missing = variants.filter(v => !v.screenshot?.trim());
  const needBefore = missing.length === 1 && missing[0].id === ORIGINAL &&
    Boolean(row?.project && row.preview && !row.undone_paths.length);
  const shots = useQuery({
    queryKey: ["fs-undo-preview", sessionId, turn],
    queryFn: () => api.fsUndoPreview(sessionId!, turn!),
    enabled: needBefore,
    retry: false,
    staleTime: Infinity,
  });
  if (!set) return null;
  const before = needBefore && shots.isSuccess ? shots.data.before?.trim() : undefined;
  const frames = variants.map(v => v.screenshot?.trim() || before || "");
  return frames.every(Boolean) ? frames : null;
}

export function PreviewCompare({ set, frames }: { set: VariationSet; frames: string[] }) {
  const qc = useQueryClient();
  const { variants, index, pending, outcome } = set;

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
                  src={frames[i]}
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
