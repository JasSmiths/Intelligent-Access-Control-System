import { DoorOpen, Gauge, Lock, MapPinned, SlidersHorizontal, Warehouse } from "lucide-react";
import React from "react";
import { LoadingState } from "../ui/primitives";
import { RouteErrorBoundary } from "../RouteErrorBoundary";
import type { Anomaly, IntegrationStatus, MaintenanceStatus, NavigateToView, UserAccount, ViewKey } from "../api/types";
const Dashboard = React.lazy(() => import("../views/DashboardView").then((module) => ({ default: module.Dashboard })));
const GroupsView = React.lazy(() => import("../views/GroupsView").then((module) => ({ default: module.GroupsView })));
const PeopleView = React.lazy(() => import("../views/PeopleView").then((module) => ({ default: module.PeopleView })));
const VehiclesView = React.lazy(() => import("../views/VehiclesView").then((module) => ({ default: module.VehiclesView })));
const SchedulesView = React.lazy(() => import("../features/schedules/SchedulesView").then((module) => ({ default: module.SchedulesView })));
const PassesView = React.lazy(() => import("../views/PassesView").then((module) => ({ default: module.PassesView })));
const ActivityView = React.lazy(() => import("../features/activity/ActivityView").then((module) => ({ default: module.ActivityView })));
const AlertsView = React.lazy(() => import("../views/AlertsView").then((module) => ({ default: module.AlertsView })));
const ReportsView = React.lazy(() => import("../views/ReportsView").then((module) => ({ default: module.ReportsView })));
const IntegrationsView = React.lazy(() => import("../views/IntegrationsView").then((module) => ({ default: module.IntegrationsView })));
const LogsView = React.lazy(() => import("../views/LogsView").then((module) => ({ default: module.LogsView })));
const AutomationsView = React.lazy(() => import("../features/workflows/AutomationsView").then((module) => ({ default: module.AutomationsView })));
const NotificationsView = React.lazy(() => import("../features/workflows/NotificationsView").then((module) => ({ default: module.NotificationsView })));
const SettingsView = React.lazy(() => import("../views/SettingsView").then((module) => ({ default: module.SettingsView })));
const DynamicSettingsView = React.lazy(() => import("../views/DynamicSettingsView").then((module) => ({ default: module.DynamicSettingsView })));
const AccessDevicesSettingsView = React.lazy(() => import("../views/AccessDevicesSettingsView").then((module) => ({ default: module.AccessDevicesSettingsView })));
const ZonesSettingsView = React.lazy(() => import("../views/ZonesSettingsView").then((module) => ({ default: module.ZonesSettingsView })));
const UsersView = React.lazy(() => import("../views/UsersView").then((module) => ({ default: module.UsersView })));
const CommandHistoryView = React.lazy(() => import("../views/CommandHistoryView").then((module) => ({ default: module.CommandHistoryView })));
const MissedExitRecoveryView = React.lazy(() => import("../features/missedExitRecovery/MissedExitRecoveryView").then((module) => ({ default: module.MissedExitRecoveryView })));
function RouteLoading() {
  return <LoadingState label="Loading view" />;
}
export function View(props: {
  view: ViewKey;
  locationSearch: string;
  search: string;
  anomalies: Anomaly[];
  integrationStatus: IntegrationStatus | null;
  maintenanceStatus: MaintenanceStatus | null;
  refreshAlerts: () => Promise<void>;
  refreshOverview: () => Promise<void>;
  currentUser: UserAccount;
  navigateToView: NavigateToView;
  onCurrentUserUpdated: (user: UserAccount) => void;
  onMaintenanceStatusChanged: (status: MaintenanceStatus) => void;
}) {
  let content: React.ReactNode;
  switch (props.view) {
    case "people":
      content = <PeopleView garageDoors={props.integrationStatus?.garage_door_entities ?? []} query={props.search} />;
      break;
    case "groups":
      content = <GroupsView query={props.search} />;
      break;
    case "schedules":
      content = <SchedulesView query={props.search} />;
      break;
    case "passes":
      content = <PassesView query={props.search} />;
      break;
    case "vehicles":
      content = <VehiclesView canRefreshInformation={props.currentUser.role === "admin"} query={props.search} />;
      break;
    case "activity":
      content = <ActivityView key={`${props.currentUser.id}:${props.currentUser.role}`} user={props.currentUser}
        search={props.locationSearch} navigate={props.navigateToView} />;
      break;
    case "alerts":
      content = <AlertsView key={props.locationSearch} admin={props.currentUser.role === "admin"} refreshAlerts={props.refreshAlerts}
        attention={new URLSearchParams(props.locationSearch).get("type") === "operational"}
        targetId={new URLSearchParams(props.locationSearch).get("alert")} />;
      break;
    case "reports":
      content = <ReportsView />;
      break;
    case "integrations":
      content = <IntegrationsView currentUser={props.currentUser} />;
      break;
    case "logs":
      content = <LogsView currentUser={props.currentUser} episodeId={new URLSearchParams(props.locationSearch).get("episode")} />;
      break;
    case "settings_general":
      content = <DynamicSettingsView key={`${props.currentUser.id}:general`} category="general" title="General Settings" icon={SlidersHorizontal} currentUser={props.currentUser} maintenanceStatus={props.maintenanceStatus} onMaintenanceStatusChanged={props.onMaintenanceStatusChanged} />;
      break;
    case "settings_gates":
      content = <AccessDevicesSettingsView kind="gate" title="Gates" icon={DoorOpen} currentUser={props.currentUser} />;
      break;
    case "settings_garage_doors":
      content = <AccessDevicesSettingsView kind="garage_door" title="Garage Doors" icon={Warehouse} currentUser={props.currentUser} />;
      break;
    case "settings_missed_exit_recovery":
      content = new URLSearchParams(props.locationSearch).has("attempt")
        ? <ActivityView user={props.currentUser} search={props.locationSearch} navigate={props.navigateToView} />
        : <MissedExitRecoveryView key={`${props.currentUser.id}:${props.currentUser.role}`} currentUser={props.currentUser} />;
      break;
    case "settings_command_history":
      content = <CommandHistoryView kind={new URLSearchParams(props.locationSearch).get("kind") === "cover" ? "cover" : "gate"} currentUser={props.currentUser} targetId={new URLSearchParams(props.locationSearch).get("command")} />;
      break;
    case "settings_auth":
      content = <DynamicSettingsView key={`${props.currentUser.id}:auth`} category="auth" title="Auth & Security" icon={Lock} currentUser={props.currentUser} />;
      break;
    case "settings_automations":
      content = <AutomationsView key={`${props.currentUser.id}:${props.currentUser.role}`} currentUser={props.currentUser} />;
      break;
    case "settings_notifications":
      content = <NotificationsView currentUser={props.currentUser} />;
      break;
    case "settings_lpr":
      content = <DynamicSettingsView key={`${props.currentUser.id}:lpr`} category="lpr" title="LPR Tuning" icon={Gauge} currentUser={props.currentUser} />;
      break;
    case "settings_zones":
      content = <ZonesSettingsView icon={MapPinned} currentUser={props.currentUser} />;
      break;
    case "settings":
      content = <SettingsView currentUser={props.currentUser} navigateToView={props.navigateToView} />;
      break;
    case "users":
      content = props.currentUser.role === "admin"
        ? <UsersView currentUser={props.currentUser} onCurrentUserUpdated={props.onCurrentUserUpdated} />
        : <div className="permission-state" role="alert">Administrator access required for Users.</div>;
      break;
    default:
      content = <Dashboard {...props} currentUser={props.currentUser} navigateToView={props.navigateToView} />;
      break;
  }
  return (
    <RouteErrorBoundary view={props.view}>
        <React.Suspense fallback={<RouteLoading />}>{content}</React.Suspense>
    </RouteErrorBoundary>
  );
}
