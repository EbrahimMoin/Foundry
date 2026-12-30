import { useState } from "react";
import { Check, ExternalLink, FileCode2, Lock, MessageSquarePlus, Play, X } from "lucide-react";
import type { InspectorSection } from "./CommandDock";
import type {
  AgentRecord,
  BlackboardEvent,
  DecisionRecord,
  MessageRecord,
  NoteRecord,
  ProjectSummary,
  RunRecord,
  TaskRecord,
  WriteReservationRecord,
} from "../types";
import { computeWaveProgress, formatShortTime, shortId } from "../utils/foundryMetrics";

interface ExecutionStreamProps {
  project: ProjectSummary | null;
  run: RunRecord | null;
  chatTitle: string | null;
  agents: AgentRecord[];
  tasks: TaskRecord[];
  reservations: WriteReservationRecord[];
  decisions: DecisionRecord[];
  messages: MessageRecord[];
  notes: NoteRecord[];
  events: BlackboardEvent[];
  demoMode: boolean;
  onOpenSettings: () => void;
  onOpenAgentsStudio: () => void;
  onStartBuild?: () => Promise<void>;
  onResumeBuild?: () => Promise<void>;
  onOpenPreview?: () => void;
  onOpenCode?: () => void;
  onResolveDecision: (
    decisionId: string,
    body: { action: "approve" | "reject"; choice?: unknown; feedback?: string }
  ) => Promise<void>;
  onOpenInspector: (section: InspectorSection) => void;
  onOpenWorkspaceTasks: () => void;
}

const PIPELINE_STEPS: ReadonlyArray<{ key: string; label: string; pct: number }> = [
  { key: "planning", label: "Plan", pct: 15 },
  { key: "architecture", label: "Architecture", pct: 30 },
  { key: "contracts", label: "Contracts", pct: 50 },
  { key: "wave1", label: "Wave 1", pct: 72 },
  { key: "wave2", label: "Wave 2", pct: 90 },
  { key: "done", label: "Done", pct: 100 },
];

function resolvePhasePct(phase: string): number {
  const norm = phase.toLowerCase();
  if (norm === "done" || norm === "completed") return 100;
  if (norm === "wave2") return 88;
  if (norm === "wave1") return 68;
  if (norm === "contracts") return 48;
  if (norm === "architecture") return 30;
  if (norm === "waiting_decision") return 25;
  if (norm === "building") return 60;
  return 15;
}

function formatOption(opt: string): string {
  return opt.replace(/_/g, " ");
}

export function ExecutionStream({
  project,
  run,
  chatTitle,
  agents,
  tasks,
  reservations,
  decisions,
  messages,
  notes,
  events,
  demoMode,
  onOpenSettings,
  onOpenAgentsStudio,
  onStartBuild,
  onResumeBuild,
  onOpenPreview,
  onOpenCode,
  onResolveDecision,
  onOpenInspector,
  onOpenWorkspaceTasks,
}: ExecutionStreamProps) {
  const [selectedChoice, setSelectedChoice] = useState<Record<string, string>>({});
  const [feedbackById, setFeedbackById] = useState<Record<string, string>>({});
  const [showNote, setShowNote] = useState<Record<string, boolean>>({});
  const [busyId, setBusyId] = useState<string | null>(null);
  const [actionBusy, setActionBusy] = useState(false);

  if (!run) return null;

  const activeLocksByTask = new Map<string, WriteReservationRecord[]>();
  for (const r of reservations) {
    if (r.released_at) continue;
    const list = activeLocksByTask.get(r.task_id) ?? [];
    list.push(r);
    activeLocksByTask.set(r.task_id, list);
  }

  const waveProgress = computeWaveProgress(tasks);
  const wave1 = waveProgress.find((w) => w.wave === 1);
  const wave2 = waveProgress.find((w) => w.wave === 2);
  const highlightedTasks = tasks.filter((t) =>
    ["IN_PROGRESS", "IN_REVIEW", "VERIFIED", "QUEUED", "ESCALATED"].includes(
      t.status.toUpperCase()
    )
  );
  const pendingDecisions = decisions.filter((d) => d.status === "pending");
  const activeReservations = reservations.filter((r) => !r.released_at);
  const activeAgentsCount = agents.filter((a) => a.status !== "removed").length;
  const latestG3 = [...events].reverse().find((e) => e.type === "gate.g3_completed");
  const latestG4 = [...events].reverse().find((e) => e.type === "gate.g4_completed");
  const latestG5 = [...events].reverse().find((e) => e.type === "gate.g5_completed");
  const latestAcp = [...events].reverse().find((e) => e.type === "acp.update");
  const acpDeniedCount = events.filter((e) => e.type === "acp.permission_denied").length;
  const hasSnapshot = events.some((e) => e.type === "workspace.snapshot_saved");
  const projectLabel = run.project_id ?? project?.name ?? "workspace";
  const phaseNorm = run.phase.toLowerCase();
  const isTerminal = ["done", "completed", "stopped"].includes(phaseNorm);
  const isActiveBuild = ["planning", "architecture", "contracts", "wave1", "wave2", "building"].includes(
    phaseNorm
  );
  const canStartOrResume =
    (phaseNorm === "paused" ||
      phaseNorm === "failed" ||
      (phaseNorm === "planning" && tasks.length === 0 && pendingDecisions.length === 0)) &&
    Boolean(onStartBuild || onResumeBuild);
  const phasePct = resolvePhasePct(run.phase);

  const getActiveChoice = (d: DecisionRecord): string | undefined => {
    if (selectedChoice[d.id]) return selectedChoice[d.id];
    if (typeof d.recommendation === "string" && d.options.includes(d.recommendation)) {
      return d.recommendation;
    }
    return d.options[0];
  };

  const handleDecision = async (d: DecisionRecord, action: "approve" | "reject") => {
    setBusyId(d.id);
    try {
      const choice = action === "approve" ? getActiveChoice(d) : "reject";
      const feedback = feedbackById[d.id]?.trim();
      await onResolveDecision(d.id, {
        action,
        choice,
        feedback: feedback ? feedback : undefined,
      });
    } finally {
      setBusyId(null);
    }
  };

  return (
    <div className="flex-1 min-h-0 overflow-y-auto px-6 sm:px-10 py-8">
      <div className="max-w-[660px] mx-auto space-y-6 pb-8">
        {demoMode && (
          <div
            className="rounded-xl border px-3.5 py-2 flex items-center justify-between gap-3 text-[12px]"
            style={{
              backgroundColor: "var(--bg-surface)",
              borderColor: "var(--border-hairline)",
              color: "var(--ink-secondary)",
            }}
          >
            <span>Viewing interactive sample snapshot.</span>
            <button
              type="button"
              onClick={onOpenSettings}
              className="font-medium hover:underline shrink-0"
              style={{ color: "var(--accent)" }}
            >
              Settings
            </button>
          </div>
        )}

        {/* Quiet Chat Header Metadata & Live Pipeline Progress */}
        <div
          className="pb-3 border-b space-y-2.5 text-[12px] text-[var(--ink-muted)]"
          style={{ borderColor: "var(--border-hairline)" }}
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="min-w-0 truncate">
              <span className="font-medium text-[var(--ink-primary)]">
                {chatTitle ?? projectLabel}
              </span>
              <span className="mx-1.5">·</span>
              <span className="font-mono text-[11px]">{shortId(run.id, 12)}</span>
              <span className="mx-1.5">·</span>
              <span className="font-mono text-[11px] capitalize text-[var(--ink-secondary)]">
                {run.phase.replace(/_/g, " ")}
              </span>
            </div>
            <div className="flex items-center gap-3 shrink-0">
              {canStartOrResume && (
                <button
                  type="button"
                  disabled={actionBusy}
                  onClick={async () => {
                    setActionBusy(true);
                    try {
                      if (phaseNorm === "paused" && onResumeBuild) {
                        await onResumeBuild();
                      } else if (onStartBuild) {
                        await onStartBuild();
                      } else if (onResumeBuild) {
                        await onResumeBuild();
                      }
                    } finally {
                      setActionBusy(false);
                    }
                  }}
                  className="h-6 px-2.5 rounded-full inline-flex items-center gap-1 text-[11px] font-medium disabled:opacity-50"
                  style={{ backgroundColor: "var(--accent)", color: "#ffffff" }}
                >
                  <Play className="w-3 h-3" aria-hidden="true" />
                  <span>{phaseNorm === "paused" ? "Resume Build" : "Start Build"}</span>
                </button>
              )}
              {(phaseNorm === "done" || phaseNorm === "completed" || (wave1 && wave1.status === "merged")) &&
                onOpenPreview && (
                  <button
                    type="button"
                    onClick={onOpenPreview}
                    className="inline-flex items-center gap-1 text-[11.5px] font-medium hover:underline"
                    style={{ color: "var(--accent)" }}
                  >
                    <ExternalLink className="w-3 h-3" aria-hidden="true" />
                    <span>Open Live Preview</span>
                  </button>
                )}
              {(hasSnapshot || phaseNorm === "done" || phaseNorm === "completed" || (wave1 && wave1.status === "merged")) &&
                onOpenCode && (
                  <button
                    type="button"
                    onClick={onOpenCode}
                    className="inline-flex items-center gap-1 text-[11.5px] font-medium hover:underline"
                    style={{ color: "var(--accent)" }}
                  >
                    <FileCode2 className="w-3 h-3" aria-hidden="true" />
                    <span>Code &amp; Export</span>
                  </button>
                )}
              <button
                type="button"
                onClick={onOpenAgentsStudio}
                className="font-mono text-[11px] hover:underline"
                style={{ color: "var(--accent)" }}
              >
                {activeAgentsCount} active agents
              </button>
            </div>
          </div>

          <div className="space-y-1">
            <progress
              value={isActiveBuild && phasePct < 20 ? undefined : phasePct}
              max={100}
              aria-label="Build pipeline progress"
              className="w-full h-1.5 rounded-full overflow-hidden"
              style={{ accentColor: "var(--accent)" }}
            />
            <div className="flex items-center justify-between gap-2 text-[10.5px] font-mono text-[var(--ink-muted)]">
              {PIPELINE_STEPS.map((step) => {
                const active = phaseNorm === step.key;
                const reached = isTerminal ? step.key === "done" || phaseNorm !== "stopped" : phasePct >= step.pct;
                return (
                  <span
                    key={step.key}
                    style={
                      active
                        ? { color: "var(--accent)", fontWeight: 600 }
                        : reached
                          ? { color: "var(--ink-secondary)" }
                          : undefined
                    }
                  >
                    {step.label}
                  </span>
                );
              })}
            </div>
            {(latestG3 || latestG4 || latestG5 || latestAcp || acpDeniedCount > 0) && (
              <div className="flex flex-wrap items-center gap-2 pt-1 text-[10.5px] font-mono">
                {latestAcp && (
                  <span
                    className="px-2 py-0.5 rounded-full border max-w-[260px] truncate"
                    style={{
                      backgroundColor: "var(--accent-soft)",
                      borderColor: "var(--border-hairline)",
                      color: "var(--accent)",
                    }}
                    title={String(latestAcp.payload.text ?? latestAcp.payload.tool_name ?? "")}
                  >
                    ACP {String(latestAcp.payload.agent_id ?? "agent")}:{" "}
                    {String(
                      latestAcp.payload.tool_name ||
                        latestAcp.payload.text ||
                        latestAcp.payload.kind ||
                        "running"
                    )}
                  </span>
                )}
                {acpDeniedCount > 0 && (
                  <span
                    className="px-2 py-0.5 rounded-full border"
                    style={{
                      backgroundColor: "var(--status-warn-bg)",
                      borderColor: "var(--status-warn-border)",
                      color: "var(--status-warn)",
                    }}
                  >
                    {acpDeniedCount} guard {acpDeniedCount === 1 ? "block" : "blocks"}
                  </span>
                )}
                {latestG3 && (
                  <span
                    className="px-2 py-0.5 rounded-full border"
                    style={{
                      backgroundColor: "var(--bg-canvas)",
                      borderColor: "var(--border-hairline)",
                      color:
                        latestG3.payload.status === "verified" || latestG3.payload.status === "skipped"
                          ? "var(--status-nominal)"
                          : "var(--status-warn)",
                    }}
                  >
                    G3 {String(latestG3.payload.status ?? "ran")}
                  </span>
                )}
                {latestG4 && (
                  <span
                    className="px-2 py-0.5 rounded-full border"
                    style={{
                      backgroundColor: "var(--bg-canvas)",
                      borderColor: "var(--border-hairline)",
                      color: latestG4.payload.approved
                        ? "var(--status-nominal)"
                        : "var(--status-warn)",
                    }}
                  >
                    G4 {latestG4.payload.skipped ? "low-risk skip" : latestG4.payload.approved ? "approved" : "changes requested"}
                  </span>
                )}
                {latestG5 && (
                  <span
                    className="px-2 py-0.5 rounded-full border"
                    style={{
                      backgroundColor: "var(--bg-canvas)",
                      borderColor: "var(--border-hairline)",
                      color: latestG5.payload.passed
                        ? "var(--status-nominal)"
                        : "var(--status-danger)",
                    }}
                  >
                    G5 {latestG5.payload.passed ? "merged green" : "blocked"}
                  </span>
                )}
              </div>
            )}
          </div>
        </div>

        {/* Conversational Thread (Messages from `human_chat` thread) */}
        {messages.map((msg) => {
          const isHuman = msg.from_id === "human";
          if (isHuman) {
            return (
              <div key={msg.id} className="flex justify-end">
                <div
                  className="max-w-[480px] rounded-2xl px-4 py-3 font-serif text-[17.5px] leading-[1.5] text-[var(--ink-primary)]"
                  style={{ backgroundColor: "var(--bg-bubble)" }}
                >
                  {msg.body}
                </div>
              </div>
            );
          }
          return (
            <div key={msg.id} className="space-y-1">
              <p className="font-serif text-[18.5px] leading-[1.6] text-[var(--ink-primary)]">
                {msg.body}
              </p>
              {msg.created_at && (
                <div className="text-[11px] font-mono text-[var(--ink-muted)]">
                  orchestrator · {formatShortTime(msg.created_at)}
                </div>
              )}
            </div>
          );
        })}

        {/* Wave Progress & Task Summary (Only shown once tasks exist for this run) */}
        {tasks.length > 0 && (
          <div className="space-y-3 pt-1">
            {wave1 && (
              <p className="font-serif text-[19px] leading-[1.55] text-[var(--ink-primary)]">
                {wave1.status === "merged" ? (
                  <>
                    Wave 1 Foundation for{" "}
                    <span className="font-semibold">{projectLabel}</span> is complete — all{" "}
                    {wave1.merged} core tasks merged cleanly to main.
                  </>
                ) : (
                  <>
                    Wave 1 Foundation is {wave1.status} ({wave1.merged}/{wave1.total} merged).
                  </>
                )}
              </p>
            )}

            {wave2 && (
              <p className="font-serif text-[18px] leading-[1.6] text-[var(--ink-secondary)]">
                Wave 2 feature execution is {wave2.status} ({wave2.merged}/{wave2.total} merged,{" "}
                {wave2.inFlight} in flight).
              </p>
            )}

            {highlightedTasks.length > 0 && (
              <ul className="space-y-2.5 pl-5 list-disc marker:text-[var(--ink-muted)]">
                {highlightedTasks.slice(0, 4).map((t) => {
                  const locks = activeLocksByTask.get(t.id) ?? [];
                  return (
                    <li
                      key={t.id}
                      className="font-serif text-[17px] leading-[1.55] text-[var(--ink-primary)]"
                    >
                      <span className="font-semibold">{t.title}</span>
                      <span className="text-[var(--ink-secondary)]">
                        {" — "}
                        {t.status.replace(/_/g, " ").toLowerCase()} (W{t.wave} {t.domain}
                        {locks.length > 0
                          ? `, locked ${locks[0].path.replace(/\/$/, "").split("/").pop()}`
                          : ""}
                        ).
                      </span>
                    </li>
                  );
                })}
              </ul>
            )}

            <div className="pt-0.5 text-center">
              <button
                type="button"
                onClick={onOpenWorkspaceTasks}
                className="text-[13.5px] font-medium hover:underline transition-colors"
                style={{ color: "var(--accent)" }}
              >
                View all {tasks.length} tasks
              </button>
            </div>
          </div>
        )}

        {/* Inline Pending Decision Cards */}
        {pendingDecisions.length > 0 && (
          <div className="space-y-4">
            <p className="font-serif text-[19px] leading-[1.55] text-[var(--ink-primary)]">
              {pendingDecisions.length === 1
                ? "One decision needs your sign-off before agents continue:"
                : `${pendingDecisions.length} decisions need your sign-off before agents continue:`}
            </p>

            <div className="space-y-3">
              {pendingDecisions.map((d) => {
                const isSecurity = d.category === "security" || d.category === "release_infra";
                const confPct = d.confidence != null ? Math.round(d.confidence * 100) : null;
                const activeChoice = getActiveChoice(d);
                const noteOpen = Boolean(showNote[d.id]);
                const isBusy = busyId === d.id;

                return (
                  <article
                    key={d.id}
                    className="rounded-2xl border p-4 sm:p-5 space-y-3.5"
                    style={{
                      backgroundColor: "var(--bg-surface)",
                      borderColor: isSecurity
                        ? "var(--status-danger-border)"
                        : "var(--border-hairline)",
                    }}
                  >
                    <div className="flex items-start justify-between gap-3">
                      <div>
                        <div className="flex items-center gap-2 text-[12px]">
                          <span
                            className="font-medium capitalize"
                            style={{
                              color: isSecurity ? "var(--status-danger)" : "var(--accent)",
                            }}
                          >
                            {d.category.replace(/_/g, " ")}
                          </span>
                          {confPct !== null && (
                            <span className="text-[var(--ink-muted)] tabular">
                              · {confPct}% confidence
                            </span>
                          )}
                        </div>
                        <h3 className="mt-1 text-[15px] font-semibold text-[var(--ink-primary)]">
                          {d.title}
                        </h3>
                      </div>
                      {d.reversibility && (
                        <span className="text-[11.5px] text-[var(--ink-muted)] shrink-0">
                          {d.reversibility} reversibility
                        </span>
                      )}
                    </div>

                    <p className="text-[13.5px] leading-relaxed text-[var(--ink-secondary)]">
                      {d.context}
                    </p>

                    {d.options.length > 0 && (
                      <div className="flex flex-wrap gap-2">
                        {d.options.map((opt) => {
                          const optStr = typeof opt === "string" ? opt : String(opt);
                          const active = activeChoice === optStr;
                          const isRec = d.recommendation === opt;
                          return (
                            <button
                              key={optStr}
                              type="button"
                              onClick={() =>
                                setSelectedChoice((prev) => ({ ...prev, [d.id]: optStr }))
                              }
                              aria-pressed={active}
                              className="px-3 py-1.5 rounded-full border text-[12.5px] transition-colors"
                              style={
                                active
                                  ? {
                                      backgroundColor: "var(--bg-active)",
                                      borderColor: "var(--border-strong)",
                                      color: "var(--ink-primary)",
                                      fontWeight: 500,
                                    }
                                  : {
                                      backgroundColor: "transparent",
                                      borderColor: "var(--border-hairline)",
                                      color: "var(--ink-secondary)",
                                    }
                              }
                            >
                              {formatOption(optStr)}
                              {isRec && (
                                <span
                                  className="ml-1.5 text-[11px]"
                                  style={{ color: "var(--accent)" }}
                                >
                                  · rec
                                </span>
                              )}
                            </button>
                          );
                        })}
                      </div>
                    )}

                    {noteOpen && (
                      <input
                        type="text"
                        value={feedbackById[d.id] ?? ""}
                        onChange={(e) =>
                          setFeedbackById((prev) => ({ ...prev, [d.id]: e.target.value }))
                        }
                        placeholder="Optional guidance for the agents…"
                        aria-label={`Optional guidance for ${d.title}`}
                        className="w-full h-9 px-3.5 rounded-xl border text-[13px] placeholder:text-[var(--ink-muted)]"
                        style={{
                          backgroundColor: "var(--bg-canvas)",
                          borderColor: "var(--border-hairline)",
                          color: "var(--ink-primary)",
                        }}
                      />
                    )}

                    <div className="flex items-center gap-2 pt-0.5">
                      <button
                        type="button"
                        disabled={isBusy}
                        onClick={() => handleDecision(d, "approve")}
                        className="h-9 px-4 rounded-full inline-flex items-center gap-1.5 text-[13px] font-medium transition-opacity hover:opacity-90 disabled:opacity-50"
                        style={{ backgroundColor: "var(--accent)", color: "#ffffff" }}
                      >
                        <Check className="w-3.5 h-3.5" />
                        Approve
                      </button>
                      <button
                        type="button"
                        disabled={isBusy}
                        onClick={() => handleDecision(d, "reject")}
                        className="h-9 px-3.5 rounded-full border inline-flex items-center gap-1 text-[13px] font-medium transition-colors hover:bg-[var(--bg-hover)] disabled:opacity-50"
                        style={{
                          borderColor: "var(--border-hairline)",
                          color: "var(--ink-secondary)",
                        }}
                      >
                        <X className="w-3.5 h-3.5" />
                        Reject
                      </button>
                      {!noteOpen && (
                        <button
                          type="button"
                          onClick={() => setShowNote((prev) => ({ ...prev, [d.id]: true }))}
                          className="h-9 px-3 rounded-full inline-flex items-center gap-1.5 text-[12.5px] text-[var(--ink-muted)] hover:text-[var(--ink-primary)] hover:bg-[var(--bg-hover)]"
                        >
                          <MessageSquarePlus className="w-3.5 h-3.5" />
                          Add note
                        </button>
                      )}
                    </div>
                  </article>
                );
              })}
            </div>

            <div className="text-center">
              <button
                type="button"
                onClick={() => onOpenInspector("decisions")}
                className="text-[13.5px] font-medium hover:underline"
                style={{ color: "var(--accent)" }}
              >
                Open Decisions inbox
              </button>
            </div>
          </div>
        )}

        {/* Active Write Locks Compact Card */}
        {activeReservations.length > 0 && (
          <div
            className="rounded-2xl border px-4 py-3.5 flex items-center justify-between gap-3"
            style={{
              backgroundColor: "var(--bg-surface)",
              borderColor: "var(--border-hairline)",
            }}
          >
            <div className="flex items-center gap-2.5 min-w-0">
              <Lock className="w-4 h-4 shrink-0" style={{ color: "var(--accent)" }} />
              <div className="min-w-0">
                <div className="text-[13.5px] font-medium text-[var(--ink-primary)]">
                  {activeReservations.length} active write{" "}
                  {activeReservations.length === 1 ? "lock" : "locks"}
                </div>
                <div className="font-mono text-[11.5px] text-[var(--ink-muted)] truncate">
                  {activeReservations
                    .slice(0, 2)
                    .map((r) => r.path)
                    .join(" · ")}
                </div>
              </div>
            </div>
            <button
              type="button"
              onClick={() => onOpenInspector("outbox")}
              className="text-[12.5px] font-medium shrink-0 hover:underline"
              style={{ color: "var(--accent)" }}
            >
              Outbox ({events.length})
            </button>
          </div>
        )}

        {/* Persisted Gotchas / Operator Notes */}
        {notes.map((note) => {
          const isGotcha = note.kind === "gotcha";
          return (
            <div key={note.id} className="space-y-1.5">
              <div className="flex justify-end">
                <div
                  className="max-w-[440px] rounded-2xl px-4 py-3 font-serif text-[17px] leading-[1.5] text-[var(--ink-primary)]"
                  style={{ backgroundColor: "var(--bg-bubble)" }}
                >
                  {isGotcha && (
                    <span
                      className="block font-sans text-[11px] font-semibold uppercase tracking-wide mb-1"
                      style={{ color: "var(--status-warn)" }}
                    >
                      Gotcha
                    </span>
                  )}
                  {note.body}
                </div>
              </div>
              <p className="font-serif text-[15.5px] text-[var(--ink-muted)] text-right">
                Logged to Blackboard
                {note.created_at ? ` at ${formatShortTime(note.created_at)}` : ""}
              </p>
            </div>
          );
        })}
      </div>
    </div>
  );
}
