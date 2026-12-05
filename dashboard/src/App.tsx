import { useEffect } from "react";
import { Navigate, Route, Routes, useLocation } from "react-router-dom";
import { Header } from "./components/Header";
import { ViewerProvider } from "./components/DocumentViewer";
import { Sidebar } from "./components/Sidebar";
import { useAuth } from "./auth/AuthContext";
import { Ask } from "./pages/Ask";
import { Documents } from "./pages/Documents";
import { History } from "./pages/History";
import { Login } from "./pages/Login";
import { Progress } from "./pages/Progress";
import { Dashboards } from "./pages/Dashboards";
import { SIDEBAR_PAD, SidebarProvider, useSidebar } from "./sidebarState";

function RequireAuth({ children }: { children: React.ReactNode }) {
  const { token } = useAuth();
  if (!token) return <Navigate to="/login" replace />;
  return <>{children}</>;
}

function Layout({ children }: { children: React.ReactNode }) {
  // The tabs live in the fixed Header (pt-12 below reserves its height).
  // The Sidebar — chats and Scope — only exists for Ask, so every other
  // page gets the full width. It is lg:fixed (see Sidebar.tsx) so it stays
  // put while Ask's growing chat thread scrolls underneath; lg:pl-[300px]
  // reserves the space it takes out of flow, as padding (not margin) so
  // `main` itself still spans the full remaining width — letting the
  // inner mx-auto max-w-7xl center within THAT, the same way Ask's fixed
  // composer bar centers its own content. A margin would just shift the
  // max-w-7xl block rightward without giving it room to center.
  const pathname = useLocation().pathname;
  const onAsk = pathname === "/ask";
  const { collapsed, drawerOpen, setDrawerOpen } = useSidebar();
  const search = useLocation().search;
  // the Documents table and its folder tree use the whole width; other pages stay centered
  const fullWidth = pathname === "/documents";

  // the chats-and-scope drawer closes once a chat or scope is picked (the URL changes), on Escape, or leaving Ask
  useEffect(() => {
    setDrawerOpen(false);
  }, [pathname, search, setDrawerOpen]);
  useEffect(() => {
    if (!drawerOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setDrawerOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [drawerOpen, setDrawerOpen]);

  return (
    <div className="min-h-screen pt-12 text-[14px] text-[var(--ink)]">
      <Header />
      {onAsk && <Sidebar />}
      {onAsk && drawerOpen && (
        <div className="fixed inset-x-0 bottom-0 top-12 z-30 bg-black/40 lg:hidden" onClick={() => setDrawerOpen(false)} />
      )}
      <main className={`${onAsk ? (collapsed ? SIDEBAR_PAD.closed : SIDEBAR_PAD.open) : ""} transition-[width,padding] duration-200 ease-in-out motion-reduce:transition-none`}>
        <div className={fullWidth ? "px-6 py-7" : "mx-auto max-w-7xl px-6 py-7"}>{children}</div>
      </main>
    </div>
  );
}

function guarded(element: React.ReactNode) {
  return (
    <RequireAuth>
      <Layout>{element}</Layout>
    </RequireAuth>
  );
}

function App() {
  return (
    <ViewerProvider>
    <SidebarProvider>
    <Routes>
      <Route path="/login" element={<Login />} />
      <Route path="/ask" element={guarded(<Ask />)} />
      <Route path="/documents" element={guarded(<Documents />)} />
      <Route path="/history" element={guarded(<History />)} />
      <Route path="/progress" element={guarded(<Progress />)} />
      <Route path="/dashboards" element={guarded(<Dashboards />)} />
      {/* Old bookmarks (/status, /ingestion, the removed Overview page) fall through to "*" below. */}
      <Route path="/" element={<Navigate to="/ask" replace />} />
      <Route path="*" element={<Navigate to="/ask" replace />} />
    </Routes>
    </SidebarProvider>
    </ViewerProvider>
  );
}

export default App;
