import { AtSign, Car, ChevronDown, ChevronRight, Link2, Mail, Smartphone, type LucideIcon } from "lucide-react";
import React from "react";

import { displayUserName, titleCase } from "../../lib/format";
import { mediaSource } from "../../lib/media";
import type { Person, UserAccount, Vehicle } from "../../api/types";

import { personInitials } from "./model";
import type { DirectoryGroupSection } from "./model";

export function DirectoryGroupAccordion<T>({
  section,
  singularLabel,
  pluralLabel,
  expanded,
  onToggle,
  children
}: {
  section: DirectoryGroupSection<T>;
  singularLabel: string;
  pluralLabel: string;
  expanded: boolean;
  onToggle: () => void;
  children: React.ReactNode;
}) {
  const bodyId = React.useId();
  const count = section.items.length;
  return (
    <article className={expanded ? "directory-group expanded" : "directory-group"}>
      <button
        aria-controls={bodyId}
        aria-expanded={expanded}
        className="directory-group-header"
        onClick={onToggle}
        type="button"
      >
        <span className="directory-group-chevron" aria-hidden="true">
          {expanded ? <ChevronDown size={16} /> : <ChevronRight size={16} />}
        </span>
        <span className="directory-group-title">
          <strong>{section.name}</strong>
          {section.category ? <small>{titleCase(section.category)}</small> : null}
        </span>
        <span className="directory-group-count">{count} {count === 1 ? singularLabel : pluralLabel}</span>
      </button>
      {expanded ? (
        <div className="directory-group-body" id={bodyId}>
          {children}
        </div>
      ) : null}
    </article>
  );
}

function AccountDetail({ icon: Icon, label, value }: { icon: LucideIcon; label?: string; value: string }) {
  const domain = value.lastIndexOf("@");
  return (
    <li>
      <Icon size={13} aria-hidden="true" />
      <span>
        {label && <span className="sr-only">{label} </span>}
        {domain > 0 ? <>{value.slice(0, domain)}<wbr />{value.slice(domain)}</> : value}
      </span>
    </li>
  );
}

export function AccountIdentity({ user, linkedName }: { user: UserAccount; linkedName?: string }) {
  return (
    <div className="user-identity">
      <strong>{displayUserName(user)}</strong>
      <ul className="account-details">
        <AccountDetail icon={AtSign} label="Username" value={user.username} />
        {user.email && <AccountDetail icon={Mail} label="Email" value={user.email} />}
        {user.mobile_phone_number && <AccountDetail icon={Smartphone} label="Mobile phone" value={user.mobile_phone_number} />}
        {user.person_id && <AccountDetail icon={Link2} value={`Linked to ${linkedName ?? "directory person"}`} />}
      </ul>
    </div>
  );
}

export function PersonAvatar({ person, size = "normal" }: { person: Person; size?: "normal" | "large" }) {
  const imageSource = mediaSource(person.profile_photo_url, person.profile_photo_data_url, "thumb");
  return (
    <span className={size === "large" ? "profile-photo large" : "profile-photo"} aria-label={person.display_name}>
      {imageSource ? <img alt="" decoding="async" loading="lazy" src={imageSource} /> : personInitials(person)}
    </span>
  );
}

export function VehiclePhoto({ vehicle, size = "normal" }: { vehicle: Pick<Vehicle, "registration_number" | "vehicle_photo_url" | "vehicle_photo_data_url">; size?: "normal" | "large" }) {
  const imageSource = mediaSource(vehicle.vehicle_photo_url, vehicle.vehicle_photo_data_url, "thumb");
  return (
    <span className={size === "large" ? "vehicle-photo large" : "vehicle-photo"} aria-label={vehicle.registration_number}>
      {imageSource ? <img alt="" decoding="async" loading="lazy" src={imageSource} /> : <Car size={size === "large" ? 24 : 18} />}
    </span>
  );
}
