import { Alert } from "@protolabsai/ui/data";
import { useToast } from "@protolabsai/ui/overlays";
import { Badge, Button } from "@protolabsai/ui/primitives";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { RefreshCw } from "lucide-react";

import { TestConnectionButton } from "../app/ui-kit";
import { api } from "../lib/api";
import { errMsg, localStamp } from "../lib/format";
import { queryKeys, secretsStatusQuery } from "../lib/queries";
import type { SecretsTestOverrides } from "../lib/types";
import { InfoButton } from "./InfoButton";
import { SettingsCategoryPanel } from "./SettingsCategory";

// The server's SecretsTestRequest fields (operator_api/secrets_routes.py). Only these ride
// along on a Test connection; the other `secrets_manager.*` knobs (enabled, refresh_seconds,
// required, override_env) aren't test parameters.
const TEST_FIELDS = new Set<keyof SecretsTestOverrides>([
  "provider", "host", "project_id", "environment", "path", "recursive", "client_id", "client_secret", "timeout_seconds",
]);

// Map the panel's current `secrets_manager.*` field keys (dotted config paths) to the test
// route's field names (#4702). The schema keys are flat (`secrets_manager.client_id`), so the
// final path segment IS the request field name — taking the last segment also survives a
// nested credential key (`secrets_manager.auth.client_id` → `client_id`). `api.secretsTest`
// drops blanks and the redacted placeholder, so pass the raw form values straight through.
export function secretsTestOverrides(values: Record<string, unknown>): SecretsTestOverrides {
  const out: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(values)) {
    if (!key.startsWith("secrets_manager.")) continue;
    const short = key.split(".").pop() as keyof SecretsTestOverrides;
    if (TEST_FIELDS.has(short)) out[short] = value;
  }
  return out as SecretsTestOverrides;
}

// Settings ▸ Secrets (ADR 0080): the schema-driven `secrets_manager.*` fields plus a
// live status/actions card over /api/secrets/{status,sync,test}. The card rides the
// SettingsCategoryPanel `footer` seam so fields + status share ONE stage panel (two
// stacked panels split 50/50 and read as two surfaces — ADR 0048 §3.1). The footer is a
// render function so the status card's Test connection can probe the operator's unsaved
// field edits, not just the saved config (#4702).
export function SecretsPanel() {
  return (
    <SettingsCategoryPanel
      category="Secrets"
      title="Secrets"
      footer={({ dirty, values, setValue }) => (
        <SecretsStatusCard
          overrides={secretsTestOverrides(values)}
          formEnabled={values["secrets_manager.enabled"]}
          preferManagerPending={dirty[OVERRIDE_ENV] === true}
          preferManager={() => setValue(OVERRIDE_ENV, true)}
        />
      )}
    />
  );
}

// "Prefer the manager's values" — the alert's one-click fix flips this in the draft only.
const OVERRIDE_ENV = "secrets_manager.override_env";

// Plain-words count: "1 key" / "2 keys".
const keys = (n: number) => `${n} ${n === 1 ? "key" : "keys"}`;
const UNREACHABLE = "Couldn't reach the secrets manager.";

function SecretsStatusCard({ overrides, formEnabled, preferManagerPending = false, preferManager }: {
  overrides: SecretsTestOverrides;
  formEnabled: unknown;
  preferManagerPending?: boolean;
  preferManager?: () => void;
}) {
  const toast = useToast();
  const queryClient = useQueryClient();
  const { data: status, isError } = useQuery(secretsStatusQuery());

  const sync = useMutation({
    mutationFn: () => api.secretsSync(),
    onSuccess: (s) => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.secretsStatus });
      if (s.ok) toast({ tone: "success", title: "Secrets synced", message: `${keys(s.applied)} loaded from ${s.provider}.` });
      else toast({ tone: "error", title: "Sync failed", message: s.error || s.error_kind || UNREACHABLE });
    },
    onError: (e) => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.secretsStatus });
      toast({ tone: "error", title: "Sync failed", message: errMsg(e) });
    },
  });

  const test = useMutation({
    mutationFn: () => api.secretsTest(overrides),
    onSuccess: (r) => {
      if (r.ok) toast({ tone: "success", title: "Connection OK", message: `${keys(r.count)} found.` });
      else toast({ tone: "error", title: "Connection failed", message: r.error || r.error_kind || UNREACHABLE });
    },
    onError: (e) => toast({ tone: "error", title: "Connection failed", message: errMsg(e) }),
  });

  // A failed status query must not silently drop the card — say so instead. The saved
  // `enabled` flag is unknown here, so only the form's explicit "off" hides the error.
  if (isError) {
    if (formEnabled === false) return null;
    return (
      <div className="secrets-status" data-testid="secrets-status">
        <Alert status="error">Couldn't load the secrets manager's status. Check that this agent is running.</Alert>
      </div>
    );
  }
  // The whole card stays hidden until the manager is on (saved and applied).
  if (!status || !status.enabled) return null;

  const shadowed = status.shadowed.length;
  return (
    <div className="secrets-status" data-testid="secrets-status">
      <div className="secrets-status-head">
        <span className="settings-group-head">
          Manager status
          {status.ok ? (
            <Badge status="success">connected</Badge>
          ) : (
            <Badge status="warning">{status.error_kind || "error"}</Badge>
          )}
        </span>
        <div className="secrets-status-actions">
          <TestConnectionButton onClick={() => test.mutate()} pending={test.isPending} />
          <Button
            type="button"
            variant="ghost"
            onClick={() => sync.mutate()}
            loading={sync.isPending}
            disabled={!status.enabled}
            title="Fetch from the manager and re-apply now"
          >
            {sync.isPending ? null : <RefreshCw size={15} />}
            Sync now
          </Button>
        </div>
      </div>
      {!status.ok && status.error ? <Alert status="error">{status.error}</Alert> : null}
      {shadowed > 0 ? (
        <Alert status="warning">
          {shadowed} {shadowed === 1 ? "key is" : "keys are"} already set on this computer, so the manager's values
          aren't used.
          <InfoButton label="keys already set on this computer">
            <div className="secrets-status-vars">
              {status.shadowed.map((v) => (
                <code key={v}>{v}</code>
              ))}
            </div>
            Turn on “Prefer the manager's values” to use the manager's values instead.
          </InfoButton>
          {/* Draft-only, like Usage & cost's "Turn on…": nothing saves until Save & apply. */}
          {preferManagerPending ? (
            <> Press Save &amp; apply to use the manager's values.</>
          ) : preferManager ? (
            <Button type="button" variant="ghost" size="sm" onClick={preferManager}>
              Use the manager's values
            </Button>
          ) : null}
        </Alert>
      ) : null}
      <div className="secrets-status-meta">
        {status.applied === 0 ? (
          "No keys loaded yet."
        ) : (
          <>
            {status.applied === 1 ? "1 key from the manager" : `${status.applied} keys from the manager`}
            {status.fetched_at ? ` · last checked ${localStamp(status.fetched_at)}` : ""}
            {status.refresh_seconds > 0
              ? ` · checks every ${status.refresh_seconds} ${status.refresh_seconds === 1 ? "second" : "seconds"}`
              : " · checks at startup only"}
          </>
        )}
        {status.vars.length > 0 ? (
          <InfoButton label="Keys from the manager">
            <div className="secrets-status-vars">
              {status.vars.map((v) => (
                <code key={v}>{v}</code>
              ))}
            </div>
          </InfoButton>
        ) : null}
      </div>
    </div>
  );
}
