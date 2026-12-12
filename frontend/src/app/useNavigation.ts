import React from "react";
import type { NavigateOptions, NavigateToView, ViewKey } from "../api/types";
import { useDrafts, whenLeaveAllowed } from "../ui/useEditorDismiss";
import { viewFromPath, viewPaths } from "./navigation";

function position(): number {
  return window.history.state?.iacsPosition ?? 0;
}

export function useNavigation(account: string, show: (view: ViewKey, options: NavigateOptions) => void) {
  const { drafts, canLeave } = useDrafts(account);
  const current = React.useRef(position());
  const [revision, discardEditors] = React.useReducer((value: number) => value + 1, 0);
  const navigateToView = React.useCallback<NavigateToView>((view, options = {}) => {
    const decision = canLeave();
    whenLeaveAllowed(decision, () => {
      const path = viewPaths[view] + (options.search ?? "") + (options.hash ?? "");
      if (path !== window.location.pathname + window.location.search + window.location.hash) {
        if (!options.replace) current.current++;
        window.history[options.replace ? "replaceState" : "pushState"]({ view, iacsPosition: current.current }, "", path);
      }
      if (decision !== true) discardEditors();
      show(view, options);
    });
  }, [canLeave, show]);

  React.useLayoutEffect(() => {
    // popstate fires after the address changed. Leave the editor mounted until
    // the decision and restore the original entry on cancel, preserving Forward.
    let pending = false;
    let active = true;
    const onPopState = () => {
      if (pending || current.current === position()) return;
      const decision = canLeave();
      const finish = (allowed: boolean) => {
        if (!active) return;
        pending = false;
        const delta = current.current - position();
        if (!delta) return;
        if (!allowed) { window.history.go(delta); return; }
        current.current = position();
        const view = viewFromPath(window.location.pathname);
        if (view) {
          if (decision !== true) discardEditors();
          show(view, { search: window.location.search });
        }
      };
      if (typeof decision === "boolean") finish(decision);
      else { pending = true; void decision.then(finish); }
    };
    window.addEventListener("popstate", onPopState);
    return () => { active = false; window.removeEventListener("popstate", onPopState); };
  }, [canLeave, show]);
  return { navigateToView, drafts, revision, canLeave };
}
