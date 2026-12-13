import React from "react";
import ReactDOM from "react-dom/client";
import { App } from "./App";
import { CloudAuthShell } from "./components/AuthGate";
import "./index.css";

const clerkPublishableKey = (
  (import.meta.env.VITE_CLERK_PUBLISHABLE_KEY as string | undefined) ?? ""
).trim();

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    {clerkPublishableKey ? <CloudAuthShell publishableKey={clerkPublishableKey} /> : <App />}
  </React.StrictMode>
);
