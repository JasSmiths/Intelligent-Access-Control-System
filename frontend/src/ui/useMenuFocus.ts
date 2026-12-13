import { useCallback, useLayoutEffect, useRef, type RefObject } from "react";

/** Open an action menu at its first item and leave via the original control, even for portals. */
export function useMenuFocus(
  ready: boolean,
  menuRef: RefObject<HTMLElement | null>,
  triggerRef: RefObject<HTMLElement | null>,
  onClose: () => void,
) {
  const close = useRef(onClose);
  close.current = onClose;
  const dismiss = useCallback(() => {
    triggerRef.current?.focus({ preventScroll: true });
    close.current();
  }, [triggerRef]);

  useLayoutEffect(() => {
    const menu = menuRef.current;
    const trigger = triggerRef.current;
    if (!ready || !menu || !trigger) return;

    const items = () => Array.from(menu.querySelectorAll<HTMLButtonElement>('[role="menuitem"]:enabled'));
    // A schedule with nothing to paste can have only Clear All enabled.
    const first = menu.querySelector<HTMLButtonElement>('[role="menuitem"]');
    (first && !first.disabled ? first : menu).focus({ preventScroll: true });

    const outside = (event: Event) => {
      const target = event.target;
      if (!(target instanceof Node) || menu.contains(target) || trigger.contains(target)) return;
      close.current();
    };
    const navigate = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey) return;
      if (event.key === "Escape" || event.key === "Tab") {
        if (event.key === "Escape") {
          event.preventDefault();
          event.stopPropagation();
        }
        // Let Tab continue from the trigger, including for portalled menus.
        dismiss();
        return;
      }
      const buttons = items();
      const index = buttons.findIndex(button => button === document.activeElement);
      let next: number;
      switch (event.key) {
        case "Home": next = 0; break;
        case "End": next = buttons.length - 1; break;
        case "ArrowUp": next = index <= 0 ? buttons.length - 1 : index - 1; break;
        case "ArrowDown": next = index === buttons.length - 1 ? 0 : index + 1; break;
        default: return;
      }
      event.preventDefault();
      buttons[next]?.focus();
    };

    document.addEventListener("keydown", navigate, true);
    document.addEventListener("pointerdown", outside);
    document.addEventListener("focusin", outside);
    return () => {
      document.removeEventListener("keydown", navigate, true);
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("focusin", outside);
    };
  }, [dismiss, menuRef, ready, triggerRef]);

  return dismiss;
}
