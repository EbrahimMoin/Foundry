import { useEffect, useId, useRef, useState, type KeyboardEvent } from "react";
import { ArrowUp, FolderGit2, Layers, Sparkles } from "lucide-react";
import type {
  AgentRosterConfig,
  AutonomyConfig,
  RepoInspectResponse,
  RepoMode,
} from "../types";

interface NewChatViewProps {
  defaultProjectName: string;
  cloudMode?: boolean;
  defaultRepoPath?: string | null;
  autonomy: AutonomyConfig | null;
  roster: AgentRosterConfig | null;
  onAutonomyChange: (preset: AutonomyConfig["preset"]) => Promise<void>;
  onOpenAgentsStudio: () => void;
  onInspectRepo?: (path: string) => Promise<RepoInspectResponse>;
  onStartChat: (payload: {
    prompt: string;
    project_id?: string;
    autonomy_preset?: AutonomyConfig["preset"];
    auto_start?: boolean;
    repo_mode?: RepoMode;
    repo_path?: string | null;
  }) => Promise<void>;
}

const AUTONOMY_PRESETS: AutonomyConfig["preset"][] = [
  "autopilot",
  "balanced",
  "architect",
  "full_control",
  "benchmark",
];

const STARTER_PROMPTS = [
  {
    label: "Bookmark workspace",
    prompt:
      "Build a full-stack bookmark manager with cursor pagination, faceted tags, and PostgreSQL full-text search.",
  },
  {
    label: "Multi-tenant SaaS starter",
    prompt:
      "Scaffold an organization-based SaaS app with role-based permissions, audit log, and API key management.",
  },
  {
    label: "Review & test workflow",
    prompt:
      "Create an approval workflow service with OpenAPI contracts, Wave 1 migrations, and black-box Playwright tests.",
  },
];

function getGreeting(): string {
  const hour = new Date().getHours();
  if (hour < 12) return "Morning — what are we building?";
  if (hour < 17) return "Afternoon — what are we building?";
  return "Evening — what are we building?";
}

export function NewChatView({
  defaultProjectName,
  cloudMode = false,
  defaultRepoPath = null,
  autonomy,
  roster,
  onAutonomyChange,
  onOpenAgentsStudio,
  onInspectRepo,
  onStartChat,
}: NewChatViewProps) {
  const [prompt, setPrompt] = useState("");
  const [projectName, setProjectName] = useState(defaultProjectName || "app");
  const [projectDirty, setProjectDirty] = useState(false);
  const [autoStart, setAutoStart] = useState(true);
  const [repoMode, setRepoMode] = useState<RepoMode>(
    !cloudMode && defaultRepoPath ? "existing_repo" : "greenfield"
  );
  const [repoPath, setRepoPath] = useState(defaultRepoPath ?? "");
  const [inspected, setInspected] = useState<RepoInspectResponse | null>(null);
  const [inspectError, setInspectError] = useState<string | null>(null);
  const [inspecting, setInspecting] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const repoInputRef = useRef<HTMLInputElement | null>(null);
  const repoErrorId = useId();
  const modeGroupId = useId();

  useEffect(() => {
    if (!projectDirty && defaultProjectName) {
      setProjectName(defaultProjectName);
    }
  }, [defaultProjectName, projectDirty]);

  useEffect(() => {
    if (!cloudMode && defaultRepoPath && !repoPath) {
      setRepoPath(defaultRepoPath);
    }
  }, [cloudMode, defaultRepoPath, repoPath]);

  const effectiveRepoMode: RepoMode = cloudMode ? "greenfield" : repoMode;
  const enabledAgents = (roster?.agents ?? []).filter((a) => a.enabled);
  const l1Count = enabledAgents.filter((a) => a.layer === 1).length;
  const l2Count = enabledAgents.filter((a) => a.layer === 2).length;
  const l3Count = enabledAgents.filter((a) => a.layer === 3).length;

  const handleInspect = async () => {
    if (!onInspectRepo) return;
    const trimmed = repoPath.trim();
    if (!trimmed) {
      setInspected(null);
      setInspectError("Enter an absolute local repository path to inspect.");
      repoInputRef.current?.focus();
      return;
    }
    setInspecting(true);
    setInspectError(null);
    try {
      const info = await onInspectRepo(trimmed);
      setInspected(info);
      if (!projectDirty && info.name) {
        setProjectName(info.name);
      }
    } catch (err) {
      setInspected(null);
      setInspectError(err instanceof Error ? err.message : String(err));
      repoInputRef.current?.focus();
    } finally {
      setInspecting(false);
    }
  };

  const submitPrompt = async () => {
    const cleaned = prompt.trim();
    if (!cleaned || submitting) return;
    if (effectiveRepoMode === "existing_repo" && !repoPath.trim()) {
      setInspectError("Enter a local git repository path or switch back to New App.");
      repoInputRef.current?.focus();
      return;
    }
    setSubmitting(true);
    try {
      await onStartChat({
        prompt: cleaned,
        project_id: projectName.trim() || defaultProjectName || "app",
        autonomy_preset: autonomy?.preset,
        auto_start: autoStart,
        repo_mode: effectiveRepoMode,
        repo_path: effectiveRepoMode === "existing_repo" ? repoPath.trim() : null,
      });
      setPrompt("");
    } finally {
      setSubmitting(false);
    }
  };

  const handleKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey) {
      // IME-safe Enter submit including Safari keyCode 229 fallback
      if (e.nativeEvent.isComposing || e.keyCode === 229) {
        return;
      }
      e.preventDefault();
      void submitPrompt();
    }
  };

  return (
    <div className="flex-1 min-h-0 overflow-y-auto px-6 sm:px-10 py-10 flex flex-col items-center justify-center">
      <div className="w-full max-w-[660px] mx-auto space-y-6">
        {/* Centered Editorial Greeting */}
        <div className="text-center space-y-2">
          <div className="inline-flex items-center justify-center gap-2.5">
            <span
              className="w-7 h-7 rounded-full inline-flex items-center justify-center"
              style={{
                backgroundColor: "var(--accent-soft)",
                color: "var(--accent)",
              }}
            >
              <Sparkles className="w-4 h-4" />
            </span>
            <h1 className="font-serif text-[30px] sm:text-[34px] font-medium tracking-tight text-[var(--ink-primary)]">
              {getGreeting()}
            </h1>
          </div>
          <p className="text-[13.5px] text-[var(--ink-muted)]">
            Start a clean contract-first run backed by your 3-layer agent hierarchy.
          </p>
        </div>

        {/* Local-Mode Target Toggle: New App vs Existing Local Repo */}
        {!cloudMode && (
          <div className="space-y-2.5">
            <fieldset className="flex justify-center">
              <legend className="sr-only">Workspace target mode</legend>
              <div
                className="inline-flex items-center rounded-full border p-0.5 text-[12px]"
                style={{
                  backgroundColor: "var(--bg-surface)",
                  borderColor: "var(--border-hairline)",
                }}
              >
                {(
                  [
                    { value: "greenfield" as const, label: "New App" },
                    { value: "existing_repo" as const, label: "Existing Repo" },
                  ] as const
                ).map((opt) => {
                  const active = effectiveRepoMode === opt.value;
                  return (
                    <label
                      key={opt.value}
                      className="cursor-pointer px-3.5 py-1 rounded-full transition-colors flex items-center gap-1.5"
                      style={
                        active
                          ? {
                              backgroundColor: "var(--bg-active)",
                              color: "var(--ink-primary)",
                              fontWeight: 500,
                            }
                          : { color: "var(--ink-muted)" }
                      }
                    >
                      <input
                        type="radio"
                        name={modeGroupId}
                        value={opt.value}
                        checked={active}
                        onChange={() => {
                          setRepoMode(opt.value);
                          setInspectError(null);
                        }}
                        className="sr-only"
                      />
                      {opt.value === "existing_repo" && (
                        <FolderGit2 className="w-3.5 h-3.5" aria-hidden="true" />
                      )}
                      <span>{opt.label}</span>
                    </label>
                  );
                })}
              </div>
            </fieldset>

            {effectiveRepoMode === "existing_repo" && (
              <div
                className="rounded-xl border p-3 space-y-2"
                style={{
                  backgroundColor: "var(--bg-surface)",
                  borderColor: inspectError
                    ? "var(--status-danger-border)"
                    : "var(--border-hairline)",
                }}
              >
                <div className="flex items-center gap-2">
                  <label htmlFor={`${modeGroupId}-repo-path`} className="sr-only">
                    Local repository path
                  </label>
                  <input
                    ref={repoInputRef}
                    id={`${modeGroupId}-repo-path`}
                    type="text"
                    value={repoPath}
                    aria-invalid={inspectError ? "true" : "false"}
                    aria-describedby={inspectError ? repoErrorId : undefined}
                    onChange={(e) => {
                      setRepoPath(e.target.value);
                      if (inspectError) setInspectError(null);
                    }}
                    placeholder="/path/to/your/git-repo"
                    className="flex-1 h-8 px-2.5 rounded-lg border font-mono text-[11.5px]"
                    style={{
                      backgroundColor: "var(--bg-canvas)",
                      borderColor: inspectError
                        ? "var(--status-danger-border)"
                        : "var(--border-hairline)",
                      color: "var(--ink-primary)",
                    }}
                  />
                  <button
                    type="button"
                    disabled={inspecting || !onInspectRepo}
                    onClick={() => void handleInspect()}
                    className="h-8 px-3 rounded-lg border text-[12px] font-medium hover:bg-[var(--bg-hover)] disabled:opacity-50 shrink-0"
                    style={{
                      backgroundColor: "var(--bg-canvas)",
                      borderColor: "var(--border-hairline)",
                      color: "var(--ink-primary)",
                    }}
                  >
                    {inspecting ? "Inspecting…" : "Inspect"}
                  </button>
                </div>

                {inspectError && (
                  <p
                    id={repoErrorId}
                    role="alert"
                    className="text-[11.5px]"
                    style={{ color: "var(--status-danger)" }}
                  >
                    {inspectError}
                  </p>
                )}

                <div role="status" aria-live="polite" className="text-[11.5px] text-[var(--ink-secondary)]">
                  {inspected ? (
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span
                        className="px-2 py-0.5 rounded-full font-mono text-[10.5px]"
                        style={{
                          backgroundColor: "var(--accent-soft)",
                          color: "var(--accent)",
                        }}
                      >
                        {inspected.current_branch ?? "detached"}
                        {inspected.head_sha ? ` @ ${inspected.head_sha.slice(0, 7)}` : ""}
                      </span>
                      {inspected.detected_stacks.length > 0 && (
                        <span className="font-mono text-[10.5px] text-[var(--ink-muted)]">
                          {inspected.detected_stacks.join(" · ")}
                        </span>
                      )}
                      {inspected.openapi_paths.length > 0 && (
                        <span className="font-mono text-[10.5px] text-[var(--ink-muted)]">
                          · OpenAPI: {inspected.openapi_paths[0]}
                        </span>
                      )}
                      <span className="text-[var(--ink-muted)]">
                        · Isolates edits on foundry/&lt;run_id&gt;
                      </span>
                      {inspected.warnings.map((w) => (
                        <span
                          key={w}
                          className="w-full text-[11px]"
                          style={{ color: "var(--status-warn)" }}
                        >
                          {w}
                        </span>
                      ))}
                    </div>
                  ) : (
                    <span className="text-[var(--ink-muted)]">
                      Clones HEAD onto an isolated <code className="font-mono">foundry/&lt;run_id&gt;</code>{" "}
                      branch — never mutates your checked-out working tree.
                    </span>
                  )}
                </div>
              </div>
            )}
          </div>
        )}

        {/* Centered Rounded Botanical Composer */}
        <div
          className="rounded-2xl border p-4 space-y-3 transition-colors focus-within:border-[var(--border-strong)]"
          style={{
            backgroundColor: "var(--bg-surface)",
            borderColor: "var(--border-hairline)",
            boxShadow: "0 10px 32px -16px rgba(20, 16, 10, 0.14)",
          }}
        >
          <textarea
            ref={textareaRef}
            rows={3}
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
            onKeyDown={handleKeyDown}
            disabled={submitting}
            placeholder="Describe the app, feature, or architecture you want Foundry to build…"
            aria-label="New Foundry run prompt"
            className="w-full resize-none bg-transparent font-serif text-[18px] leading-[1.55] outline-none placeholder:text-[var(--ink-muted)]"
            style={{ color: "var(--ink-primary)" }}
          />

          <div
            className="pt-2 border-t flex flex-wrap items-center justify-between gap-2.5"
            style={{ borderColor: "var(--border-hairline)" }}
          >
            <div className="flex flex-wrap items-center gap-2">
              <label className="inline-flex items-center gap-1.5 text-[12px] text-[var(--ink-muted)]">
                <span>Project</span>
                <input
                  type="text"
                  value={projectName}
                  onChange={(e) => {
                    setProjectDirty(true);
                    setProjectName(e.target.value);
                  }}
                  aria-label="Project slug"
                  className="h-7 w-28 rounded-lg border px-2 font-mono text-[11.5px]"
                  style={{
                    backgroundColor: "var(--bg-canvas)",
                    borderColor: "var(--border-hairline)",
                    color: "var(--ink-primary)",
                  }}
                />
              </label>

              {autonomy && (
                <select
                  aria-label="Autonomy preset"
                  value={autonomy.preset}
                  onChange={(e) =>
                    void onAutonomyChange(e.target.value as AutonomyConfig["preset"])
                  }
                  className="h-7 rounded-lg border px-2 text-[12px]"
                  style={{
                    backgroundColor: "var(--bg-canvas)",
                    borderColor: "var(--border-hairline)",
                    color: "var(--ink-secondary)",
                  }}
                >
                  {AUTONOMY_PRESETS.map((p) => (
                    <option key={p} value={p} style={{ backgroundColor: "var(--bg-surface)" }}>
                      {p}
                    </option>
                  ))}
                </select>
              )}

              <button
                type="button"
                onClick={onOpenAgentsStudio}
                title="Configure Layer 1, 2 & 3 agents and API keys"
                className="h-7 px-2.5 rounded-lg border inline-flex items-center gap-1.5 text-[12px] hover:bg-[var(--bg-hover)] transition-colors"
                style={{
                  backgroundColor: "var(--bg-canvas)",
                  borderColor: "var(--border-hairline)",
                  color: "var(--ink-secondary)",
                }}
              >
                <Layers className="w-3.5 h-3.5" style={{ color: "var(--accent)" }} />
                <span className="font-mono text-[11px] tabular">
                  L1:{l1Count} · L2:{l2Count} · L3:{l3Count}
                </span>
              </button>

              <div
                className="inline-flex items-center rounded-lg border p-0.5 text-[11.5px]"
                style={{
                  backgroundColor: "var(--bg-canvas)",
                  borderColor: "var(--border-hairline)",
                }}
                role="group"
                aria-label="Run orchestration mode"
              >
                <button
                  type="button"
                  onClick={() => setAutoStart(true)}
                  aria-pressed={autoStart}
                  className="px-2 py-0.5 rounded-[5px] transition-colors"
                  style={
                    autoStart
                      ? { backgroundColor: "var(--bg-active)", color: "var(--ink-primary)", fontWeight: 500 }
                      : { color: "var(--ink-muted)" }
                  }
                >
                  Full Build
                </button>
                <button
                  type="button"
                  onClick={() => setAutoStart(false)}
                  aria-pressed={!autoStart}
                  className="px-2 py-0.5 rounded-[5px] transition-colors"
                  style={
                    !autoStart
                      ? { backgroundColor: "var(--bg-active)", color: "var(--ink-primary)", fontWeight: 500 }
                      : { color: "var(--ink-muted)" }
                  }
                >
                  Chat Only
                </button>
              </div>
            </div>

            <button
              type="button"
              disabled={!prompt.trim() || submitting}
              onClick={() => void submitPrompt()}
              aria-label="Start new run"
              className="w-9 h-9 rounded-full inline-flex items-center justify-center transition-opacity disabled:opacity-45"
              style={{
                backgroundColor: prompt.trim() ? "var(--accent)" : "var(--accent-pill)",
                color: "#ffffff",
              }}
            >
              <ArrowUp className="w-[18px] h-[18px]" />
            </button>
          </div>
        </div>

        {/* Quiet Starter Prompt Pills */}
        <div className="flex flex-wrap items-center justify-center gap-2">
          {STARTER_PROMPTS.map((item) => (
            <button
              key={item.label}
              type="button"
              onClick={() => {
                setPrompt(item.prompt);
                textareaRef.current?.focus();
              }}
              className="h-8 px-3.5 rounded-full border text-[12px] text-[var(--ink-secondary)] hover:text-[var(--ink-primary)] hover:bg-[var(--bg-hover)] transition-colors"
              style={{
                backgroundColor: "var(--bg-surface)",
                borderColor: "var(--border-hairline)",
              }}
            >
              {item.label}
            </button>
          ))}
        </div>
      </div>
    </div>
  );
}
