import { QueryClient, QueryClientProvider, useQueryClient } from "@tanstack/react-query";
import { createRootRoute, createRoute, createRouter, Link, Outlet, RouterProvider } from "@tanstack/react-router";
import { Activity, FlaskConical, Gauge, ListChecks, LogOut, Radar, Settings as SettingsIcon, ShieldCheck, SlidersHorizontal } from "lucide-react";
import { StrictMode, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { ApiError, getToken, setToken } from "./api/client";
import { useAppState } from "./api/hooks";
import { ThemeToggle } from "./components/ThemeToggle";
import "./index.css";
import { subscribe } from "./lib/stream";
import { followProfile } from "./lib/theme";
import { Dashboard } from "./pages/Dashboard";
import { Login } from "./pages/Login";
import { Mlops } from "./pages/Mlops";
import { Model } from "./pages/Model";
import { Rules } from "./pages/Rules";
import { SettingsPage } from "./pages/SettingsPage";
import { Setup } from "./pages/Setup";
import { Triage } from "./pages/Triage";

const NAV = [
  { to: "/", label: "Tableau de bord", short: "Accueil", icon: Gauge },
  { to: "/triage", label: "Classification", short: "Classer", icon: ListChecks },
  { to: "/rules", label: "Règles et modes", short: "Règles", icon: SlidersHorizontal },
  { to: "/model", label: "Modèle", short: "Modèle", icon: Activity },
  { to: "/mlops", label: "MLOps", short: "MLOps", icon: FlaskConical },
  { to: "/setup", label: "Sources et capteurs", short: "Sources", icon: Radar },
  { to: "/settings", label: "Paramètres", short: "Réglages", icon: SettingsIcon },
] as const;

function Layout() {
  const client = useQueryClient();
  const state = useAppState();
  // Le flux temps réel ne transporte que des signaux : chaque évènement rafraîchit les données.
  useEffect(() => subscribe(() => void client.invalidateQueries()), [client]);
  const triage = state.data?.triage_count ?? 0;

  return (
    <div className="min-h-dvh md:pl-56">
      <nav
        aria-label="Navigation principale"
        className="sidebar fixed inset-x-0 bottom-0 z-30 flex border-t border-line bg-surface md:inset-y-0 md:right-auto md:w-56 md:flex-col md:border-r md:border-t-0 md:p-3"
      >
        <div className="hidden items-center gap-2 px-3 pb-4 pt-2 md:flex">
          <ShieldCheck className="size-5 text-accent" aria-hidden />
          <span className="font-semibold">Vigie</span>
        </div>
        <ul className="flex min-w-0 flex-1 md:flex-none md:flex-col md:gap-1">
          {NAV.map(({ to, label, short, icon: Icon }) => (
            <li key={to} className="min-w-0 flex-1 md:flex-none">
              <Link
                to={to}
                activeOptions={{ exact: to === "/" }}
                className="flex flex-col items-center gap-1 px-1 py-2 text-[10px] text-ink-2 hover:text-ink md:flex-row md:gap-3 md:rounded-lg md:px-3 md:text-sm md:hover:bg-raised"
                activeProps={{ className: "!text-accent md:bg-accent-soft" }}
              >
                <Icon className="size-5 shrink-0 md:size-4" aria-hidden />
                <span className="md:hidden">{short}</span>
                <span className="hidden truncate md:inline">{label}</span>
                {to === "/triage" && triage > 0 && (
                  <span className="hidden rounded-full bg-accent px-1.5 text-xs text-on-accent md:ml-auto md:inline">{triage}</span>
                )}
              </Link>
            </li>
          ))}
        </ul>
        <div className="hidden md:mt-auto md:block">
          <ThemeToggle />
          <button type="button" onClick={() => setToken(null)} className="flex w-full items-center gap-2 rounded-lg px-3 py-2 text-sm text-ink-2 hover:bg-raised">
            <LogOut className="size-4" aria-hidden /> Se déconnecter
          </button>
        </div>
      </nav>
      <main className="mx-auto max-w-5xl px-4 pb-28 pt-6 md:px-8 md:pb-10 md:pt-8">
        <Outlet />
      </main>
    </div>
  );
}

const rootRoute = createRootRoute({ component: Layout });
const routeTree = rootRoute.addChildren([
  createRoute({ getParentRoute: () => rootRoute, path: "/", component: Dashboard }),
  createRoute({ getParentRoute: () => rootRoute, path: "/triage", component: Triage }),
  createRoute({ getParentRoute: () => rootRoute, path: "/rules", component: Rules }),
  createRoute({ getParentRoute: () => rootRoute, path: "/model", component: Model }),
  createRoute({ getParentRoute: () => rootRoute, path: "/mlops", component: Mlops }),
  createRoute({ getParentRoute: () => rootRoute, path: "/setup", component: Setup }),
  createRoute({ getParentRoute: () => rootRoute, path: "/settings", component: SettingsPage }),
]);
const router = createRouter({ routeTree });

declare module "@tanstack/react-router" {
  interface Register {
    router: typeof router;
  }
}

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 5_000,
      retry: (count, error) => !(error instanceof ApiError && error.status < 500) && count < 2,
    },
  },
});

function App() {
  const [authed, setAuthed] = useState(() => getToken() !== null);
  useEffect(() => {
    const sync = () => {
      setAuthed(getToken() !== null);
      queryClient.clear();
    };
    window.addEventListener("vigie:auth", sync);
    return () => window.removeEventListener("vigie:auth", sync);
  }, []);
  return authed ? <RouterProvider router={router} /> : <Login />;
}

followProfile();
createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <App />
    </QueryClientProvider>
  </StrictMode>,
);
