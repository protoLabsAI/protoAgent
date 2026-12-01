import { Popover } from "@protolabsai/ui/overlays";
import { Info } from "lucide-react";
import { useId, useRef, useState, type ReactNode } from "react";

export function InfoButton({ label, children }: { label: string; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const ref = useRef<HTMLButtonElement>(null);
  return <Popover open={open} onOpenChange={(next) => { setOpen(next); if (!next) ref.current?.focus(); }}
    side="bottom" align="start"
    trigger={<button ref={ref} type="button" className="pl-btn pl-btn--ghost pl-btn--sm"
      aria-label={`More about ${label}`} aria-expanded={open} aria-controls={id}>
      <Info size={14} aria-hidden />
    </button>}>
    <div id={id}>{children}</div>
  </Popover>;
}
