import type { Metadata } from "next";
import { connection } from "next/server";
import type { ReactNode } from "react";
import "@fontsource/inter/latin-400.css";
import "@fontsource/inter/latin-500.css";
import "@fontsource/inter/latin-600.css";
import "@fontsource/inter/latin-700.css";
import { Shell } from "@/components/shell";
import { WorkspaceProvider } from "@/components/workspace";
import { loadWorkspace } from "@/lib/load-workspace";
import "./globals.css";
import "./workspace.css";

export const metadata: Metadata = {
  title: "EnterpriseOps",
  description: "Evidence-based incident investigation and enterprise integration readiness.",
  icons: { icon: "/assets/enterpriseops-mark.png" },
};

export default async function RootLayout({ children }: { children: ReactNode }) {
  await connection();
  const demo = process.env.ENTERPRISEOPS_PUBLIC_DEMO === "1";
  if (demo && (process.env.ENTERPRISEOPS_API_URL || process.env.ENTERPRISEOPS_OIDC_ISSUER)) {
    throw new Error("Isolate the public simulator from private services.");
  }
  const workspace = await loadWorkspace();
  return (
    <html lang="en">
      <body>
        <WorkspaceProvider workspace={workspace} demo={demo}>
          <Shell today={new Date().toISOString().slice(0, 10)}>{children}</Shell>
        </WorkspaceProvider>
      </body>
    </html>
  );
}
