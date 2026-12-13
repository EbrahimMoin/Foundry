import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Check,
  Copy,
  Download,
  ExternalLink,
  FileCode2,
  FolderGit2,
  GitBranch,
  RefreshCw,
  Search,
  X,
} from "lucide-react";
import { api } from "../api";
import type {
  ApiKeysStatusResponse,
  GitHubExportResponse,
  WorkspaceDiffResponse,
  WorkspaceFileContentResponse,
  WorkspaceFilesResponse,
} from "../types";
import { formatShortTime } from "../utils/foundryMetrics";

interface CodeExplorerPanelProps {
  runId: string | null;
  apiKeys: ApiKeysStatusResponse | null;
  refreshSignal?: number;
  onAnnounce: (msg: string) => void;
}

type CodeViewMode = "files" | "diffs";

export function CodeExplorerPanel({
  runId,
  apiKeys,
  refreshSignal = 0,
  onAnnounce,
}: CodeExplorerPanelProps) {
  const [viewMode, setViewMode] = useState<CodeViewMode>("files");
  const [filesData, setFilesData] = useState<WorkspaceFilesResponse | null>(null);
  const [diffData, setDiffData] = useState<WorkspaceDiffResponse | null>(null);
  const [selectedPath, setSelectedPath] = useState<string | null>(null);
  const [fileContent, setFileContent] = useState<WorkspaceFileContentResponse | null>(null);
  const [searchQuery, setSearchQuery] = useState("");
  const [loadingTree, setLoadingTree] = useState(false);
  const [loadingFile, setLoadingFile] = useState(false);
  const [downloadingZip, setDownloadingZip] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  // Copy button accessible feedback (never disables button)
  const [copiedState, setCopiedState] = useState<"idle" | "copied" | "failed">("idle");
  const [copyStatusText, setCopyStatusText] = useState("");
  const copyTimerRef = useRef<number | null>(null);
  const lastAnnouncementRef = useRef("");

  // Push to GitHub native modal dialog
  const [ghOpen, setGhOpen] = useState(false);
  const [ghOwner, setGhOwner] = useState("");
  const [ghRepo, setGhRepo] = useState("");
  const [ghBranch, setGhBranch] = useState("main");
  const [ghMessage, setGhMessage] = useState("feat: export Foundry build");
  const [ghCreateRepo, setGhCreateRepo] = useState(true);
  const [ghPrivate, setGhPrivate] = useState(true);
  const [ghTokenMode, setGhTokenMode] = useState<"pat" | "saved">(
    apiKeys?.keys && apiKeys.keys.length > 0 ? "saved" : "pat"
  );
  const [ghPat, setGhPat] = useState("");
  const [ghKeyVar, setGhKeyVar] = useState(apiKeys?.keys?.[0]?.name ?? "");
  const [ghBusy, setGhBusy] = useState(false);
  const [ghError, setGhError] = useState<string | null>(null);
  const [ghReceipt, setGhReceipt] = useState<GitHubExportResponse | null>(null);

  const dialogRef = useRef<HTMLDialogElement | null>(null);

  const loadWorkspaceTree = useCallback(async () => {
    if (!runId) {
      setFilesData(null);
      setDiffData(null);
      setSelectedPath(null);
      setFileContent(null);
      return;
    }
    setLoadingTree(true);
    setErrorMsg(null);
    try {
      const [listed, diffed] = await Promise.all([
        api.listRunFiles(runId),
        api.getRunDiff(runId),
      ]);
      setFilesData(listed);
      setDiffData(diffed);
      setSelectedPath((prev) => {
        if (prev && listed.files.some((f) => f.path === prev)) return prev;
        return listed.files[0]?.path ?? null;
      });
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setLoadingTree(false);
    }
  }, [runId]);

  useEffect(() => {
    void loadWorkspaceTree();
  }, [loadWorkspaceTree, refreshSignal]);

  useEffect(() => {
    if (!runId || !selectedPath) {
      setFileContent(null);
      return;
    }
    let cancelled = false;
    setLoadingFile(true);
    void api
      .getRunFileContent(runId, selectedPath)
      .then((res) => {
        if (!cancelled) {
          setFileContent(res);
          setErrorMsg(null);
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setErrorMsg(err instanceof Error ? err.message : String(err));
        }
      })
      .finally(() => {
        if (!cancelled) setLoadingFile(false);
      });
    return () => {
      cancelled = true;
    };
  }, [runId, selectedPath]);

  useEffect(() => {
    if (apiKeys?.keys && apiKeys.keys.length > 0 && !ghKeyVar) {
      setGhKeyVar(apiKeys.keys[0].name);
    }
  }, [apiKeys, ghKeyVar]);

  // Native <dialog> modal lifecycle
  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (ghOpen) {
      if (!dialog.open) dialog.showModal();
    } else if (dialog.open) {
      dialog.close();
    }
  }, [ghOpen]);

  // Safari fallback for <dialog closedby="any"> using press+release outside bounds
  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if ("closedBy" in HTMLDialogElement.prototype) return;

    const isOutside = (e: PointerEvent) => {
      const r = dialog.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    let pressedOutside = false;
    const onPointerDown = (e: PointerEvent) => {
      pressedOutside = isOutside(e);
    };
    const onPointerUp = (e: PointerEvent) => {
      if (pressedOutside && isOutside(e)) dialog.close();
      pressedOutside = false;
    };
    dialog.addEventListener("pointerdown", onPointerDown);
    dialog.addEventListener("pointerup", onPointerUp);
    return () => {
      dialog.removeEventListener("pointerdown", onPointerDown);
      dialog.removeEventListener("pointerup", onPointerUp);
    };
  }, []);

  useEffect(() => {
    return () => {
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
      }
    };
  }, []);

  const filteredFiles = useMemo(() => {
    const all = filesData?.files ?? [];
    const q = searchQuery.trim().toLowerCase();
    if (!q) return all;
    return all.filter((f) => f.path.toLowerCase().includes(q));
  }, [filesData, searchQuery]);

  const handleCopyFile = async () => {
    const text = fileContent?.content ?? "";
    if (!text) return;
    if (copyTimerRef.current !== null) {
      window.clearTimeout(copyTimerRef.current);
    }
    let ok = true;
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      ok = false;
    }
    setCopiedState(ok ? "copied" : "failed");
    let msg = ok ? "Copied" : "Copy failed";
    if (msg === lastAnnouncementRef.current) {
      msg += "\u00A0";
    }
    lastAnnouncementRef.current = msg;
    setCopyStatusText("");
    window.requestAnimationFrame(() => setCopyStatusText(msg));
    copyTimerRef.current = window.setTimeout(() => {
      setCopiedState("idle");
      setCopyStatusText("");
    }, 2000);
  };

  const handleDownloadZip = async () => {
    if (!runId) return;
    setDownloadingZip(true);
    setErrorMsg(null);
    try {
      await api.downloadRunZip(runId);
      onAnnounce("Downloaded workspace ZIP archive");
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setDownloadingZip(false);
    }
  };

  const handlePushGitHub = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!runId) return;
    setGhBusy(true);
    setGhError(null);
    setGhReceipt(null);
    try {
      const receipt = await api.exportRunToGitHub(runId, {
        owner: ghOwner.trim(),
        repo: ghRepo.trim(),
        branch: ghBranch.trim() || "main",
        commit_message: ghMessage.trim() || "feat: export Foundry build",
        create_repo: ghCreateRepo,
        private: ghPrivate,
        token_key_var: ghTokenMode === "saved" ? ghKeyVar || null : null,
        github_token: ghTokenMode === "pat" ? ghPat.trim() || null : null,
      });
      setGhReceipt(receipt);
      onAnnounce(`Pushed ${receipt.files_pushed} files to ${receipt.repo_url}`);
    } catch (err) {
      setGhError(err instanceof Error ? err.message : String(err));
    } finally {
      setGhBusy(false);
    }
  };

  if (!runId) {
    return (
      <div
        className="rounded-2xl border p-8 text-center text-[13.5px] text-[var(--ink-muted)]"
        style={{
          backgroundColor: "var(--bg-surface)",
          borderColor: "var(--border-hairline)",
        }}
      >
        Select or start a run to browse generated files, inspect diffs, or export to ZIP / GitHub.
      </div>
    );
  }

  const hasFiles = (filesData?.files.length ?? 0) > 0;
  const diffFiles = diffData?.files ?? [];

  return (
    <div className="flex-1 min-h-0 flex flex-col gap-3">
      {/* Toolbar */}
      <div
        className="shrink-0 rounded-2xl border px-4 py-3 flex flex-wrap items-center justify-between gap-3"
        style={{
          backgroundColor: "var(--bg-surface)",
          borderColor: "var(--border-hairline)",
        }}
      >
        <div className="flex flex-wrap items-center gap-2.5">
          <div
            className="inline-flex rounded-full border p-0.5"
            style={{
              backgroundColor: "var(--bg-canvas)",
              borderColor: "var(--border-hairline)",
            }}
            role="tablist"
            aria-label="Code explorer view"
          >
            <button
              type="button"
              role="tab"
              aria-selected={viewMode === "files"}
              onClick={() => setViewMode("files")}
              className="h-7 px-3 rounded-full text-[12.5px] font-medium transition-colors"
              style={
                viewMode === "files"
                  ? { backgroundColor: "var(--bg-active)", color: "var(--ink-primary)" }
                  : { color: "var(--ink-muted)" }
              }
            >
              Files ({filesData?.file_count ?? 0})
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={viewMode === "diffs"}
              onClick={() => setViewMode("diffs")}
              className="h-7 px-3 rounded-full text-[12.5px] font-medium transition-colors"
              style={
                viewMode === "diffs"
                  ? { backgroundColor: "var(--bg-active)", color: "var(--ink-primary)" }
                  : { color: "var(--ink-muted)" }
              }
            >
              Diffs ({diffFiles.length})
            </button>
          </div>

          {filesData && filesData.source !== "empty" && (
            <span className="text-[12px] text-[var(--ink-muted)] font-mono">
              {filesData.source === "live" ? "Live workspace" : "Persisted snapshot"}
              {filesData.head_sha ? ` · ${filesData.head_sha.slice(0, 7)}` : ""}
              {filesData.updated_at ? ` · ${formatShortTime(filesData.updated_at)}` : ""}
            </span>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => void loadWorkspaceTree()}
            disabled={loadingTree}
            className="h-8 px-3 rounded-full border inline-flex items-center gap-1.5 text-[12.5px] text-[var(--ink-secondary)] hover:bg-[var(--bg-hover)] disabled:opacity-50"
            style={{ borderColor: "var(--border-hairline)" }}
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loadingTree ? "animate-spin" : ""}`} />
            <span>Refresh</span>
          </button>

          <button
            type="button"
            onClick={() => void handleDownloadZip()}
            disabled={!hasFiles || downloadingZip}
            className="h-8 px-3.5 rounded-full border inline-flex items-center gap-1.5 text-[12.5px] font-medium text-[var(--ink-primary)] hover:bg-[var(--bg-hover)] disabled:opacity-45"
            style={{ borderColor: "var(--border-strong)" }}
          >
            <Download className="w-3.5 h-3.5" aria-hidden="true" />
            <span>{downloadingZip ? "Preparing..." : "Download .zip"}</span>
          </button>

          <button
            type="button"
            onClick={() => {
              setGhError(null);
              setGhReceipt(null);
              setGhOpen(true);
            }}
            disabled={!hasFiles}
            className="h-8 px-3.5 rounded-full inline-flex items-center gap-1.5 text-[12.5px] font-medium disabled:opacity-45"
            style={{ backgroundColor: "var(--accent)", color: "#ffffff" }}
          >
            <FolderGit2 className="w-3.5 h-3.5" aria-hidden="true" />
            <span>Push to GitHub</span>
          </button>
        </div>
      </div>

      {errorMsg && (
        <div
          role="alert"
          className="shrink-0 rounded-xl border px-3.5 py-2.5 text-[12.5px]"
          style={{
            backgroundColor: "var(--status-danger-bg)",
            borderColor: "var(--status-danger-border)",
            color: "var(--status-danger)",
          }}
        >
          {errorMsg}
        </div>
      )}

      {/* Main Content */}
      {!hasFiles && !loadingTree ? (
        <div
          className="flex-1 rounded-2xl border p-8 flex flex-col items-center justify-center text-center gap-2"
          style={{
            backgroundColor: "var(--bg-surface)",
            borderColor: "var(--border-hairline)",
          }}
        >
          <FileCode2 className="w-6 h-6 text-[var(--ink-muted)]" aria-hidden="true" />
          <p className="text-[14px] font-medium text-[var(--ink-primary)]">
            No generated files persisted for this run yet
          </p>
          <p className="text-[12.5px] text-[var(--ink-muted)] max-w-[440px]">
            Start a build with sandbox execution enabled to populate the repository snapshot, inspect diffs, download a ZIP bundle, or push to GitHub.
          </p>
        </div>
      ) : viewMode === "files" ? (
        <div className="flex-1 min-h-0 grid grid-cols-1 lg:grid-cols-[280px_minmax(0,1fr)] gap-3">
          {/* File Tree */}
          <aside
            className="rounded-2xl border flex flex-col min-h-[220px] overflow-hidden"
            style={{
              backgroundColor: "var(--bg-surface)",
              borderColor: "var(--border-hairline)",
            }}
          >
            <div
              className="p-2.5 border-b"
              style={{ borderColor: "var(--border-hairline)" }}
            >
              <label className="relative block">
                <Search
                  className="w-3.5 h-3.5 text-[var(--ink-muted)] absolute left-2.5 top-1/2 -translate-y-1/2"
                  aria-hidden="true"
                />
                <input
                  type="search"
                  value={searchQuery}
                  onChange={(e) => setSearchQuery(e.target.value)}
                  placeholder="Filter files…"
                  aria-label="Filter workspace files"
                  className="w-full h-8 pl-8 pr-2.5 rounded-lg border text-[12.5px]"
                  style={{
                    backgroundColor: "var(--bg-canvas)",
                    borderColor: "var(--border-hairline)",
                    color: "var(--ink-primary)",
                  }}
                />
              </label>
            </div>
            <div className="flex-1 min-h-0 overflow-y-auto p-1.5 space-y-0.5">
              {filteredFiles.map((entry) => {
                const active = selectedPath === entry.path;
                return (
                  <button
                    key={entry.path}
                    type="button"
                    onClick={() => setSelectedPath(entry.path)}
                    className="w-full text-left px-2.5 py-1.5 rounded-lg text-[12px] font-mono flex items-center justify-between gap-2 transition-colors hover:bg-[var(--bg-hover)]"
                    style={
                      active
                        ? {
                            backgroundColor: "var(--bg-active)",
                            color: "var(--ink-primary)",
                            fontWeight: 500,
                          }
                        : { color: "var(--ink-secondary)" }
                    }
                  >
                    <span className="truncate" title={entry.path}>
                      {entry.path}
                    </span>
                    <span className="text-[10.5px] text-[var(--ink-muted)] shrink-0 tabular">
                      {entry.size >= 1024 ? `${(entry.size / 1024).toFixed(1)}k` : `${entry.size}B`}
                    </span>
                  </button>
                );
              })}
              {filteredFiles.length === 0 && (
                <p className="px-2.5 py-4 text-[12px] text-[var(--ink-muted)]">
                  No matching files.
                </p>
              )}
            </div>
          </aside>

          {/* Code Reader */}
          <section
            className="rounded-2xl border flex flex-col min-h-[260px] overflow-hidden"
            style={{
              backgroundColor: "var(--bg-surface)",
              borderColor: "var(--border-hairline)",
            }}
          >
            <div
              className="shrink-0 px-4 py-2.5 border-b flex items-center justify-between gap-3"
              style={{ borderColor: "var(--border-hairline)" }}
            >
              <div className="min-w-0 flex items-center gap-2">
                <span className="font-mono text-[12.5px] text-[var(--ink-primary)] truncate">
                  {selectedPath ?? "Select a file"}
                </span>
                {fileContent && (
                  <span
                    className="px-2 py-0.5 rounded-full text-[10.5px] font-mono border shrink-0"
                    style={{
                      backgroundColor: "var(--bg-canvas)",
                      borderColor: "var(--border-hairline)",
                      color: "var(--ink-muted)",
                    }}
                  >
                    {fileContent.language}
                  </span>
                )}
              </div>

              {fileContent && !fileContent.is_binary && (
                <div className="relative inline-flex items-center gap-2 shrink-0">
                  <span
                    role="status"
                    className="text-[11.5px] font-medium transition-opacity duration-150"
                    style={{
                      opacity: copyStatusText ? 1 : 0,
                      color:
                        copiedState === "failed"
                          ? "var(--status-danger)"
                          : "var(--accent)",
                    }}
                  >
                    {copyStatusText}
                  </span>
                  <button
                    type="button"
                    onClick={() => void handleCopyFile()}
                    aria-label={`Copy ${fileContent.path} contents`}
                    className="min-w-[24px] min-h-[24px] h-7 px-2.5 rounded-lg border inline-flex items-center gap-1.5 text-[12px] text-[var(--ink-secondary)] hover:bg-[var(--bg-hover)]"
                    style={{
                      backgroundColor: "var(--bg-canvas)",
                      borderColor: "var(--border-hairline)",
                    }}
                  >
                    {copiedState === "copied" ? (
                      <Check className="w-3.5 h-3.5" style={{ color: "var(--accent)" }} aria-hidden="true" />
                    ) : (
                      <Copy className="w-3.5 h-3.5" aria-hidden="true" />
                    )}
                    <span>Copy</span>
                  </button>
                </div>
              )}
            </div>

            <div
              className="flex-1 min-h-0 overflow-auto p-4 font-mono text-[12px] leading-[1.6]"
              style={{ backgroundColor: "var(--bg-canvas)" }}
            >
              {loadingFile ? (
                <p className="text-[var(--ink-muted)]">Loading file...</p>
              ) : !fileContent ? (
                <p className="text-[var(--ink-muted)]">Select a file from the left tree.</p>
              ) : fileContent.is_binary ? (
                <p className="text-[var(--ink-muted)]">
                  Binary file ({fileContent.size} bytes). Use Download .zip to inspect locally.
                </p>
              ) : (
                <>
                  {fileContent.truncated && (
                    <div
                      className="mb-3 rounded-lg border px-3 py-1.5 text-[11.5px]"
                      style={{
                        backgroundColor: "var(--status-warn-bg)",
                        borderColor: "var(--status-warn-border)",
                        color: "var(--status-warn)",
                      }}
                    >
                      Preview truncated to 512 KiB. Download .zip for the complete file.
                    </div>
                  )}
                  <pre className="whitespace-pre text-[var(--ink-primary)] select-text">
                    <code>{fileContent.content}</code>
                  </pre>
                </>
              )}
            </div>
          </section>
        </div>
      ) : (
        <div className="flex-1 min-h-0 overflow-y-auto space-y-3 pr-1">
          {diffFiles.length === 0 ? (
            <div
              className="rounded-2xl border p-6 text-center text-[13px] text-[var(--ink-muted)]"
              style={{
                backgroundColor: "var(--bg-surface)",
                borderColor: "var(--border-hairline)",
              }}
            >
              No code changes recorded against the Wave 0 baseline commit yet.
            </div>
          ) : (
            diffFiles.map((df) => (
              <article
                key={df.path}
                className="rounded-2xl border overflow-hidden"
                style={{
                  backgroundColor: "var(--bg-surface)",
                  borderColor: "var(--border-hairline)",
                }}
              >
                <div
                  className="px-4 py-2.5 border-b flex items-center justify-between gap-2"
                  style={{ borderColor: "var(--border-hairline)" }}
                >
                  <div className="flex items-center gap-2 min-w-0">
                    <span className="font-mono text-[12.5px] font-medium text-[var(--ink-primary)] truncate">
                      {df.path}
                    </span>
                    <span
                      className="px-2 py-0.5 rounded-full text-[10.5px] uppercase font-mono"
                      style={{
                        backgroundColor: "var(--bg-canvas)",
                        color: "var(--ink-muted)",
                      }}
                    >
                      {df.status}
                    </span>
                  </div>
                  <div className="flex items-center gap-2 font-mono text-[11.5px] shrink-0 tabular">
                    <span style={{ color: "var(--status-nominal)" }}>+{df.additions}</span>
                    <span style={{ color: "var(--status-danger)" }}>-{df.deletions}</span>
                  </div>
                </div>
                <pre
                  className="p-3 overflow-x-auto font-mono text-[11.5px] leading-[1.55]"
                  style={{ backgroundColor: "var(--bg-canvas)" }}
                >
                  {df.patch.split("\n").map((line, idx) => {
                    const isAdd = line.startsWith("+") && !line.startsWith("+++");
                    const isDel = line.startsWith("-") && !line.startsWith("---");
                    return (
                      <div
                        key={idx}
                        style={{
                          color: isAdd
                            ? "var(--status-nominal)"
                            : isDel
                              ? "var(--status-danger)"
                              : "var(--ink-secondary)",
                          backgroundColor: isAdd
                            ? "var(--status-nominal-bg)"
                            : isDel
                              ? "var(--status-danger-bg)"
                              : "transparent",
                        }}
                      >
                        {line}
                      </div>
                    );
                  })}
                </pre>
              </article>
            ))
          )}
        </div>
      )}

      {/* Push to GitHub Modal (<dialog>) */}
      <dialog
        ref={dialogRef}
        closedby="any"
        aria-labelledby="github-export-title"
        className="foundry-dialog"
        style={{ maxWidth: "540px" }}
        onClose={() => setGhOpen(false)}
      >
        <div className="p-5 space-y-4">
          <div className="flex items-start justify-between gap-3">
            <div>
              <h1
                id="github-export-title"
                className="font-serif text-[22px] font-medium tracking-tight text-[var(--ink-primary)]"
              >
                Push workspace to GitHub
              </h1>
              <p className="mt-1 text-[12.5px] text-[var(--ink-muted)]">
                Scans all files for credentials, then creates a clean `.git`-free commit via GitHub REST API.
              </p>
            </div>
            <button
              type="button"
              onClick={() => setGhOpen(false)}
              aria-label="Close Push to GitHub dialog"
              className="h-8 w-8 rounded-full flex items-center justify-center text-[var(--ink-secondary)] hover:bg-[var(--bg-hover)]"
            >
              <X className="w-4 h-4" />
            </button>
          </div>

          <form onSubmit={(e) => void handlePushGitHub(e)} className="space-y-3">
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <label className="block space-y-1">
                <span className="text-[12px] font-medium text-[var(--ink-secondary)]">
                  Owner / Org
                </span>
                <input
                  type="text"
                  required
                  autoFocus
                  value={ghOwner}
                  onChange={(e) => setGhOwner(e.target.value)}
                  placeholder="your-github-username"
                  className="w-full h-9 px-3 rounded-xl border text-[13px]"
                  style={{
                    backgroundColor: "var(--bg-canvas)",
                    borderColor: "var(--border-hairline)",
                    color: "var(--ink-primary)",
                  }}
                />
              </label>

              <label className="block space-y-1">
                <span className="text-[12px] font-medium text-[var(--ink-secondary)]">
                  Repository
                </span>
                <input
                  type="text"
                  required
                  value={ghRepo}
                  onChange={(e) => setGhRepo(e.target.value)}
                  placeholder="my-foundry-app"
                  className="w-full h-9 px-3 rounded-xl border text-[13px]"
                  style={{
                    backgroundColor: "var(--bg-canvas)",
                    borderColor: "var(--border-hairline)",
                    color: "var(--ink-primary)",
                  }}
                />
              </label>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <label className="block space-y-1">
                <span className="text-[12px] font-medium text-[var(--ink-secondary)]">
                  Branch
                </span>
                <div className="relative">
                  <GitBranch
                    className="w-3.5 h-3.5 text-[var(--ink-muted)] absolute left-3 top-1/2 -translate-y-1/2"
                    aria-hidden="true"
                  />
                  <input
                    type="text"
                    required
                    value={ghBranch}
                    onChange={(e) => setGhBranch(e.target.value)}
                    className="w-full h-9 pl-8 pr-3 rounded-xl border text-[13px] font-mono"
                    style={{
                      backgroundColor: "var(--bg-canvas)",
                      borderColor: "var(--border-hairline)",
                      color: "var(--ink-primary)",
                    }}
                  />
                </div>
              </label>

              <label className="block space-y-1">
                <span className="text-[12px] font-medium text-[var(--ink-secondary)]">
                  Commit message
                </span>
                <input
                  type="text"
                  value={ghMessage}
                  onChange={(e) => setGhMessage(e.target.value)}
                  className="w-full h-9 px-3 rounded-xl border text-[13px]"
                  style={{
                    backgroundColor: "var(--bg-canvas)",
                    borderColor: "var(--border-hairline)",
                    color: "var(--ink-primary)",
                  }}
                />
              </label>
            </div>

            <div className="flex flex-wrap items-center gap-4 text-[12.5px] text-[var(--ink-secondary)]">
              <label className="inline-flex items-center gap-2 cursor-pointer">
                <input
                  type="checkbox"
                  checked={ghCreateRepo}
                  onChange={(e) => setGhCreateRepo(e.target.checked)}
                />
                <span>Create repo if missing</span>
              </label>
              <label className="inline-flex items-center gap-2 cursor-pointer">
                <input
                  type="checkbox"
                  checked={ghPrivate}
                  onChange={(e) => setGhPrivate(e.target.checked)}
                />
                <span>Private repository</span>
              </label>
            </div>

            <div
              className="rounded-xl border p-3 space-y-2.5"
              style={{
                backgroundColor: "var(--bg-canvas)",
                borderColor: "var(--border-hairline)",
              }}
            >
              <div className="flex items-center gap-3 text-[12px]">
                <label className="inline-flex items-center gap-1.5 cursor-pointer">
                  <input
                    type="radio"
                    name="gh-token-mode"
                    checked={ghTokenMode === "pat"}
                    onChange={() => setGhTokenMode("pat")}
                  />
                  <span>One-time GitHub PAT</span>
                </label>
                <label className="inline-flex items-center gap-1.5 cursor-pointer">
                  <input
                    type="radio"
                    name="gh-token-mode"
                    checked={ghTokenMode === "saved"}
                    disabled={!apiKeys?.keys || apiKeys.keys.length === 0}
                    onChange={() => setGhTokenMode("saved")}
                  />
                  <span>Saved API Key Variable</span>
                </label>
              </div>

              {ghTokenMode === "saved" && apiKeys?.keys && apiKeys.keys.length > 0 ? (
                <select
                  value={ghKeyVar}
                  onChange={(e) => setGhKeyVar(e.target.value)}
                  aria-label="Saved GitHub token variable"
                  className="w-full h-9 px-3 rounded-xl border text-[13px] font-mono"
                  style={{
                    backgroundColor: "var(--bg-surface)",
                    borderColor: "var(--border-hairline)",
                    color: "var(--ink-primary)",
                  }}
                >
                  {apiKeys.keys.map((k) => (
                    <option key={k.name} value={k.name}>
                      {k.name} ({k.provider_label})
                    </option>
                  ))}
                </select>
              ) : (
                <input
                  type="password"
                  value={ghPat}
                  onChange={(e) => setGhPat(e.target.value)}
                  placeholder="github_pat_... (needs Contents R/W permission)"
                  aria-label="GitHub personal access token"
                  autoComplete="off"
                  className="w-full h-9 px-3 rounded-xl border text-[13px] font-mono"
                  style={{
                    backgroundColor: "var(--bg-surface)",
                    borderColor: "var(--border-hairline)",
                    color: "var(--ink-primary)",
                  }}
                />
              )}
            </div>

            {ghError && (
              <div
                role="alert"
                className="rounded-xl border px-3 py-2 text-[12.5px]"
                style={{
                  backgroundColor: "var(--status-danger-bg)",
                  borderColor: "var(--status-danger-border)",
                  color: "var(--status-danger)",
                }}
              >
                {ghError}
              </div>
            )}

            {ghReceipt && (
              <div
                className="rounded-xl border px-3.5 py-2.5 text-[12.5px] space-y-1"
                style={{
                  backgroundColor: "var(--status-nominal-bg)",
                  borderColor: "var(--status-nominal-border)",
                  color: "var(--status-nominal)",
                }}
              >
                <div className="font-medium">
                  Pushed {ghReceipt.files_pushed} files to `{ghReceipt.branch}` (
                  {ghReceipt.commit_sha.slice(0, 7)})
                </div>
                <a
                  href={ghReceipt.repo_url}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex items-center gap-1 font-mono text-[12px] underline"
                >
                  <span>{ghReceipt.repo_url}</span>
                  <ExternalLink className="w-3 h-3" aria-hidden="true" />
                </a>
              </div>
            )}

            <div className="flex items-center justify-end gap-2 pt-1">
              <button
                type="button"
                onClick={() => setGhOpen(false)}
                className="h-9 px-4 rounded-full border text-[13px] text-[var(--ink-secondary)] hover:bg-[var(--bg-hover)]"
                style={{ borderColor: "var(--border-hairline)" }}
              >
                Close
              </button>
              <button
                type="submit"
                disabled={ghBusy}
                className="h-9 px-4 rounded-full inline-flex items-center gap-1.5 text-[13px] font-medium disabled:opacity-50"
                style={{ backgroundColor: "var(--accent)", color: "#ffffff" }}
              >
                <FolderGit2 className="w-3.5 h-3.5" aria-hidden="true" />
                <span>{ghBusy ? "Pushing..." : "Push Commit"}</span>
              </button>
            </div>
          </form>
        </div>
      </dialog>
    </div>
  );
}
