import React from "react";
import { useConfirm } from "./useConfirm";

/** true/false when decided synchronously; a promise while the discard confirmation is open. */
export type LeaveDecision = boolean | Promise<boolean>;

/** Run `proceed` once a leave decision allows it, synchronously when no confirmation was needed. */
export function whenLeaveAllowed(decision: LeaveDecision, proceed: () => void) {
  if (decision === true) proceed();
  else if (decision !== false) void decision.then((allowed) => { if (allowed) proceed(); });
}

/** Ask before discarding a dirty draft; returns the same pending answer to repeated requests. */
export function useDiscardConfirmation() {
  const askConfirm = useConfirm();
  const pending = React.useRef(false);
  return React.useCallback((label: string): Promise<boolean> | false => {
    if (pending.current) return false;
    pending.current = true;
    return askConfirm({ title: `Discard unsaved ${label}?`, message: "Your changes will be lost.", confirmLabel: "Discard", cancelLabel: "Keep editing", tone: "danger" })
      .finally(() => { pending.current = false; });
  }, [askConfirm]);
}

export function useEditorDismissGuard(dirty: boolean, busy: boolean, label = "changes") {
  useDraftProtection(dirty, busy, label);
  const state = React.useRef({ dirty, busy, label }); state.current = { dirty, busy, label };
  const confirmDiscard = useDiscardConfirmation();
  return React.useCallback((): LeaveDecision => {
    const current = state.current;
    if (current.busy) return false;
    if (!current.dirty) return true;
    const decision = confirmDiscard(current.label);
    return decision && decision.then((allowed) => allowed && !state.current.busy);
  }, [confirmDiscard]);
}

/** One close path for Escape, backdrop, Close, and Cancel in a draft editor. */
export function useEditorDismiss(onClose: () => void, dirty: boolean, saving: boolean, label = "changes") {
  const close = React.useRef(onClose); close.current = onClose;
  const canLeave = useEditorDismissGuard(dirty, saving, label);
  return React.useCallback(() => { whenLeaveAllowed(canLeave(), () => close.current()); }, [canLeave]);
}

type Draft = { busy: boolean; label: string };
export const DraftsContext = React.createContext<Set<Draft> | null>(null);

/** Page forms and modal editors participate in the same route decision. */
export function useDraftProtection(dirty: boolean, busy: boolean, label: string) {
  const drafts = React.useContext(DraftsContext);
  React.useLayoutEffect(() => {
    if (!drafts || (!dirty && !busy)) return;
    const draft = { busy, label };
    drafts.add(draft);
    const warn = (event: BeforeUnloadEvent) => event.preventDefault();
    window.addEventListener("beforeunload", warn);
    return () => { drafts.delete(draft); window.removeEventListener("beforeunload", warn); };
  }, [drafts, dirty, busy, label]);
}

export function useDrafts(account: string) {
  const drafts = React.useMemo(() => new Set<Draft>(), [account]);
  const confirmDiscard = useDiscardConfirmation();
  const canLeave = React.useCallback((): LeaveDecision => {
    if (!drafts.size) return true;
    const current = [...drafts];
    if (current.some((draft) => draft.busy)) return false;
    const decision = confirmDiscard(current.length === 1 ? current[0].label : "changes");
    // A late answer belongs only to the drafts and account that prompted it.
    return decision && decision.then((allowed) => allowed && current.length === drafts.size
      && current.every((draft) => drafts.has(draft)));
  }, [confirmDiscard, drafts]);
  return { drafts, canLeave };
}
