import { useSuspenseQuery } from "@tanstack/react-query";

import { Button } from "@protolabsai/ui/primitives";
import { PanelHeader } from "@protolabsai/ui/navigation";
import { subagentsQuery } from "../lib/queries";
import { InfoButton } from "../settings/InfoButton";
import { useUI } from "../state/uiStore";
import { StagePanel } from "./ErrorBoundary";
import { StatusPill } from "./StatusPill";

// Runtime → Subagents: the delegate roster the lead agent can fan work out to,
// with each one's tools, turn budget, and (if pinned) model override.

function SubagentsBody() {
  const { data } = useSuspenseQuery(subagentsQuery());
  const subagents = data.subagents;
  const openGlobalSettings = useUI((s) => s.openGlobalSettings);

  return (
    <>
      <PanelHeader
        title="Helper agents"
        kicker={`Choose the models for this agent's built-in helpers. · ${subagents.length} helper agent${subagents.length === 1 ? "" : "s"}`}
      />
      <div className="stage-body">
        <div className="subagent-list">
          {subagents.length === 0 ? (
            <div>
              <p>No helper agents yet.</p>
              <Button size="sm" variant="ghost" onClick={() => openGlobalSettings("model")}>
                Open Model settings
              </Button>
            </div>
          ) : null}
          {subagents.map((subagent) => (
            <div className="subagent-row" key={subagent.name}>
              <div>
                <strong>{subagent.name}</strong>
                <span className="subagent-desc">{subagent.description}</span>
              </div>
              <InfoButton label={subagent.name}>
                {`${subagent.tools.length ? `Tools: ${subagent.tools.join(", ")}.` : "No tools."} Up to ${subagent.max_turns} turns per task.`}
              </InfoButton>
              <StatusPill label={subagent.enabled ? "On" : "Off"} tone={subagent.enabled ? "success" : "muted"} />
              <Button size="sm" variant="ghost" onClick={() => openGlobalSettings("model")}>
                Choose model
              </Button>
            </div>
          ))}
        </div>
      </div>
    </>
  );
}

export function SubagentsPanel() {
  return (
    <StagePanel label="subagents">
      <SubagentsBody />
    </StagePanel>
  );
}
