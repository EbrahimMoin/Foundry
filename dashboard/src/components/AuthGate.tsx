import { useEffect, useState } from "react";
import { ClerkProvider, SignIn, UserButton, useAuth, useUser } from "@clerk/react";
import { Sparkles } from "lucide-react";
import { App } from "../App";
import { setAuthTokenProvider } from "../api";

function SidebarAccountBadge({ collapsed = false }: { collapsed?: boolean }) {
  const { user } = useUser();
  const displayName =
    user?.fullName || user?.firstName || user?.username || "Signed in";
  const primaryEmail = user?.primaryEmailAddress?.emailAddress ?? "";

  return (
    <div
      className={`flex items-center gap-2.5 rounded-xl py-1.5 ${
        collapsed ? "justify-center px-0" : "px-2.5"
      }`}
    >
      <UserButton />
      {!collapsed && (
        <div className="min-w-0 flex-1">
          <div className="text-[12.5px] font-medium truncate text-[var(--ink-primary)]">
            {displayName}
          </div>
          {primaryEmail && (
            <div className="text-[11px] truncate text-[var(--ink-muted)]">{primaryEmail}</div>
          )}
        </div>
      )}
    </div>
  );
}

function ClerkAuthBoundary() {
  const { isLoaded, isSignedIn, getToken } = useAuth();
  const [tokenReady, setTokenReady] = useState(false);

  useEffect(() => {
    if (isLoaded && isSignedIn) {
      setAuthTokenProvider(() => getToken());
      setTokenReady(true);
      return () => {
        setAuthTokenProvider(null);
        setTokenReady(false);
      };
    }
    setAuthTokenProvider(null);
    setTokenReady(false);
    return undefined;
  }, [isLoaded, isSignedIn, getToken]);

  if (!isLoaded || (isSignedIn && !tokenReady)) {
    return (
      <main
        className="h-full w-full flex items-center justify-center p-6"
        style={{ backgroundColor: "var(--bg-canvas)", color: "var(--ink-primary)" }}
      >
        <div className="text-center space-y-2" role="status" aria-live="polite">
          <div
            className="w-9 h-9 rounded-full mx-auto flex items-center justify-center border"
            style={{
              backgroundColor: "var(--bg-surface)",
              borderColor: "var(--border-hairline)",
            }}
          >
            <Sparkles className="w-4 h-4" style={{ color: "var(--accent)" }} />
          </div>
          <p className="text-[13px] text-[var(--ink-secondary)]">Connecting to Foundry…</p>
        </div>
      </main>
    );
  }

  if (!isSignedIn) {
    return (
      <main
        className="h-full w-full overflow-y-auto flex flex-col items-center justify-center p-6 gap-5"
        style={{ backgroundColor: "var(--bg-canvas)", color: "var(--ink-primary)" }}
      >
        <div className="text-center max-w-md space-y-2">
          <div className="inline-flex items-center gap-2 px-3 py-1 rounded-full border text-[11.5px] text-[var(--ink-secondary)]"
            style={{
              backgroundColor: "var(--bg-surface)",
              borderColor: "var(--border-hairline)",
            }}
          >
            <Sparkles className="w-3.5 h-3.5" style={{ color: "var(--accent)" }} />
            <span>Foundry Control Plane</span>
          </div>
          <h1 className="font-display text-[32px] font-medium tracking-tight">
            Sign in to Foundry
          </h1>
          <p className="text-[13.5px] text-[var(--ink-secondary)] leading-relaxed">
            Access your contract-first workspaces, 3-layer agent hierarchy, and encrypted API
            keys.
          </p>
        </div>
        <SignIn routing="hash" />
      </main>
    );
  }

  return <App accountSlot={(collapsed) => <SidebarAccountBadge collapsed={collapsed} />} />;
}

export function CloudAuthShell({ publishableKey }: { publishableKey: string }) {
  return (
    <ClerkProvider publishableKey={publishableKey}>
      <ClerkAuthBoundary />
    </ClerkProvider>
  );
}
