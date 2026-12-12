import { History } from "lucide-react";
import type { UserAccount } from "../../api/types";
import { Toolbar } from "../../ui/primitives";
import { RecoveryConfiguration } from "./RecoveryConfiguration";

export function MissedExitRecoveryView({ currentUser }: { currentUser: UserAccount }) {
  if (currentUser.role !== "admin") return <div className="permission-state" role="alert">Administrator access required for Missed Exit Recovery.</div>;
  return <section className="view-stack settings-page recovery-page">
    <Toolbar title="Missed Exit Recovery" icon={History} />
    <p className="muted">Recovery requires global enablement and an owner opt-in. <a href="/activity?filter=recovery">Review attempts in Activity</a></p>
    <RecoveryConfiguration />
  </section>;
}
