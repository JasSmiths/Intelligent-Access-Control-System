import { Eye, EyeOff, X } from "lucide-react";
import type { WorkflowRuleListKind } from "./model";

type Props = {
  kind: WorkflowRuleListKind;
  creating: boolean;
  previewOpen: boolean;
  onTogglePreview: () => void;
  onClose: () => void;
};

export function WorkflowEditorHeader({ kind, creating, previewOpen, onTogglePreview, onClose }: Props) {
  const automation = kind === "automation";
  const PreviewIcon = previewOpen ? EyeOff : Eye;
  return (
    <div className="modal-header">
      <div>
        <h2 id="workflow-editor-title">{creating ? "Add" : "Edit"} {automation ? "Automation" : "Notification"}</h2>
        <p>{automation ? "Choose what starts the automation and what it does." : "Choose when and how to send this notification."}</p>
      </div>
      <div className="workflow-header-actions">
        <button
          className="secondary-button workflow-preview-toggle"
          aria-controls="workflow-preview"
          aria-expanded={previewOpen}
          aria-label="Preview"
          title={previewOpen ? "Back to editor" : "Preview"}
          onClick={onTogglePreview}
          type="button"
        >
          <PreviewIcon size={17} aria-hidden="true" />
          <span>Preview</span>
        </button>
        <button className="icon-button" onClick={onClose} type="button" aria-label={`Close ${kind} editor`}>
          <X size={16} />
        </button>
      </div>
    </div>
  );
}
