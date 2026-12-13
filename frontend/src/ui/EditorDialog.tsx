import React from "react";
import { Save, X } from "lucide-react";
import { type LeaveDecision, useEditorDismissGuard, whenLeaveAllowed } from "./useEditorDismiss";
import { useModalClose } from "./useModalClose";
import { useModalFocus } from "./useModalFocus";

export type EditorCloseGuard = () => LeaveDecision;
type ClosePorts = { requestClose: () => void; closeAccepted: () => void | Promise<void> };

export function EditorDialog({ title, description, dirty, busy, onClose, onGuardChange, tabs, className, children }: {
  title: string;
  description: string;
  dirty: boolean;
  busy: boolean;
  onClose: () => void;
  onGuardChange?: (guard: EditorCloseGuard | null) => void;
  tabs?: React.ReactNode;
  className?: string;
  children: (ports: ClosePorts) => React.ReactNode;
}) {
  const ref = React.useRef<HTMLDivElement>(null);
  const closeAccepted = useModalClose(ref, onClose);
  const canLeave = useEditorDismissGuard(dirty, busy, "integration changes");
  const requestClose = React.useCallback(() => { whenLeaveAllowed(canLeave(), () => { void closeAccepted(); }); }, [canLeave, closeAccepted]);
  useModalFocus(ref, true, requestClose);
  React.useLayoutEffect(() => { onGuardChange?.(canLeave); return () => onGuardChange?.(null); }, [onGuardChange, canLeave]);
  return <div className="modal-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) requestClose(); }}>
    <div ref={ref} className={`modal-card integration-modal${className ? ` ${className}` : ""}`} role="dialog" aria-modal="true" aria-label={title}>
      <EditorHeading title={title} description={description} onClose={requestClose} />
      <div className="editor-body">{tabs}{children({ requestClose, closeAccepted })}</div>
    </div>
  </div>;
}

function EditorHeading({ title, description, onClose }: { title: string; description: string; onClose: () => void }) {
  return <div className="modal-header">
    <div><h2>{title}</h2><p>{description}</p></div>
    <button className="icon-button" onClick={onClose} type="button" aria-label="Close"><X size={16} /></button>
  </div>;
}

export function EditorForm({ modalRef, label, className, title, description, onClose, onSubmit,
  saving, disabled, submitLabel, children }: {
  modalRef: React.RefObject<HTMLFormElement | null>;
  label?: string;
  className?: string;
  title: string;
  description: string;
  onClose: () => void;
  onSubmit: React.FormEventHandler<HTMLFormElement>;
  saving: boolean;
  disabled?: boolean;
  submitLabel: string;
  children: React.ReactNode;
}) {
  useModalFocus(modalRef, true, onClose);
  return <div className="modal-backdrop" role="presentation" onMouseDown={(event) => {
    if (event.target === event.currentTarget) onClose();
  }}>
    <form ref={modalRef} role="dialog" aria-modal="true" aria-label={label ?? title}
      className={`modal-card editor-form ${className ?? ""}`} onSubmit={onSubmit}>
      <EditorHeading title={title} description={description} onClose={onClose} />
      <div className="editor-body">{children}</div>
      <div className="modal-actions">
        <button className="secondary-button" onClick={onClose} disabled={saving} type="button">Cancel</button>
        <button className="primary-button" disabled={saving || disabled} type="submit">
          <Save size={16} /> {saving ? "Saving..." : submitLabel}
        </button>
      </div>
    </form>
  </div>;
}
