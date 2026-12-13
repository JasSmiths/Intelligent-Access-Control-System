import { CheckCircle2, Play, Plus, Trash2 } from "lucide-react";
import React from "react";
import { useDirectoryOptions } from "../directory/reads";
import { DirectorySelect } from "../directory/DirectorySelect";
import type { AutomationDryRun, AutomationAction, AutomationCatalogGroup, AutomationCatalogItem, AutomationNode, AutomationVariable } from "../../api/workflows";
import { fromDateTimeLocal, titleCase, toDateTimeLocal } from "../../lib/format";
import { DateInput, Badge } from "../../ui/primitives";
import { automationCategoryIcon, automationNodeIcon, automationStepLabel, createAutomationNode } from "./automationModel";
import { TwoPaneSelectionModal } from "./components";
import { matchesSearchText } from "./model";
import { AutomationActionConfigEditor } from "./AutomationActionConfigEditor";
import { PlainTemplateEditor } from "./TemplateEditor";

export function AutomationNodeStack({
  actionMeta,
  conditionMeta,
  garageDoors,
  kind,
  nodes,
  notificationRules = [],
  triggerMeta,
  variables = [],
  onAdd,
  onChange,
  onRemove
}: {
  actionMeta: Map<string, AutomationCatalogItem>;
  conditionMeta: Map<string, AutomationCatalogItem>;
  garageDoors: Array<{ entity_id: string; name: string }>;
  kind: "trigger" | "condition" | "action";
  nodes: Array<AutomationNode | AutomationAction>;
  notificationRules?: Array<{ id: string; name: string }>;
  triggerMeta: Map<string, AutomationCatalogItem>;
  variables?: Array<AutomationVariable & { group: string }>;
  onAdd: () => void;
  onChange: (node: AutomationNode | AutomationAction) => void;
  onRemove: (node: AutomationNode | AutomationAction) => void;
}) {
  const metaMap = kind === "trigger" ? triggerMeta : kind === "condition" ? conditionMeta : actionMeta;
  return (
    <div className="workflow-stack">
      {nodes.map((node) => (
        <AutomationNodeCard
          garageDoors={garageDoors}
          key={node.id}
          kind={kind}
          meta={metaMap.get(node.type)}
          node={node}
          notificationRules={notificationRules}

          variables={variables}

          onChange={onChange}
          onRemove={() => onRemove(node)}
        />
      ))}
      <button className="workflow-add-block" onClick={onAdd} type="button">
        <Plus size={15} /> Add {titleCase(kind)}
      </button>
    </div>
  );
}

function AutomationNodeCard({
  garageDoors,
  kind,
  meta,
  node,
  notificationRules,
  variables,
  onChange,
  onRemove
}: {
  garageDoors: Array<{ entity_id: string; name: string }>;
  kind: "trigger" | "condition" | "action";
  meta?: AutomationCatalogItem;
  node: AutomationNode | AutomationAction;
  notificationRules: Array<{ id: string; name: string }>;
  variables: Array<AutomationVariable & { group: string }>;
  onChange: (node: AutomationNode | AutomationAction) => void;
  onRemove: () => void;
}) {
  const directoryNode = node.type.includes("person.") || node.type.includes("vehicle.");
  const personOptions = useDirectoryOptions("people", node.config.person_id ? [String(node.config.person_id)] : [], directoryNode);
  const vehicleOptions = useDirectoryOptions("vehicles", node.config.vehicle_id ? [String(node.config.vehicle_id)] : [], directoryNode);
  const Icon = automationNodeIcon(node.type);
  const updateConfig = (config: Record<string, unknown>) => onChange({ ...node, config: { ...node.config, ...config } });
  return (
    <article className="workflow-action-card">
      <div className="workflow-card-title">
        <Icon size={16} />
        <span>
          <strong>{automationStepLabel(node.type, meta)}</strong>
          {meta?.description && <small>{meta.description}</small>}
        </span>
        <button className="icon-button danger" onClick={onRemove} type="button" aria-label={`Remove ${kind}`}><Trash2 size={14} /></button>
      </div>

      {directoryNode ? (
        <div className="field-grid compact-field-grid">
          <DirectorySelect
            kind="people"
            page={personOptions}
            label="Person"
            searchLabel="Search automation person"
            emptyLabel="From trigger context"
            value={String(node.config.person_id ?? "")}
            onChange={id => updateConfig({ person_id: id })}
          />
          <DirectorySelect
            kind="vehicles"
            page={vehicleOptions}
            label="Vehicle"
            searchLabel="Search automation vehicle"
            emptyLabel="From trigger context"
            value={String(node.config.vehicle_id ?? "")}
            onChange={id => updateConfig({ vehicle_id: id })}
          />
        </div>
      ) : null}

      {node.type === "vehicle.unknown_plate" || node.type === "vehicle.known_plate" ? (
        <label className="field compact-field">
          <span>Registration filter</span>
          <input value={String(node.config.registration_number ?? "")} onChange={(event) => updateConfig({ registration_number: event.target.value })} placeholder="Optional plate" />
        </label>
      ) : null}

      {node.type === "time.specific_datetime" ? (
        <div className="field-grid compact-field-grid">
          <label className="field compact-field"><span>Run at</span><DateInput hint="Choose date and time" type="datetime-local" value={toDateTimeLocal(String(node.config.run_at ?? ""))} onChange={(event) => updateConfig({ run_at: fromDateTimeLocal(event.target.value) })} /></label>
          <label className="field compact-field"><span>Recurrence</span><select value={String(node.config.recurrence ?? "none")} onChange={(event) => updateConfig({ recurrence: event.target.value, single_use: event.target.value === "none" })}><option value="none">Once</option><option value="daily">Daily</option><option value="weekly">Weekly</option><option value="monthly">Monthly</option></select></label>
          <label className="field compact-field"><span>End date</span><DateInput hint="No end date" type="datetime-local" value={toDateTimeLocal(String(node.config.end_at ?? ""))} onChange={(event) => updateConfig({ end_at: fromDateTimeLocal(event.target.value) })} /></label>
        </div>
      ) : null}

      {node.type === "time.every_x" ? (
        <div className="field-grid compact-field-grid">
          <label className="field compact-field"><span>Every</span><input min={1} type="number" value={Number(node.config.interval ?? 5)} onChange={(event) => updateConfig({ interval: Number(event.target.value) })} /></label>
          <label className="field compact-field"><span>Unit</span><select value={String(node.config.unit ?? "minutes")} onChange={(event) => updateConfig({ unit: event.target.value })}><option value="minutes">Minutes</option><option value="hours">Hours</option><option value="days">Days</option></select></label>
        </div>
      ) : null}

      {node.type === "time.cron" ? (
        <div className="field-grid compact-field-grid">
          <label className="field compact-field"><span>Cron</span><input value={String(node.config.cron_expression ?? "")} onChange={(event) => updateConfig({ cron_expression: event.target.value })} placeholder="0 21 * * 4" /></label>
          <label className="field compact-field"><span>End date</span><DateInput hint="No end date" type="datetime-local" value={toDateTimeLocal(String(node.config.end_at ?? ""))} onChange={(event) => updateConfig({ end_at: fromDateTimeLocal(event.target.value) })} /></label>
        </div>
      ) : null}



      {node.type.startsWith("webhook.") ? (
        <label className="field compact-field">
          <span>Webhook key</span>
          <input value={String(node.config.webhook_key ?? "")} onChange={(event) => updateConfig({ webhook_key: event.target.value })} placeholder="Random key" />
        </label>
      ) : null}

      {kind === "action" ? (
        <AutomationActionConfigEditor action={node} notificationRules={notificationRules}
          garageDoors={garageDoors} onChange={updateConfig} />
      ) : null}

      {kind === "action" ? (
        <PlainTemplateEditor
          label="Audit reason"
          multiline
          value={(node as AutomationAction).reason_template ?? ""}
          variables={variables}
          onChange={(reason_template) => onChange({ ...(node as AutomationAction), reason_template })}
        />
      ) : null}
    </article>
  );
}

export function AutomationSelectionModal({
  groups,
  kind,
  onClose,
  onSelect
}: {
  groups: AutomationCatalogGroup[];
  kind: "trigger" | "condition" | "action";
  onClose: () => void;
  onSelect: (node: AutomationNode | AutomationAction) => void;
}) {
  const [activeCategoryId, setActiveCategoryId] = React.useState(groups[0]?.id ?? "");
  const [searchQuery, setSearchQuery] = React.useState("");
  const query = searchQuery.trim().toLowerCase();
  const itemKey = `${kind}s` as "triggers" | "conditions" | "actions";
  const visibleGroups = groups
    .map((group) => {
      const categoryMatches = matchesSearchText(group.label, query);
      const items = (group[itemKey] ?? []).filter((item) => {
        if (!query || categoryMatches) return true;
        return matchesSearchText(`${item.label} ${item.description ?? ""} ${item.type}`, query);
      });
      return { ...group, [itemKey]: items };
    })
    .filter((group) => (group[itemKey] ?? []).length || matchesSearchText(group.label, query));
  React.useEffect(() => {
    if (!visibleGroups.some((group) => group.id === activeCategoryId)) {
      setActiveCategoryId(visibleGroups[0]?.id ?? "");
    }
  }, [activeCategoryId, visibleGroups]);
  const activeGroup = visibleGroups.find((group) => group.id === activeCategoryId) ?? visibleGroups[0];
  return (
    <TwoPaneSelectionModal
      activeCategoryId={activeGroup?.id ?? ""}
      categories={visibleGroups.map((group) => ({
        id: group.id,
        label: group.label,
        count: (group[itemKey] ?? []).length,
        icon: automationCategoryIcon(group.id)
      }))}
      embedded
      onBack={onClose}
      onCategoryChange={(categoryId) => {
        setActiveCategoryId(categoryId);
        }}
      onClose={onClose}
      onSearchChange={setSearchQuery}
      searchPlaceholder={`Search ${kind}s`}
      searchQuery={searchQuery}
      subtitle={`Choose a ${kind} for this automation.`}
      title={`Add ${titleCase(kind)}`}
      wide
    >
      {activeGroup ? (
        <div className="two-pane-card-grid automation-selector-grid">
          {(activeGroup[itemKey] ?? []).map((item) => {
            const Icon = automationNodeIcon(item.type);
            return (
              <button className="two-pane-item-card automation-selector-card" key={item.type} onClick={() => onSelect(createAutomationNode(kind, item.type, item))} type="button">
                <Icon size={18} />
                <span><strong>{item.label}</strong>{item.description && <small>{item.description}</small>}</span>
              </button>
            );
          })}
        </div>
      ) : <div className="two-pane-empty">No {kind}s match this search.</div>}
    </TwoPaneSelectionModal>
  );
}

export function AutomationPreviewPanel({
  actionMeta,
  actions,
  dryRun
}: {
  actionMeta: ReadonlyMap<string, AutomationCatalogItem>;
  actions: Array<AutomationAction & { renderedReason: string }>;
  dryRun: AutomationDryRun | null;
}) {
  return (
    <aside className="notification-preview-panel" aria-label="Automation preview">
      <div className="notification-preview-rail-head">
        <div>
          <strong>Automation Preview</strong>
          <span>A dry run checks conditions and available information without running any actions.</span>
        </div>
      </div>
      <div className="notification-preview-stack">
        {!dryRun && (actions.length ? actions.map((action) => (
          <article className="notification-preview-card-inline" key={action.id}>
            <div><Play size={16} /><strong>{automationStepLabel(action.type, actionMeta.get(action.type))}</strong><Badge tone="green">Then</Badge></div>
            <p>{action.renderedReason || action.reason_template || "Default audit reason will be used."}</p>
          </article>
        )) : <div className="notification-endpoint-empty">Add an action to preview automation output.</div>)}
        {dryRun ? (
          <article className="notification-preview-card-inline">
            <div><CheckCircle2 size={16} /><strong>Dry Run</strong><Badge tone={dryRun.would_run ? "green" : "amber"}>{dryRun.would_run ? "Would Run" : "Skipped"}</Badge></div>
            <p>{dryRun.error || dryRun.message}</p>
            <p>{dryRun.executable_count} of {actions.length} {actions.length === 1 ? "action" : "actions"} can run.</p>
          </article>
        ) : null}
        {dryRun?.action_previews.map((preview) => (
          <article className="notification-preview-card-inline" key={preview.id}>
            <div>
              <Play size={16} />
              <strong>{automationStepLabel(preview.type, actionMeta.get(preview.type))}</strong>
              <Badge tone={preview.would_execute ? "blue" : "amber"}>{preview.would_execute ? "Can run" : "Skipped"}</Badge>
            </div>
            <p>
              {preview.detail || preview.rendered_reason || "The default audit reason will be used."}
            </p>
          </article>
        ))}
      </div>
    </aside>
  );
}
