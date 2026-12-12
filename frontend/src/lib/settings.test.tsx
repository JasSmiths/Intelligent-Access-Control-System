import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { useSettings } from "./settings";
import { api } from "../api/client";

afterEach(() => vi.restoreAllMocks());
const target = { target_entity: "SystemSetting", target_label: "Example", reason: "Update example" };
const values = { gate_admission_device_key: "entry" };

it("confirms the same settings it writes, then keeps the accepted receipt when activation needs attention", async () => {
  vi.spyOn(api, "get").mockResolvedValue([]);
  const confirm = vi.spyOn(api, "post").mockResolvedValue({ confirmation_token: "inert" });
  const write = vi.spyOn(api, "patch").mockResolvedValue({
    settings: [{ key: "gate_admission_device_key", value: "entry" }], activation: { state: "pending" }
  });
  const { result } = renderHook(() => useSettings("access"));
  await waitFor(() => expect(result.current.loading).toBe(false));
  await act(async () => { await result.current.save(values, target); });
  expect(confirm).toHaveBeenCalledWith("/api/v1/action-confirmations", { action: "settings.update", payload: { values }, ...target });
  expect(write).toHaveBeenCalledWith("/api/v1/settings", { values, confirmation_token: "inert" });
  expect(result.current.values).toEqual(values);
  expect(result.current.error).toContain("Settings saved.");
});

it("cannot start a settings write after the editor went away during confirmation", async () => {
  vi.spyOn(api, "get").mockResolvedValue([]);
  let resolve!: (value: { confirmation_token: string }) => void;
  vi.spyOn(api, "post").mockReturnValue(new Promise((done) => { resolve = done; }));
  const write = vi.spyOn(api, "patch");
  const view = renderHook(() => useSettings("access"));
  const save = view.result.current.save(values, target);
  view.unmount();
  resolve({ confirmation_token: "inert" });
  await save;
  expect(write).not.toHaveBeenCalled();
});
