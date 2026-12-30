import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useToast } from "@protolabsai/ui/overlays";

import { api } from "../lib/api";
import { errMsg } from "../lib/format";
import { SURFACE_SWAP_RESTART, uninstallToast } from "./installed";
import { invalidateChatCommands, queryKeys, runtimeStatusQuery } from "../lib/queries";

// A plugin the actions target — just its id (for the API) + name (for the toast).
export type PluginRef = { id: string; name: string };

// The ONE post-mutation refresh for anything that changes the installed-plugin set
// (install / update / uninstall / sync). Invalidates: runtime (the rail icons + the
// loaded set), the installed inventory (removable list), the freshness poll, the
// settings schema — a new/removed plugin changes which config fields exist (#1423),
// and a stale schema renders a freshly installed plugin's Configure dialog empty
// until a page refresh (#1643) — and the chat slash commands, since a plugin's
// `register_chat_command` tokens are served live from the registry the hot-reload
// just rebuilt (#3283). Every install path must call this (or invalidate the same
// keys); keeping it in one place is the fix for that class of bug.
export function usePluginRefresh() {
  const qc = useQueryClient();
  return () => {
    qc.invalidateQueries({ queryKey: runtimeStatusQuery().queryKey });
    qc.invalidateQueries({ queryKey: queryKeys.installedPlugins });
    qc.invalidateQueries({ queryKey: queryKeys.pluginUpdates });
    qc.invalidateQueries({ queryKey: queryKeys.settings });
    invalidateChatCommands(qc);
  };
}

/** What an update did. New commits can land without a new version, so say so. */
export function updateToast(
  name: string,
  res: { version?: string; previous_version?: string | null; reloaded: boolean; restart_recommended: boolean },
) {
  const same = res.version && res.version === res.previous_version;
  const what = same ? `${name} has the newest code. Its version is still v${res.version}` : `${name}${res.version ? ` to v${res.version}` : ""}`;
  return {
    title: "Plugin updated",
    message: res.restart_recommended ? `${what}. ${SURFACE_SWAP_RESTART}` : `${what}${res.reloaded ? " (hot-reloaded)" : ""}.`,
  };
}

// Shared update + uninstall mutations for a single plugin (#1521 / #1522, ADR 0027).
// Used by BOTH the Plugins manager rows (PluginsSurface) and the rail context-menu
// actions (PluginRailManage), so the toast copy + query-refresh are identical wherever
// a plugin is updated/removed.
export function usePluginManage() {
  const toast = useToast();
  const refreshAll = usePluginRefresh();

  // Pull the latest code at the plugin's recorded ref + hot-reload (same path as enable).
  const update = useMutation({
    mutationFn: (p: PluginRef) => api.updatePlugin(p.id),
    onSuccess: (res, p) => {
      refreshAll();
      const { title, message } = updateToast(p.name, res);
      toast({ tone: res.restart_recommended ? "info" : "success", title, message });
    },
    onError: (err: unknown, p) => toast({ tone: "error", title: "Couldn't update plugin", message: `${p.name}: ${errMsg(err)}` }),
  });

  // Uninstall (DELETE) — removes the code + plugins.lock / enabled refs. Refused
  // server-side for in-tree built-ins, so callers only offer it for writable-dir plugins.
  const remove = useMutation({
    mutationFn: (p: PluginRef) => api.uninstallPlugin(p.id),
    onSuccess: (res, p) => {
      refreshAll();
      // A plugin that now ships with protoAgent: only its ignored old copy went and the
      // built-in keeps running — say that, not "removed".
      const { title, message } = uninstallToast(p.name, res);
      toast({ tone: res?.superseded_by_bundled || res?.restart_recommended ? "info" : "success", title, message });
    },
    onError: (err: unknown, p) => toast({ tone: "error", title: "Couldn't uninstall plugin", message: `${p.name}: ${errMsg(err)}` }),
  });

  return { update, remove };
}
