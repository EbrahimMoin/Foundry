import { useEffect, useState } from "react";
import {
  Cloud,
  ExternalLink,
  Monitor,
  Play,
  RefreshCw,
  Smartphone,
  Square,
  Tablet,
  Terminal,
} from "lucide-react";
import { api, isCloudBackendConfigured } from "../api";
import type { PreviewEnv, PreviewUrlResponse } from "../types";

interface PreviewPanelProps {
  runId: string | null;
}

type ViewportSize = "desktop" | "tablet" | "mobile";

const VIEWPORT_WIDTHS: Record<ViewportSize, string> = {
  desktop: "100%",
  tablet: "768px",
  mobile: "390px",
};

const PREVIEW_ENVS: readonly PreviewEnv[] = ["sandbox", "local", "staging", "production"];

function isSafePreviewUrl(rawUrl: string | null | undefined): string | null {
  if (!rawUrl) return null;
  try {
    const parsed = new URL(rawUrl);
    if (parsed.protocol === "https:") return parsed.toString();
    if (
      parsed.protocol === "http:" &&
      (parsed.hostname === "127.0.0.1" || parsed.hostname === "localhost")
    ) {
      return parsed.toString();
    }
    return null;
  } catch {
    return null;
  }
}

export function PreviewPanel({ runId }: PreviewPanelProps) {
  const [env, setEnv] = useState<PreviewEnv>(() =>
    isCloudBackendConfigured() ? "sandbox" : "local"
  );
  const [target, setTarget] = useState<"frontend" | "backend">("frontend");
  const [viewport, setViewport] = useState<ViewportSize>("desktop");
  const [data, setData] = useState<PreviewUrlResponse | null>(null);
  const [reloadTick, setReloadTick] = useState(0);
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  useEffect(() => {
    if (!runId) {
      setData(null);
      setActionError(null);
      return;
    }
    let active = true;
    api
      .getPreviewUrl(runId, env)
      .then((res) => {
        if (active) {
          setData(res);
          setActionError(null);
        }
      })
      .catch((err) => {
        if (active) {
          setData({ run_id: runId, env, url: null, available: false });
          setActionError(err instanceof Error ? err.message : null);
        }
      });
    return () => {
      active = false;
    };
  }, [runId, env, reloadTick]);

  const safeUrl = isSafePreviewUrl(data?.url);

  const handleStartSandbox = async () => {
    if (!runId || busy) return;
    setBusy(true);
    setActionError(null);
    try {
      const port = target === "backend" ? 8000 : 5173;
      const res = await api.startSandboxPreview(runId, { port, target });
      setData(res);
      setReloadTick((t) => t + 1);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "Failed to start Modal sandbox");
    } finally {
      setBusy(false);
    }
  };

  const handleStopSandbox = async () => {
    if (!runId || busy) return;
    setBusy(true);
    setActionError(null);
    try {
      const res = await api.stopSandboxPreview(runId);
      setData(res);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "Failed to stop Modal sandbox");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="flex flex-col h-full min-h-0">
      <div
        className="shrink-0 px-4 py-2 border-b flex flex-wrap items-center justify-between gap-2.5"
        style={{
          borderColor: "var(--border-hairline)",
          backgroundColor: "var(--bg-surface)",
        }}
      >
        <div className="flex items-center gap-2 flex-wrap">
          <div
            className="inline-flex items-center rounded-[5px] border p-0.5 text-[11px] font-medium"
            style={{
              backgroundColor: "var(--bg-recessed)",
              borderColor: "var(--border-hairline)",
            }}
            role="group"
            aria-label="Preview environment"
          >
            {PREVIEW_ENVS.map((e) => (
              <button
                key={e}
                type="button"
                onClick={() => setEnv(e)}
                className="px-2 py-0.5 rounded-[4px] capitalize transition-colors"
                style={
                  env === e
                    ? { backgroundColor: "var(--bg-surface)", color: "var(--ink-primary)" }
                    : { color: "var(--ink-muted)" }
                }
              >
                {e}
              </button>
            ))}
          </div>

          <div
            className="inline-flex items-center rounded-[5px] border p-0.5"
            style={{
              backgroundColor: "var(--bg-recessed)",
              borderColor: "var(--border-hairline)",
            }}
            role="group"
            aria-label="Preview viewport width"
          >
            {(
              [
                { key: "desktop", icon: Monitor, label: "Desktop viewport" },
                { key: "tablet", icon: Tablet, label: "Tablet viewport (768px)" },
                { key: "mobile", icon: Smartphone, label: "Mobile viewport (390px)" },
              ] as const
            ).map(({ key, icon: Icon, label }) => (
              <button
                key={key}
                type="button"
                onClick={() => setViewport(key)}
                title={label}
                aria-label={label}
                aria-pressed={viewport === key}
                className="p-1 rounded-[4px] transition-colors"
                style={
                  viewport === key
                    ? { backgroundColor: "var(--bg-surface)", color: "var(--ink-primary)" }
                    : { color: "var(--ink-muted)" }
                }
              >
                <Icon className="w-3.5 h-3.5" />
              </button>
            ))}
          </div>

          {env === "sandbox" && runId && (
            <div className="flex items-center gap-1.5">
              <div
                className="inline-flex items-center rounded-[5px] border p-0.5 text-[11px] font-medium"
                style={{
                  backgroundColor: "var(--bg-recessed)",
                  borderColor: "var(--border-hairline)",
                }}
                role="group"
                aria-label="Sandbox preview target"
              >
                {(["frontend", "backend"] as const).map((t) => (
                  <button
                    key={t}
                    type="button"
                    disabled={busy}
                    onClick={() => setTarget(t)}
                    className="px-2 py-0.5 rounded-[4px] capitalize transition-colors disabled:opacity-50"
                    style={
                      target === t
                        ? { backgroundColor: "var(--bg-surface)", color: "var(--ink-primary)" }
                        : { color: "var(--ink-muted)" }
                    }
                  >
                    {t}
                  </button>
                ))}
              </div>

              {data?.available ? (
                <button
                  type="button"
                  disabled={busy}
                  onClick={handleStopSandbox}
                  className="h-7 px-2.5 rounded-[5px] border text-[11px] font-medium inline-flex items-center gap-1.5 hover:bg-[var(--bg-hover)] disabled:opacity-50"
                  style={{
                    backgroundColor: "var(--bg-elevated)",
                    borderColor: "var(--border-hairline)",
                    color: "var(--ink-primary)",
                  }}
                >
                  <Square className="w-3 h-3" />
                  <span>{busy ? "Stopping…" : "Stop VM"}</span>
                </button>
              ) : (
                <button
                  type="button"
                  disabled={busy}
                  onClick={handleStartSandbox}
                  className="h-7 px-2.5 rounded-[5px] text-[11px] font-medium inline-flex items-center gap-1.5 disabled:opacity-50"
                  style={{
                    backgroundColor: "var(--accent)",
                    color: "#ffffff",
                  }}
                >
                  <Play className="w-3 h-3" />
                  <span>{busy ? "Booting Modal VM…" : "Start Preview"}</span>
                </button>
              )}
            </div>
          )}
        </div>

        <div className="flex items-center gap-2 flex-1 max-w-md min-w-[200px]">
          <div
            className="flex-1 h-7 rounded-[5px] border px-2.5 flex items-center justify-between gap-2 font-mono text-[11px] truncate"
            style={{
              backgroundColor: "var(--bg-recessed)",
              borderColor: "var(--border-hairline)",
              color: safeUrl ? "var(--ink-secondary)" : "var(--ink-muted)",
            }}
          >
            <span className="truncate">
              {safeUrl ?? `No ${env} endpoint active`}
            </span>
            <span
              className="w-1.5 h-1.5 rounded-full shrink-0"
              style={{
                backgroundColor: data?.available && safeUrl ? "var(--status-nominal)" : "var(--ink-muted)",
              }}
            />
          </div>

          <button
            type="button"
            onClick={() => setReloadTick((t) => t + 1)}
            title="Reload preview"
            aria-label="Reload preview"
            className="h-7 w-7 rounded-[5px] border flex items-center justify-center shrink-0 hover:bg-[var(--bg-hover)]"
            style={{
              backgroundColor: "var(--bg-elevated)",
              borderColor: "var(--border-hairline)",
              color: "var(--ink-secondary)",
            }}
          >
            <RefreshCw className="w-3.5 h-3.5" />
          </button>

          {data?.available && safeUrl && (
            <a
              href={safeUrl}
              target="_blank"
              rel="noopener noreferrer"
              title="Open preview in new tab"
              aria-label="Open preview in new tab"
              className="h-7 w-7 rounded-[5px] border flex items-center justify-center shrink-0 hover:bg-[var(--bg-hover)]"
              style={{
                backgroundColor: "var(--bg-elevated)",
                borderColor: "var(--border-hairline)",
                color: "var(--ink-secondary)",
              }}
            >
              <ExternalLink className="w-3.5 h-3.5" />
            </a>
          )}
        </div>
      </div>

      {actionError && (
        <div
          role="status"
          className="shrink-0 px-4 py-1.5 border-b text-[11.5px]"
          style={{
            backgroundColor: "var(--bg-elevated)",
            borderColor: "var(--border-hairline)",
            color: "var(--status-critical, #b91c1c)",
          }}
        >
          {actionError}
        </div>
      )}

      <div
        className="flex-1 min-h-0 overflow-auto p-4 flex justify-center"
        style={{ backgroundColor: "var(--bg-recessed)" }}
      >
        <div
          className="h-full min-h-[340px] rounded-[8px] border overflow-hidden transition-[width] duration-200 flex flex-col"
          style={{
            width: VIEWPORT_WIDTHS[viewport],
            maxWidth: "100%",
            backgroundColor: "var(--bg-surface)",
            borderColor: "var(--border-strong)",
          }}
        >
          {data?.available && safeUrl ? (
            <iframe
              key={`${safeUrl}-${reloadTick}`}
              src={safeUrl}
              title={`Foundry ${env} live preview`}
              sandbox="allow-scripts allow-same-origin allow-forms allow-popups"
              referrerPolicy="no-referrer"
              allow="camera 'none'; microphone 'none'; geolocation 'none'"
              className="w-full flex-1 border-0 bg-white"
            />
          ) : (
            <div className="flex-1 flex flex-col items-center justify-center p-8 text-center">
              <div
                className="w-10 h-10 rounded-[8px] border flex items-center justify-center mb-3"
                style={{
                  backgroundColor: "var(--bg-elevated)",
                  borderColor: "var(--border-hairline)",
                  color: "var(--ink-muted)",
                }}
              >
                {env === "sandbox" ? (
                  <Cloud className="w-5 h-5" />
                ) : (
                  <Terminal className="w-5 h-5" />
                )}
              </div>
              <h3 className="text-[14px] font-semibold text-[var(--ink-primary)]">
                {env === "sandbox"
                  ? "Cloud sandbox preview is idle"
                  : env === "local"
                    ? "Local runtime preview not connected"
                    : `No ${env} deployment configured`}
              </h3>
              <p className="mt-1.5 text-[12px] text-[var(--ink-secondary)] max-w-sm leading-relaxed">
                {env === "sandbox"
                  ? data?.detail ??
                    "Launch an isolated Modal microVM with an encrypted HTTPS tunnel to preview this run without installing Docker locally."
                  : env === "local"
                    ? "Foundry binds local previews when running the local daemon against your workspace."
                    : `Promote a verified release candidate to attach a ${env} preview URL.`}
              </p>
              {runId && env === "sandbox" && (
                <button
                  type="button"
                  disabled={busy}
                  onClick={handleStartSandbox}
                  className="mt-4 h-8 px-3.5 rounded-[6px] text-[12px] font-medium inline-flex items-center gap-1.5 disabled:opacity-50"
                  style={{
                    backgroundColor: "var(--accent)",
                    color: "#ffffff",
                  }}
                >
                  <Play className="w-3.5 h-3.5" />
                  <span>{busy ? "Starting Modal Sandbox…" : "Start Cloud Preview"}</span>
                </button>
              )}
              {runId && env === "local" && (
                <code
                  className="mt-4 px-3 py-1.5 rounded-[5px] border font-mono text-[11px]"
                  style={{
                    backgroundColor: "var(--bg-recessed)",
                    borderColor: "var(--border-hairline)",
                    color: "var(--ink-secondary)",
                  }}
                >
                  foundry serve
                </code>
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
