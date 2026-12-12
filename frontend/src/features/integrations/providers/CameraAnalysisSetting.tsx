import React from "react";
import { confirmedPatch, isMutationNotStarted } from "../../../api/confirmed";
import type { SettingsMap, SettingsSaveReceipt, UserAccount } from "../../../api/types";
import { settingsActivationWarning } from "../../../lib/settings";
import { ReadSignalsContext } from "../../../lib/readSignals";
import { useConfirm } from "../../../ui/useConfirm";
import { useEditorLifetime } from "../../../ui/useEditorLifetime";

export function CameraAnalysisSetting({ currentUser, values, loading, onChanged }: { currentUser: UserAccount; values: SettingsMap; loading: boolean; onChanged: () => Promise<void> }) {
  const signals = React.useContext(ReadSignalsContext);
  const identity = React.useMemo(() => ({ signals, user: currentUser.id, role: currentUser.role }), [signals, currentUser.id, currentUser.role]);
  const lifetime = useEditorLifetime(identity);
  const pending = React.useRef(false);
  const [saving, setSaving] = React.useState(false);
  const [error, setError] = React.useState("");
  React.useLayoutEffect(() => { pending.current = false; setSaving(false); setError(""); }, [lifetime]);
  const askConfirm = useConfirm();
  const enabled = values.automatic_openai_analysis_enabled === true;
  const disabled = currentUser.role !== "admin" || loading || saving;
  const save = async (value: boolean) => {
    const key = "automatic_openai_analysis_enabled";
    if (disabled || pending.current || !lifetime.isCurrent()) return;
    pending.current = true; setSaving(true); setError("");
    try {
      if (value && !await askConfirm({
        title: "Allow automatic OpenAI analysis?",
        message: "When travel direction is unclear, IACS may send a gate snapshot or two recorded frames to the configured OpenAI endpoint. Images can show people and number plates. Turn off automatic checks to return to Local mode.",
        confirmLabel: "Enable automatic checks"
      })) return;
      if (!lifetime.isCurrent()) return;
      const payload = { values: { [key]: value } };
      const result = await confirmedPatch<SettingsSaveReceipt>("/api/v1/settings", "settings.update", payload, {
        target_entity: "SystemSetting", target_id: key, target_label: String(value),
        reason: "Change automatic OpenAI direction checks"
      }, payload, lifetime.isCurrent);
      if (isMutationNotStarted(result) || !lifetime.isCurrent()) return;
      setError(settingsActivationWarning(result));
      void onChanged().catch(() => undefined);
    } catch (error) { if (lifetime.isCurrent()) setError(error instanceof Error ? error.message : "Unable to save camera analysis settings."); }
    finally { if (lifetime.isCurrent()) { pending.current = false; setSaving(false); } }
  };
  return <div className="camera-analysis-settings">
    {currentUser.role === "admin" && <>
      <label>
        <input type="checkbox" checked={enabled} disabled={disabled || (!enabled && !values.openai_api_key)}
          onChange={(event) => void save(event.target.checked)} />
        Automatic OpenAI direction checks
      </label>
      {!enabled && <small>Local mode. No images are sent for analysis.</small>}
      {!values.openai_api_key && <small>Configure OpenAI to allow automatic checks.</small>}
    </>}
    {error && <p role="alert">{error}</p>}
  </div>;
}
