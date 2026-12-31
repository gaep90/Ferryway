import { createRouter, createWebHistory, type RouteRecordRaw, type Router, type RouterHistory } from "vue-router";
import { useAuthStore } from "@/stores/auth";
import { useSetupStore } from "@/stores/setup";
import ActivityView from "@/views/ActivityView.vue";
import AlertsView from "@/views/AlertsView.vue";
import AuditView from "@/views/AuditView.vue";
import DestinationsView from "@/views/DestinationsView.vue";
import ForbiddenView from "@/views/ForbiddenView.vue";
import LoginView from "@/views/LoginView.vue";
import MigrationTargetView from "@/views/MigrationTargetView.vue";
import MigrationView from "@/views/MigrationView.vue";
import MigrationsView from "@/views/MigrationsView.vue";
import NodesView from "@/views/NodesView.vue";
import NotFoundView from "@/views/NotFoundView.vue";
import OperationView from "@/views/OperationView.vue";
import OverviewSettingsView from "@/views/OverviewSettingsView.vue";
import OverviewView from "@/views/OverviewView.vue";
import PortainerView from "@/views/PortainerView.vue";
import PreferencesView from "@/views/PreferencesView.vue";
import ProtectionView from "@/views/ProtectionView.vue";
import RestoreProgressView from "@/views/RestoreProgressView.vue";
import RestoreWizardView from "@/views/RestoreWizardView.vue";
import RestoresView from "@/views/RestoresView.vue";
import ScheduleDetailView from "@/views/ScheduleDetailView.vue";
import ScheduleRunView from "@/views/ScheduleRunView.vue";
import SchedulesView from "@/views/SchedulesView.vue";
import SecurityView from "@/views/SecurityView.vue";
import SetupView from "@/views/SetupView.vue";
import StackDetailView from "@/views/StackDetailView.vue";
import StacksView from "@/views/StacksView.vue";
import TelemetryView from "@/views/TelemetryView.vue";
import UsersView from "@/views/UsersView.vue";

declare module "vue-router" {
  interface RouteMeta {
    /** Reachable without a session. */
    public?: boolean;
    /** Rendered without the application shell. */
    bare?: boolean;
    /** Administrators only. */
    admin?: boolean;
  }
}

export const routes: RouteRecordRaw[] = [
  { path: "/setup", name: "setup", component: SetupView, meta: { public: true, bare: true } },
  { path: "/login", name: "login", component: LoginView, meta: { public: true, bare: true } },
  // Where the OIDC provider sends the browser back, to sign in or to link an account.
  { path: "/login/oidc", name: "login-oidc", component: LoginView, meta: { public: true, bare: true } },
  { path: "/", name: "overview", component: OverviewView },
  { path: "/nodes", name: "nodes", component: NodesView },
  { path: "/stacks", name: "stacks", component: StacksView },
  { path: "/stacks/:id", name: "stack", component: StackDetailView },
  { path: "/destinations", name: "destinations", component: DestinationsView },
  { path: "/users", name: "users", component: UsersView },
  { path: "/audit", name: "audit", component: AuditView, meta: { admin: true } },
  { path: "/account", name: "preferences", component: PreferencesView },
  { path: "/account/security", name: "security", component: SecurityView },
  { path: "/portainer", name: "portainer", component: PortainerView },
  { path: "/protection", name: "protection", component: ProtectionView },
  { path: "/telemetry", name: "telemetry", component: TelemetryView, meta: { admin: true } },
  // The single settings page until 0.3.0.
  { path: "/settings", redirect: { name: "preferences" } },
  // The user's own choices for the Overview, every role.
  { path: "/account/overview", name: "settings-overview", component: OverviewSettingsView },
  { path: "/activity", name: "activity", component: ActivityView },
  { path: "/activity/:id", name: "operation", component: OperationView },
  { path: "/alerts", name: "alerts", component: AlertsView },
  { path: "/alerts/:id", name: "alert", component: AlertsView },
  { path: "/schedules", name: "schedules", component: SchedulesView },
  { path: "/schedules/:id", name: "schedule", component: ScheduleDetailView },
  { path: "/schedule-runs/:id", name: "schedule-run", component: ScheduleRunView },
  // Stage 10: restore (menu page, wizard, progress).
  { path: "/restores", name: "restore", component: RestoresView },
  { path: "/stacks/:id/restore", name: "restore-wizard", component: RestoreWizardView, meta: { admin: true } },
  { path: "/restores/:id", name: "restore-run", component: RestoreProgressView },
  // Phase 2: migration (menu page, arrival node, the migration's own page).
  { path: "/migrations", name: "migrations", component: MigrationsView },
  { path: "/stacks/:id/migrate", name: "migration-target", component: MigrationTargetView, meta: { admin: true } },
  { path: "/migrations/:id", name: "migration", component: MigrationView },
  // Where an observer lands on an administrators-only page.
  { path: "/forbidden", name: "forbidden", component: ForbiddenView },
  { path: "/:pathMatch(.*)*", name: "not-found", component: NotFoundView },
];

export function installGuards(router: Router): void {
  router.beforeEach(async (to) => {
    const setup = useSetupStore();
    const status = await setup.load();
    // First install: only the wizard is reachable.
    if (status?.mode === "setup") return to.name === "setup" ? true : { name: "setup" };
    if (to.name === "setup") return status?.mode === "ready" ? { name: "login" } : true;

    const auth = useAuthStore();
    if (to.meta.public) {
      if (to.name === "login" && auth.user) return { name: "overview" };
      return true;
    }
    if (!auth.checked) await auth.fetchMe();
    if (!auth.user) return { name: "login", query: to.fullPath === "/" ? {} : { redirect: to.fullPath } };
    // An observer is told why the page is closed (with a way back), not moved silently.
    if (to.meta.admin && auth.user.role !== "admin") return { name: "forbidden" };
    // The explanation is for observers only.
    if (to.name === "forbidden" && auth.user.role === "admin") return { name: "overview" };
    return true;
  });
}

export function createAppRouter(history: RouterHistory = createWebHistory()): Router {
  const router = createRouter({ history, routes });
  installGuards(router);
  return router;
}

