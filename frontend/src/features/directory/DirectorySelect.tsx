import { useId } from "react";
import { DirectoryPagination } from "./DirectoryPagination";
import type { useDirectoryOptions } from "./reads";

type DirectorySource =
  | { kind: "people"; page: ReturnType<typeof useDirectoryOptions<"people">> }
  | { kind: "vehicles"; page: ReturnType<typeof useDirectoryOptions<"vehicles">> };

type Props = DirectorySource & {
  label: string;
  searchLabel: string;
  emptyLabel: string;
  value: string;
  onChange: (id: string) => void;
};

export function DirectorySelect(props: Props) {
  const id = useId();
  const { page } = props;
  return (
    <div className="field directory-select">
      <label htmlFor={id}>{props.label}</label>
      <input
        aria-label={props.searchLabel}
        placeholder={props.kind === "people" ? "Search people" : "Search vehicles"}
        value={page.query}
        onChange={event => page.setQuery(event.target.value)}
      />
      <select id={id} value={props.value} onChange={event => props.onChange(event.target.value)}>
        <option value="">{props.emptyLabel}</option>
        {props.kind === "people"
          ? props.page.items.map(person => <option key={person.id} value={person.id}>{person.display_name}</option>)
          : props.page.items.map(vehicle => <option key={vehicle.id} value={vehicle.id}>{vehicle.registration_number}</option>)}
      </select>
      <DirectoryPagination page={page} />
    </div>
  );
}
