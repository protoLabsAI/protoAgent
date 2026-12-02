import { DropdownSelect, Input, Textarea } from "@protolabsai/ui/forms";
import { Badge, Button } from "@protolabsai/ui/primitives";
import { ConfirmDialog, useToast } from "@protolabsai/ui/overlays";
import { useMutation, useQueryClient, useSuspenseQuery } from "@tanstack/react-query";
import { useState } from "react";
import { ArrowDownFromLine, ArrowUpToLine, Boxes, Library, Plus, Share2, Trash2 } from "lucide-react";

import { PanelHeader, Tabs } from "@protolabsai/ui/navigation";
import { runtimeStatusQuery } from "../lib/queries";
import { StagePanel } from "./ErrorBoundary";
import { StatusPill } from "./StatusPill";
import { McpCatalogDialog } from "./McpCatalogDialog";
import { NodeRuntimeCard } from "./NodeRuntimeCard";
import { QuickSetting } from "../settings/QuickSetting";
import { api } from "../lib/api";
import { errMsg } from "../lib/format";

type McpServer = { name: string; transport: string; tool_count: number; tier?: "commons" | "private" | "managed" | null };

// Agent → MCP: external Model Context Protocol servers whose tools are wired into
// the agent (namespaced <server>__<tool>). Add/remove here hot-reloads — the new
// server's tools wire in immediately, no restart.

type Transport = "stdio" | "http" | "sse";

function AddServerForm({ empty }: { empty: boolean }) {
  const qc = useQueryClient();
  const toast = useToast();
  const [open, setOpen] = useState(false);
  const [mode, setMode] = useState<"form" | "json">("form");
  const [name, setName] = useState("");
  const [transport, setTransport] = useState<Transport>("stdio");
  const [command, setCommand] = useState("");
  const [args, setArgs] = useState("");
  const [url, setUrl] = useState("");
  const [json, setJson] = useState("");

  const reset = () => {
    setName(""); setCommand(""); setArgs(""); setUrl(""); setTransport("stdio"); setJson("");
  };
  const onSuccess = (msg: string) => {
    qc.invalidateQueries({ queryKey: runtimeStatusQuery().queryKey });
    reset();
    setOpen(false);
    toast({ tone: "success", title: "Connector", message: msg });
  };
  const add = useMutation({
    mutationFn: () =>
      api.addMcpServer(transport === "stdio" ? { name, transport, command, args } : { name, transport, url }),
    onSuccess: (res) => onSuccess(`Connected ${res.name} — its tools are live.`),
    onError: (err: unknown) => toast({ tone: "error", title: "Couldn't add connector", message: errMsg(err) }),
  });
  const importJson = useMutation({
    mutationFn: () => api.importMcpServers(json),
    onSuccess: (res) => onSuccess(`Imported ${res.added.length} connector${res.added.length === 1 ? "" : "s"}: ${res.added.join(", ")}.`),
    onError: (err: unknown) => toast({ tone: "error", title: "Import failed", message: errMsg(err) }),
  });

  const formValid = name.trim() && (transport === "stdio" ? command.trim() : url.trim());
  const busy = add.isPending || importJson.isPending;

  if (!open) {
    return (
      <Button type="button" variant="ghost" onClick={() => setOpen(true)}>
        <Plus size={14} /> {empty ? "Add your own" : "Add connector"}
      </Button>
    );
  }
  return (
    <form
      className="mcp-add-form"
      onSubmit={(e) => {
        e.preventDefault();
        if (mode === "json") { if (json.trim()) importJson.mutate(); }
        else if (formValid) add.mutate();
      }}
    >
      <div className="mcp-add-modes">
        <Tabs
          variant="segmented"
          ariaLabel="Add-connector input mode"
          active={mode}
          onSelect={(t) => setMode(t as "form" | "json")}
          items={[
            { id: "form", label: "Form" },
            { id: "json", label: "Paste JSON" },
          ]}
        />
      </div>

      {mode === "json" ? (
        <Textarea
          className="playbook-search mcp-json"
          rows={8}
          placeholder={'Paste a connector config, e.g.\n{\n  "mcpServers": {\n    "filesystem": { "command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "/data"] }\n  }\n}'}
          value={json}
          onChange={(e) => setJson(e.target.value)}
        />
      ) : (
        <>
          <div className="mcp-add-row">
            <Input className="playbook-search" placeholder="name (e.g. echo)" value={name} onChange={(e) => setName(e.target.value)} />
            <DropdownSelect
              className="playbook-search"
              aria-label="Connector location"
              value={transport === "stdio" ? "stdio" : "http"}
              onValueChange={(v) => setTransport(v as Transport)}
              options={[
                { value: "stdio", label: "Runs on this computer" },
                { value: "http", label: "Web address" },
              ]}
            />
          </div>
          {transport === "stdio" ? (
            <div className="mcp-add-row">
              <Input className="playbook-search" placeholder="command (e.g. python)" value={command} onChange={(e) => setCommand(e.target.value)} />
              <Input className="playbook-search" placeholder="args (space-separated)" value={args} onChange={(e) => setArgs(e.target.value)} />
            </div>
          ) : (
            <Input className="playbook-search" placeholder="url (https://…)" value={url} onChange={(e) => setUrl(e.target.value)} />
          )}
          {transport !== "stdio" ? (
            <details>
              <summary>Advanced</summary>
              <label>
                Connection type
                <DropdownSelect
                  aria-label="Connection type"
                  value={transport}
                  onValueChange={(v) => setTransport(v as Transport)}
                  options={[
                    { value: "http", label: "Standard" },
                    { value: "sse", label: "Older connectors (SSE)" },
                  ]}
                />
              </label>
            </details>
          ) : null}
        </>
      )}

      <div className="mcp-add-actions">
        <Button type="submit" variant="ghost" loading={busy} disabled={mode === "json" ? !json.trim() : !formValid}>
          {mode === "json" ? "Import" : "Connect"}
        </Button>
        <Button type="button" variant="ghost" onClick={() => { reset(); setOpen(false); }}>Cancel</Button>
      </div>
    </form>
  );
}

function McpBody() {
  const { data: runtime } = useSuspenseQuery(runtimeStatusQuery());
  const qc = useQueryClient();
  const toast = useToast();
  const [catalogOpen, setCatalogOpen] = useState(false);
  const [forgetPending, setForgetPending] = useState<McpServer | null>(null);
  const servers = (runtime.mcp?.servers ?? []) as McpServer[];
  // The agent participates in the box commons (mcp.scope: layered) when any server
  // carries a tier — then we surface tier badges + share/unshare (ADR 0041).
  const layered = servers.some((s) => s.tier);

  const remove = useMutation({
    mutationFn: (n: string) => api.removeMcpServer(n),
    onSuccess: (_res, n) => {
      qc.invalidateQueries({ queryKey: runtimeStatusQuery().queryKey });
      toast({ tone: "success", title: "Connector removed", message: `${n} is no longer wired in.` });
    },
    onError: (err: unknown, n) => toast({ tone: "error", title: "Couldn't remove connector", message: `${n}: ${errMsg(err)}` }),
  });
  const removingName = remove.isPending ? remove.variables : undefined;

  const promote = useMutation({
    mutationFn: (n: string) => api.promoteMcpServer(n),
    onSuccess: (_res, n) => {
      qc.invalidateQueries({ queryKey: runtimeStatusQuery().queryKey });
      toast({ tone: "success", title: "Shared", message: `Shared ${n} with every agent on this computer.` });
    },
    onError: (err: unknown, n) => toast({ tone: "error", title: "Couldn't share connector", message: `${n}: ${errMsg(err)}` }),
  });
  const forget = useMutation({
    mutationFn: (n: string) => api.forgetMcpServer(n),
    onSuccess: (_res, n) => {
      qc.invalidateQueries({ queryKey: runtimeStatusQuery().queryKey });
      toast({ tone: "success", title: "Unshared", message: `${n} is private to this agent again.` });
    },
    onError: (err: unknown, n) => toast({ tone: "error", title: "Couldn't unshare connector", message: `${n}: ${errMsg(err)}` }),
  });
  const busyName = promote.isPending ? promote.variables : forget.isPending ? forget.variables : undefined;

  return (
    <>
      <PanelHeader
        title="Connectors"
        kicker={`Outside apps that give the agent extra tools · ${servers.length} connector${servers.length === 1 ? "" : "s"}`}
      />
      <div className="stage-body">
        <NodeRuntimeCard />
        {!servers.length ? <h3>No connectors yet.</h3> : null}
        <div className="mcp-browse-row">
          <Button type="button" variant={servers.length ? "ghost" : "primary"} onClick={() => setCatalogOpen(true)} title="Add a connector from a curated list">
            <Boxes size={14} /> Browse connectors
          </Button>
          <QuickSetting keys={["mcp.scope"]} title="Sharing" label="Sharing" icon={<Share2 size={16} />} />
        </div>
        <AddServerForm empty={!servers.length} />
        <McpCatalogDialog open={catalogOpen} onClose={() => setCatalogOpen(false)} />
        <div className="table-list">
          {servers.length ? (
            servers.map((server) => (
              <div className="table-row" key={server.name}>
                <span className="mcp-server-name">
                  {layered && server.tier === "commons" ? (
                    <span title="Shared with every agent on this computer">
                      <Badge status="neutral"><Library size={12} /> Shared</Badge>
                    </span>
                  ) : layered && server.tier === "private" ? (
                    <span title="Private to this agent — share to run it on every agent on this computer">
                      <Badge status="neutral">private</Badge>
                    </span>
                  ) : null}
                  {server.name}
                </span>
                <div className="plugin-row-actions">
                  <StatusPill label={`${server.tool_count} tool${server.tool_count === 1 ? "" : "s"}`} tone="success" />
                  {layered && server.tier === "private" ? (
                    <Button type="button" variant="ghost" loading={busyName === server.name}
                      onClick={() => promote.mutate(server.name)}
                      title="Shared with every agent on this computer" aria-label={`share ${server.name}`}
                    >
                      {busyName === server.name ? null : <ArrowUpToLine size={14} />} Share
                    </Button>
                  ) : null}
                  {layered && server.tier === "commons" ? (
                    <Button type="button" variant="ghost" disabled={busyName === server.name}
                      onClick={() => setForgetPending(server)}
                      title="Shared with every agent on this computer" aria-label={`unshare ${server.name}`}
                    >
                      <ArrowDownFromLine size={14} /> Shared
                    </Button>
                  ) : null}
                  <Button type="button"
                    variant="ghost"
                    loading={removingName === server.name}
                    onClick={() => remove.mutate(server.name)}
                    title={`Remove ${server.name}`}
                  >
                    {removingName === server.name ? null : <Trash2 size={14} />}
                  </Button>
                </div>
              </div>
            ))
          ) : (
            <div className="table-row">
              <StatusPill label={runtime.mcp?.enabled ? "enabled" : "off"} tone="muted" />
            </div>
          )}
        </div>
      </div>

      <ConfirmDialog
        open={forgetPending !== null}
        title={`Stop sharing ${forgetPending?.name ?? "connector"}?`}
        confirmLabel="Unshare"
        destructive
        onConfirm={() => { if (forgetPending) forget.mutate(forgetPending.name); setForgetPending(null); }}
        onClose={() => setForgetPending(null)}
      >
        {forgetPending
          ? `"${forgetPending.name}" will become private to this agent — no other agent on this computer will run it.`
          : undefined}
      </ConfirmDialog>
    </>
  );
}

export function McpPanel() {
  return (
    <StagePanel label="connectors">
      <McpBody />
    </StagePanel>
  );
}
