import { api, createActionConfirmation } from "./client";
import type { ActionConfirmationOptions } from "./types";

export type MutationStartGuard = () => boolean;
const stopped = { mutationStarted: false, reason: "owner_disposed" } as const;
type MutationNotStarted = typeof stopped;
export function isMutationNotStarted(value: unknown): value is MutationNotStarted {
  return value === stopped;
}

type Fields = Record<string, unknown>;
type Request = [path: string, action: string, payload: Fields, target: ActionConfirmationOptions];
function confirmed(method: "post" | "patch" | "delete") {
  function write<T = void>(...args: [...Request, body?: Fields]): Promise<T>;
  function write<T = void>(...args: [...Request, body: Fields | undefined, beforeWrite: MutationStartGuard]): Promise<T | MutationNotStarted>;
  async function write<T>(path: string, action: string, payload: Fields, target: ActionConfirmationOptions,
    body = method === "delete" ? {} : payload, beforeWrite?: MutationStartGuard): Promise<T | MutationNotStarted> {
    if (beforeWrite && !beforeWrite()) return stopped;
    const { confirmation_token } = await createActionConfirmation(action, payload, target);
    if (beforeWrite && !beforeWrite()) return stopped;
    // A started write keeps its server result, even if its editor closes.
    return api[method]<T>(path, { ...body, confirmation_token });
  }
  return write;
}
export const confirmedPost = confirmed("post");
export const confirmedPatch = confirmed("patch");
export const confirmedDelete = confirmed("delete");
