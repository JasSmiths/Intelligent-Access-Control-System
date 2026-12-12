import React from "react";
import { confirmedPatch, isMutationNotStarted } from "../../../api/confirmed";
import type { SettingsMap, SettingsSaveReceipt, UserAccount } from "../../../api/types";
import { settingsActivationWarning } from "../../../lib/settings";
import { ReadSignalsContext } from "../../../lib/readSignals";
import type { LlmProviderKey } from "../../../lib/format";
import { useConfirm } from "../../../ui/useConfirm";
import { useEditorLifetime } from "../../../ui/useEditorLifetime";
import { CameraAiProviderSelector } from "../catalog";

export function CameraAiProviderSettings({ currentUser, values, loading, onChanged }: { currentUser: UserAccount; values: SettingsMap; loading: boolean; onChanged: () => Promise<void> }) {
  const signals = React.useContext(ReadSignalsContext);
  const identity = React.useMemo(() => ({ signals, user: currentUser.id, role: currentUser.role }), [signals, currentUser.id, currentUser.role]);
  const lifetime = useEditorLifetime(identity);
  const pending = React.useRef(false);
  const [saving, setSaving] = React.useState(false);
  const [error, setError] = React.useState("");
  React.useLayoutEffect(() => { pending.current = false; setSaving(false); setError(""); }, [lifetime]);
  const askConfirm = useConfirm();
  const enabled = values.automatic_openai_analysis_enabled === true;
  const local = !values.llm_provider || values.llm_provider === "local";
  const disabled = currentUser.role !== "admin" || loading || saving;
  const save = async (key: "llm_provider" | "automatic_openai_analysis_enabled", value: LlmProviderKey | boolean) => {
    if (disabled || pending.current || !lifetime.isCurrent()) return;
    pending.current = true; setSaving(true); setError("");
    try {
      if (value === true && !await askConfirm({
        title: "Allow automatic OpenAI analysis?",
        message: "When travel direction is unclear, IACS may send a gate snapshot or two recorded frames to the configured OpenAI endpoint. Images can show people and number plates. Local diagnostics blocks all external camera analysis.",
        confirmLabel: "Enable automatic checks"
      })) return;
      if (!lifetime.isCurrent()) return;
      const payload = { values: { [key]: value } };
      const result = await confirmedPatch<SettingsSaveReceipt>("/api/v1/settings", "settings.update", payload, {
        target_entity: "SystemSetting", target_id: key, target_label: String(value),
        reason: key === "llm_provider" ? "Update manual camera provider" : "Change automatic OpenAI direction checks"
      }, payload, lifetime.isCurrent);
      if (isMutationNotStarted(result) || !lifetime.isCurrent()) return;
      setError(settingsActivationWarning(result));
      void onChanged().catch(() => undefined);
    } catch (error) { if (lifetime.isCurrent()) setError(error instanceof Error ? error.message : "Unable to save camera AI provider."); }
    finally { if (lifetime.isCurrent()) { pending.current = false; setSaving(false); } }
  };
  return <div className="camera-analysis-settings">
    <CameraAiProviderSelector saving={disabled} values={values} onChange={(provider) => save("llm_provider", provider)} />
    {currentUser.role === "admin" && <>
      <label>
        <input type="checkbox" checked={enabled} disabled={disabled || (!enabled && (local || !values.openai_api_key))}
          onChange={(event) => void save("automatic_openai_analysis_enabled", event.target.checked)} />
        Automatic OpenAI direction checks
      </label>
      {local && <small>Local blocks all external camera analysis.</small>}
      {!local && !values.openai_api_key && <small>Configure OpenAI to allow automatic checks.</small>}
    </>}
    {error && <p role="alert">{error}</p>}
  </div>;
}
