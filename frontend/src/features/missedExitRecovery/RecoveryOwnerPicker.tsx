import { DirectoryPagination } from "../directory/DirectoryPagination";
import type { useDirectoryOptions } from "../directory/reads";

type Props = {
  page: ReturnType<typeof useDirectoryOptions<"people">>;
  value: string;
  onChange: (id: string) => void;
  filter?: boolean;
};

export function RecoveryOwnerPicker({ page, value, onChange, filter = false }: Props) {
  return (
    <div className="recovery-owner-picker">
      <label className="field">
        <span>{filter ? "Search owner filter" : "Search recovery owner"}</span>
        <input placeholder="Search people" value={page.query} onChange={(event) => page.setQuery(event.target.value)} />
      </label>
      <label className="field">
        <span>{filter ? "Owner filter" : "Configure owner"}</span>
        <select value={value} onChange={(event) => onChange(event.target.value)}>
          <option value="">{filter ? "All owners" : "Select owner"}</option>
          {page.items.map((person) => <option key={person.id} value={person.id}>{person.display_name}</option>)}
        </select>
      </label>
      <DirectoryPagination page={page} />
    </div>
  );
}
