"use client";

import Image from "next/image";
import Link from "next/link";
import { usePathname } from "next/navigation";
import {
  IconAlertTriangle, IconCheckbox, IconDatabase, IconLayoutDashboard, IconMenu2,
  IconPlayerPlay, IconPlug, IconShieldLock, IconChartBar, IconBuildingStore, IconX,
} from "@tabler/icons-react";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { formatDate } from "./workflow-ui";
import { isRunning } from "@/lib/simulation";
import { useWorkspace } from "./workspace";

const navigation = [
  { label: "Overview", Icon: IconLayoutDashboard, href: "/" },
  { label: "Incidents", Icon: IconAlertTriangle, href: "/incidents" },
  { label: "Approvals", Icon: IconCheckbox, href: "/approvals" },
  { label: "Data Readiness", Icon: IconDatabase, href: "/readiness" },
  { label: "Integrations", Icon: IconPlug, href: "/integrations" },
  { label: "Agent Runs", Icon: IconPlayerPlay, href: "/runs" },
  { label: "Evaluations", Icon: IconChartBar, href: "/evaluations" },
];

interface SidebarProps {
  activePath: string;
  onClose?: () => void;
  onNavigate?: () => void;
}

function SidebarLinks({ activePath, onClose, onNavigate }: SidebarProps) {
  const { scenario } = useWorkspace();
  return (
    <div className="sidebar-content">
      <div className="sidebar-heading">
        <Link className="brand" href="/" onNavigate={onNavigate}>
          <Image src="/assets/enterpriseops-mark.png" width={32} height={42} alt="" />
          EnterpriseOps
        </Link>
        {onClose && (
          <button className="icon-button" type="button" aria-label="Close navigation" onClick={onClose}>
            <IconX size={22} aria-hidden="true" />
          </button>
        )}
      </div>
      <nav aria-label="Main navigation">
        {navigation.map(({ label, Icon, href }) => (
          <Link key={href} className={activePath === href ? "nav-item active" : "nav-item"} href={href}
            aria-current={activePath === href ? "page" : undefined} onNavigate={onNavigate}>
            <Icon size={19} stroke={1.7} aria-hidden="true" />{label}
            {href === "/approvals" && scenario.status === "awaiting_approval" &&
              <span className="approval-count">1</span>}
          </Link>
        ))}
      </nav>
      <div className="session-note"><IconShieldLock size={19} />
        <div><strong>Isolated session</strong><br />Changes are simulated</div>
      </div>
    </div>
  );
}

export function Shell({ children, today }: { children: ReactNode; today: string }) {
  const { workspace, scenario, selectCustomer, demo, busy, error, reconnect } = useWorkspace();
  const pathname = usePathname();
  const reviewingRun = pathname.startsWith("/approvals/");
  const investigatingRun = reviewingRun && pathname.endsWith("/investigation");
  const viewingActivity = reviewingRun && pathname.endsWith("/activity");
  const activePath = viewingActivity ? "/runs" : investigatingRun || pathname.startsWith("/incidents/") ? "/incidents" :
    reviewingRun ? "/approvals" : pathname;
  const drawer = useRef<HTMLDialogElement>(null);
  const content = useRef<HTMLElement>(null);
  const [menuOpen, setMenuOpen] = useState(false);

  useEffect(() => {
    if (drawer.current?.open) drawer.current.close();
  }, [pathname]);

  useEffect(() => {
    const mobile = window.matchMedia("(max-width: 780px)");
    function handleResize(event: MediaQueryListEvent) {
      if (!event.matches && drawer.current?.open) {
        drawer.current.close();
        content.current?.focus({ preventScroll: true });
      }
    }
    mobile.addEventListener("change", handleResize);
    return () => mobile.removeEventListener("change", handleResize);
  }, []);

  function openMenu() {
    const dialog = drawer.current;
    if (!dialog || dialog.open) return;
    dialog.showModal();
    dialog.querySelector("button")?.focus();
    setMenuOpen(true);
  }

  return (
    <div className="app-shell" data-workspace-source={workspace.source}>
      <a className="skip-link" href="#main-content" onClick={event => {
        event.preventDefault();
        content.current?.focus();
        content.current?.scrollIntoView();
      }}>Skip to content</a>
      <aside className="sidebar"><SidebarLinks activePath={activePath} /></aside>
      <dialog ref={drawer} id="workspace-navigation" className="mobile-drawer" aria-label="Workspace navigation"
        onClose={() => setMenuOpen(false)}
        onClick={event => { if (event.target === event.currentTarget) event.currentTarget.close(); }}>
        <SidebarLinks activePath={activePath}
          onClose={() => drawer.current?.close()}
          onNavigate={() => {
            drawer.current?.close();
            content.current?.focus({ preventScroll: true });
          }}
        />
      </dialog>
      <div className="workspace">
        <header className="topbar">
          <button className="icon-button mobile-menu" type="button" aria-label="Open navigation"
            aria-expanded={menuOpen} aria-haspopup="dialog" aria-controls="workspace-navigation" onClick={openMenu}>
            <IconMenu2 size={23} aria-hidden="true" />
          </button>
          <div className="section-path">Workspace <span>/</span>
            <strong>{navigation.find(item => item.href === activePath)?.label}</strong>
          </div>
          {!reviewingRun && <label className="tenant-select">
            <span className="customer-label"><IconBuildingStore size={18} />Customer</span>
            <select aria-label="Customer" name="customer" value={scenario.fixture.investigation.customer.id}
              disabled={busy || !!error || isRunning(scenario.status)} onChange={event => selectCustomer(event.target.value)}>
              {workspace.scenarios.map(({ investigation: { customer } }) => (
                <option key={customer.id} value={customer.id}>{customer.name}</option>
              ))}
            </select>
          </label>}
          <span className="prototype-label" role="status">
            {demo && busy ? "Connecting…" : error ? "Offline" : viewingActivity ? "Run activity" :
              investigatingRun ? "Run investigation" : reviewingRun ? "Run review" : <time dateTime={today}>{formatDate(today)}</time>}
          </span>
        </header>
        {error && <div className="demo-alert" role="alert">{error}
          <button className="button secondary" onClick={reconnect}>Reconnect</button>
          <Link href="/runs">Recorded runs</Link>
        </div>}
        <main id="main-content" ref={content} tabIndex={-1}>{children}</main>
      </div>
    </div>
  );
}
