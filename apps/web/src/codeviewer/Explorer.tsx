import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowUp, ChevronRight, FileCode2, FilePlus2, Folder, RefreshCw, Search, X } from "lucide-react";
import { useEffect, useRef, useState } from "react";

import { FS_ROOTS_QUERY_KEY } from "../chat/useEditorLinker";
import { api } from "../lib/api";
import { closeBuffer, dirty, fileId, useBuffers, visit } from "./buffers";
import { diffQueryKey } from "./liveRefresh";
import { withOrigin } from "./open";
import { setDiffProject, showCodeRef, useCodeViewer, type CodeRef } from "./store";

export function FileTabs() {
  const current = useCodeViewer((s) => s.current);
  const { tabs, files } = useBuffers();
  const [closing, setClosing] = useState<string | null>(null);
  const active = useRef<HTMLButtonElement>(null);
  useEffect(() => { setClosing(null); if (current) visit(current); }, [current]);
  useEffect(() => { active.current?.scrollIntoView({ block: "nearest", inline: "nearest" }); }, [tabs, current]);

  function close(ref: CodeRef) {
    const id = fileId(ref);
    if (files[id]?.saving) return;
    if (dirty(files[id]) && closing !== id) {
      setClosing(id);
      return;
    }
    setClosing(null);
    closeBuffer(id);
    if (current && id === fileId(current)) {
      const next = useBuffers.getState().tabs.slice(-1)[0];
      if (next) showCodeRef({ ...next, source: "tab" });
      else useCodeViewer.setState({ current: null });
    }
  }

  if (!tabs.length) return null;
  return (
    <nav className="ide-tabs" aria-label="Open files">
      {tabs.map((ref) => {
        const id = fileId(ref);
        const selected = current && fileId(current) === id;
        const name = ref.path.split("/").pop();
        return (
          <div key={id} className={selected ? "is-current" : ""}>
            <button ref={selected ? active : null} title={`${ref.project}/${ref.path}`}
              aria-current={selected ? "page" : undefined}
              onClick={() => showCodeRef({ ...ref, source: "tab" })}>
              {dirty(files[id]) ? <span className="ide-dot" aria-label="Unsaved">●</span> : <FileCode2 size={13} />}
              {name}
            </button>
            {closing === id ? (
              <>
                <button disabled={files[id]?.saving} onClick={() => close(ref)}>Discard</button>
                <button onClick={() => setClosing(null)}>Cancel</button>
              </>
            ) : (
              <button aria-label={`Close ${ref.path}`} disabled={files[id]?.saving} onClick={() => close(ref)}><X size={13} /></button>
            )}
          </div>
        );
      })}
    </nav>
  );
}

export function Explorer() {
  const current = useCodeViewer((s) => s.current);
  const roots = useQuery({ queryKey: FS_ROOTS_QUERY_KEY, queryFn: () => api.fsRoots(), staleTime: 60_000 });
  const names = Object.keys(roots.data?.roots ?? {}).sort();
  const [selected, setSelected] = useState(current?.project);
  useEffect(() => { if (current) setSelected(current.project); }, [current]);
  const project = selected && names.includes(selected) ? selected : names[0];

  return (
    <aside className="ide-explorer" aria-label="Project explorer">
      {project ? (
        <>
          <select aria-label="Work folder" value={project} onChange={(e) => {
            setSelected(e.target.value);
            setDiffProject(e.target.value);
          }}>
            {names.map((name) => <option key={name}>{name}</option>)}
          </select>
          <FolderView key={project} project={project} />
        </>
      ) : <p>{roots.isPending ? "Loading projects…" : roots.error?.message ?? "Add a work folder in Filesystem settings."}</p>}
    </aside>
  );
}

function FolderView({ project }: { project: string }) {
  const current = useCodeViewer((s) => s.current);
  const qc = useQueryClient();
  const [folder, setFolder] = useState(() => current?.project === project
    ? current.path.split("/").slice(0, -1).join("/") || "." : ".");
  const [input, setInput] = useState("");
  const [query, setQuery] = useState("");
  const [name, setName] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [creating, setCreating] = useState(false);
  useEffect(() => {
    const timer = setTimeout(() => setQuery(input.trim()), 300);
    return () => clearTimeout(timer);
  }, [input]);
  const path = query ? "." : folder;
  const listing = useQuery({
    queryKey: ["code-explorer", project, path, query],
    queryFn: () => api.fsExplore(project, path, query),
    retry: false,
    gcTime: 30_000,
  });

  function open(path: string, line?: number) {
    showCodeRef(withOrigin<CodeRef>({ project, path, line, source: "link" }));
    setDiffProject(project);
  }

  async function create() {
    if (!name?.trim() || creating) return;
    setCreating(true);
    setError("");
    try {
      const result = await api.fsSave({ project, path: name.trim(), create: true, text: "" });
      setName(null);
      void qc.invalidateQueries({ queryKey: ["code-explorer", project] });
      void qc.invalidateQueries({ queryKey: diffQueryKey(project) });
      open(result.path);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not create file.");
    } finally {
      setCreating(false);
    }
  }

  return (
    <>
      <label className="ide-search">
        <Search size={14} />
        <input type="search" aria-label="Search project" placeholder="Find files or text" value={input}
          onChange={(e) => setInput(e.target.value)} />
      </label>
      <div className="ide-tools">
        {folder !== "." && !query && (
          <button title="Parent folder" aria-label="Parent folder" onClick={() => setFolder(folder.split("/").slice(0, -1).join("/") || ".")}><ArrowUp size={14} /></button>
        )}
        <strong title={folder}>{query ? "Results" : folder === "." ? "Explorer" : folder.split("/").pop()}</strong>
        {listing.data?.write && (
          <button title="New file" aria-label="New file" onClick={() => {
            setName(folder === "." ? "" : folder + "/");
            setError("");
          }}><FilePlus2 size={15} /></button>
        )}
        <button title="Refresh files" aria-label="Refresh files" onClick={() => void listing.refetch()}><RefreshCw size={13} /></button>
      </div>
      {name !== null && (
        <form onSubmit={(e) => { e.preventDefault(); void create(); }}>
          <input autoFocus placeholder="path/to/file" aria-label="New file path" value={name}
            disabled={creating} onChange={(e) => setName(e.target.value)} onKeyDown={(e) => { if (e.key === "Escape") setName(null); }} />
          <button disabled={creating || !name.trim()}>Create</button>
          <button disabled={creating} type="button" onClick={() => setName(null)}>Cancel</button>
          {error && <p role="alert">{error}</p>}
        </form>
      )}
      <div className="ide-entries">
        {listing.isPending ? <p>Loading…</p> : listing.isError ? <p role="alert">{listing.error.message}</p> :
          !listing.data.entries.length ? <p>{query ? "No matches" : "Empty folder"}</p> : null}
        {listing.data?.entries.map((item) => (
          <button key={JSON.stringify([item.path, item.line])} title={item.path}
            aria-current={current?.project === project && current.path === item.path ? "true" : undefined}
            onClick={() => item.kind === "dir" ? setFolder(item.path) : open(item.path, item.line)}>
            {item.kind === "dir" ? <Folder size={14} /> : <FileCode2 size={14} />}
            <span>{query ? item.path : item.path.split("/").pop()}{item.line && `:${item.line}`}
              {item.preview && <small>{item.preview}</small>}
            </span>
            {item.kind === "dir" && <ChevronRight size={12} />}
          </button>
        ))}
        {listing.data?.truncated && <p>Partial results. Narrow your search.</p>}
      </div>
    </>
  );
}
