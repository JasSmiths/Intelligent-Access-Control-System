import { Camera, UserRound } from "lucide-react";
import React from "react";

type Controls = {
  onChoose: (file: File) => void;
  onRemove: () => void;
};

export function PhotoUpload({ children, label, hasPhoto, onChoose, onRemove }: Controls & {
  children: React.ReactNode;
  label: string;
  hasPhoto: boolean;
}) {
  const input = React.useRef<HTMLInputElement>(null);
  const button = React.useRef<HTMLButtonElement>(null);
  return (
    <div className="photo-upload">
      {children}
      <div className="photo-upload-actions">
        <button ref={button} className="secondary-button" onClick={() => input.current?.click()} type="button">
          <Camera size={16} aria-hidden="true" />
          <span>{hasPhoto ? "Change photo" : label}</span>
        </button>
        <input ref={input} hidden accept="image/*" type="file" onChange={event => {
          const file = event.currentTarget.files?.[0];
          // Allow selecting the same file again after removing it or correcting an error.
          event.currentTarget.value = "";
          if (file) onChoose(file);
        }} />
        {hasPhoto && (
          <button className="secondary-button" type="button" onClick={() => {
            onRemove();
            button.current?.focus();
          }}>
            Remove
          </button>
        )}
      </div>
    </div>
  );
}

export function ProfilePhotoUpload({ firstName, lastName, source, ...controls }: Controls & {
  firstName: string;
  lastName: string;
  source: string;
}) {
  const initials = [firstName, lastName].map(name => name.trim()[0]).join("").toUpperCase();
  return (
    <PhotoUpload {...controls} hasPhoto={Boolean(source)} label="Upload profile picture">
      <span className="profile-photo large" aria-hidden="true">
        {source ? <img src={source} alt="" decoding="async" /> : initials || <UserRound size={24} />}
      </span>
    </PhotoUpload>
  );
}
