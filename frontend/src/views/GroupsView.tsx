import { useEditorLifetime } from "../ui/useEditorLifetime";
import { EditorForm } from "../ui/EditorDialog";
import { useModalClose } from "../ui/useModalClose";
import { useEditorDismiss } from "../ui/useEditorDismiss";
import { CircleDot, Plus, Users } from "lucide-react";
import React from "react";
import { useGroups } from "../features/directory/catalogs";
import { useDirectoryPage } from "../features/directory/reads";
import { DirectoryPagination } from "../features/directory/DirectoryPagination";

import { confirmedPatch, confirmedPost } from "../api/confirmed";
import { matches, titleCase } from "../lib/format";
import { Badge, EmptyState, ErrorState, LoadingState, PanelHeader } from "../ui/primitives";
import type { Group } from "../api/types";

import { groupCategoryTone } from "../features/directory/model";
import { PersonAvatar } from "../features/directory/components";

export const groupCategoryOptions = [
  { value: "family", label: "Family" },
  { value: "friends", label: "Friends" },
  { value: "visitors", label: "Visitors" },
  { value: "contractors", label: "Contractors" }
] as const;

export function GroupsView({ query }: { query: string }) {
  const catalog = useGroups(); const groups = catalog.items;
  const refresh = catalog.refresh;
  const [modalOpen, setModalOpen] = React.useState(false);
  const [selectedGroup, setSelectedGroup] = React.useState<Group | null>(null);
  const [error, setError] = React.useState("");
  const [saved, setSaved] = React.useState("");
  const filtered = groups.filter((group) =>
    matches(group.name, query) ||
    matches(titleCase(group.category), query) ||
    matches(group.subtype ?? "", query)
  );

  const openCreate = () => {
    setSelectedGroup(null);
    setModalOpen(true);
  };

  const openEdit = (group: Group) => {
    setSelectedGroup(group);
    setModalOpen(true);
  };

  const closeModal = () => {
    setModalOpen(false);
    setSelectedGroup(null);
  };

  return (
    <section className="view-stack users-page">
      <div className="users-hero card">
        <div>
          <span className="eyebrow">Directory</span>
          <h1>Groups</h1>
          <p>Create access groups for family, friends, visitors, and contractors.</p>
        </div>
        <button className="primary-button" onClick={openCreate} disabled={!catalog.ready} type="button">
          <Plus size={17} /> Add Group
        </button>
      </div>

      {catalog.error ? <ErrorState title="Groups unavailable" description={catalog.error} onRetry={() => void refresh().catch(() => undefined)} retrying={catalog.loading} /> : null}
      {error ? <div className="auth-error inline-error">{error}</div> : null}
      {saved ? <div className="success-note" role="status">{saved}</div> : null}

      <div className="card users-card groups-card">
        <PanelHeader title="Group Directory" action={`${filtered.length} groups`} actionKind="select" />
        {filtered.length ? (
          <div className="users-table groups-table">
            {filtered.map((group) => {
              const peopleCount = group.people_count ?? 0;
              return (
                <button
                  className="user-row group-row directory-row-button"
                  key={group.id}
                  disabled={!catalog.ready} onClick={() => openEdit(group)}
                  aria-label={`Edit group ${group.name}`}
                  type="button"
                >
                  <span className={`group-mark ${group.category}`}>
                    <Users size={17} />
                  </span>
                  <span className="directory-row-copy">
                    <strong>{group.name}</strong>
                    <span>{group.subtype || group.description || "General access group"}</span>
                  </span>
                  <Badge tone={groupCategoryTone(group.category)}>{titleCase(group.category)}</Badge>
                  <span className="member-count">{peopleCount} {peopleCount === 1 ? "person" : "people"}</span>
                </button>
              );
            })}
          </div>
        ) : catalog.error ? null : !catalog.ready ? <LoadingState label="Loading groups" /> : (
          <EmptyState icon={Users} label="No groups match this view" description={query ? "Try another group name or category in search." : "Organise people into groups to keep access policies easier to manage."} action={!query ? <button className="secondary-button" onClick={openCreate} disabled={!catalog.ready} type="button"><Plus size={15} /> Create group</button> : undefined} />
        )}
      </div>

      {modalOpen ? (
        <GroupModal
          group={selectedGroup}
          mode={selectedGroup ? "edit" : "create"}
          onClose={closeModal}
          onSaved={async () => {
            closeModal();
            setSaved("Group saved.");
            try { await refresh(); } catch { setError("Group saved, but the list could not be refreshed. Refresh to see the latest data."); }
          }}
          setPageError={setError}
        />
      ) : null}
    </section>
  );
}

export function GroupModal({
  group,
  mode,
  onClose: finishClose,
  onSaved: finishSaved,
  setPageError
}: {
  group: Group | null;
  mode: "create" | "edit";
  onClose: () => void;
  onSaved: () => Promise<void>;
  setPageError: (message: string) => void;
}) {
  const memberPage = useDirectoryPage("people", { groupId: group?.id, enabled: Boolean(group) });
  const members = memberPage.items;
  const modalRef = React.useRef<HTMLFormElement>(null);
  const lifetime = useEditorLifetime(group?.id);
  const onClose = useModalClose(modalRef, finishClose);
  const onSaved = useModalClose(modalRef, finishSaved);
  const [form, setForm] = React.useState({
    name: group?.name ?? "",
    category: group?.category ?? "family",
    subtype: group?.subtype ?? "",
    description: group?.description ?? ""
  });
  const [error, setError] = React.useState("");
  const [submitting, setSubmitting] = React.useState(false);
  const submittingRef = React.useRef(false);
  const originalForm = React.useRef(JSON.stringify(form));
  const requestClose = useEditorDismiss(() => { lifetime.dispose(); return onClose(); }, JSON.stringify(form) !== originalForm.current, submitting, "group changes");

  const update = (field: keyof typeof form, value: string) => setForm((current) => ({ ...current, [field]: value }));

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (submittingRef.current) return;
    submittingRef.current = true;
    setError("");
    setPageError("");
    setSubmitting(true);
    try {
      const payload = {
        name: form.name,
        category: form.category,
        subtype: form.subtype || null,
        description: form.description || null
      };
      const id = mode === "edit" ? group?.id : undefined;
      const target = { target_entity: "Group", target_id: id,
        target_label: payload.name, reason: id ? "Update directory group" : "Create directory group" };
      if (id) {
        await confirmedPatch(`/api/v1/groups/${id}`, "group.update", { ...payload, group_id: id },
          target, payload, lifetime.isCurrent);
      } else {
        await confirmedPost("/api/v1/groups", "group.create", payload, target, payload, lifetime.isCurrent);
      }
      if (!lifetime.isCurrent()) return;
      lifetime.dispose();
      await onSaved();
    } catch (saveError) {
      if (!lifetime.isCurrent()) return;
      const message = saveError instanceof Error ? saveError.message : "Unable to save group";
      setError(message);
      setPageError(message);
    } finally {
      submittingRef.current = false;
      setSubmitting(false);
    }
  };

  return (
    <EditorForm modalRef={modalRef} className="group-modal" label="Group"
      title={mode === "edit" ? "Edit Group" : "Add Group"}
      description={mode === "edit" ? "Update group details and review assigned members." : "Define a membership bucket for access schedules and directory profiles."}
      onClose={requestClose} onSubmit={submit} saving={submitting}
      submitLabel={mode === "edit" ? "Save Changes" : "Save Group"}>
      {error ? <div className="auth-error">{error}</div> : null}
        <label className="field">
          <span>Group name</span>
          <div className="field-control">
            <Users size={17} />
            <input value={form.name} onChange={(event) => update("name", event.target.value)} required />
          </div>
        </label>
        <div className="field-grid">
          <label className="field">
            <span>Category</span>
            <select value={form.category} onChange={(event) => update("category", event.target.value)}>
              {groupCategoryOptions.map((option) => (
                <option key={option.value} value={option.value}>{option.label}</option>
              ))}
            </select>
          </label>
          <label className="field">
            <span>Subtype</span>
            <div className="field-control">
              <CircleDot size={17} />
              <input value={form.subtype} onChange={(event) => update("subtype", event.target.value)} placeholder="Gardener, overnight guest..." />
            </div>
          </label>
        </div>
        <label className="field">
          <span>Description</span>
          <textarea value={form.description} onChange={(event) => update("description", event.target.value)} />
        </label>
        {mode === "edit" ? (
          <div className="group-members-panel">
            <div className="panel-header">
              <h2>Members</h2>
              <span className="member-count">{memberPage.total} {memberPage.total === 1 ? "person" : "people"}</span>
            </div>
            <DirectoryPagination page={memberPage} />
            {members.length ? (
              <div className="group-member-list">
                {members.map((member) => (
                  <div className="group-member-row" key={member.id}>
                    <PersonAvatar person={member} />
                    <div>
                      <strong>{member.display_name}</strong>
                      <span>{member.vehicles.length ? member.vehicles.map((vehicle) => vehicle.registration_number).join(", ") : "No vehicles"}</span>
                    </div>
                    <Badge tone={member.is_active ? "green" : "gray"}>{member.is_active ? "Active" : "Inactive"}</Badge>
                  </div>
                ))}
              </div>
            ) : (
              <div className="empty-state compact">No members assigned</div>
            )}
          </div>
        ) : null}
    </EditorForm>
  );
}
