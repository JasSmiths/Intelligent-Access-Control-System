import React from "react";
import { getUsableViewportBounds, observeOverlayPlacement, placeTooltip } from "../lib/viewportPlacement";

type Selection = [string | null, React.Dispatch<React.SetStateAction<string | null>>];
const TooltipSelection = React.createContext<Selection | null>(null);

/** Related previews share a single selection, including portalled report cells. */
export function TooltipGroup({ className, children }: { className: string; children: React.ReactNode }) {
  const selection = React.useState<string | null>(null);
  return (
    <TooltipSelection.Provider value={selection}>
      <div className={className}>{children}</div>
    </TooltipSelection.Provider>
  );
}

/** Keep hover, keyboard and touch previews in the usable viewport, including after rotation. */
export function useAnchoredTooltip<T extends HTMLElement>(enabled = true) {
  const id = React.useId();
  const anchorRef = React.useRef<T>(null);
  const tooltipRef = React.useRef<HTMLDivElement>(null);
  const selection = React.useContext(TooltipSelection);
  if (!selection) throw new Error("Anchored tooltips require a TooltipGroup");
  const [activeId, setActiveId] = selection;
  const open = enabled && activeId === id;
  const show = () => { if (enabled && !open) setActiveId(id); };
  const hide = React.useCallback(() => {
    setActiveId(current => current === id ? null : current);
  }, [id, setActiveId]);

  React.useLayoutEffect(() => {
    const anchor = anchorRef.current;
    const tooltip = tooltipRef.current;
    if (!open || !anchor || !tooltip) return;

    const update = () => {
      const rect = anchor.getBoundingClientRect();
      const bounds = getUsableViewportBounds();
      const outside = rect.bottom < bounds.top || rect.top > bounds.bottom || rect.right < bounds.left || rect.left > bounds.right;
      tooltip.style.visibility = outside ? "hidden" : "visible";
      const width = bounds.right - bounds.left;
      tooltip.style.maxWidth = `${width}px`;
      const size = { width: tooltip.offsetWidth, height: tooltip.scrollHeight + tooltip.offsetHeight - tooltip.clientHeight };
      const placement = placeTooltip(rect, size, bounds);
      // Inline rosters use the stat as their origin. Portalled previews use the viewport.
      const inline = tooltip.offsetParent === anchor;
      tooltip.style.left = `${placement.left - (inline ? rect.left : 0)}px`;
      tooltip.style.top = `${placement.top - (inline ? rect.top : 0)}px`;
      tooltip.style.setProperty("--tooltip-height", `${placement.maxHeight}px`);
    };

    const closeOutside = (event: PointerEvent) => {
      if (event.target instanceof Node && !anchor.contains(event.target) && !tooltip.contains(event.target)) hide();
    };
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") hide();
    };
    const disconnect = observeOverlayPlacement(anchor, tooltip, update);
    document.addEventListener("pointerdown", closeOutside);
    document.addEventListener("keydown", closeOnEscape);
    return () => {
      disconnect();
      document.removeEventListener("pointerdown", closeOutside);
      document.removeEventListener("keydown", closeOnEscape);
    };
  }, [hide, open]);

  return {
    open,
    trigger: {
      ref: anchorRef,
      "aria-describedby": open ? id : undefined,
      onFocus: show,
      onClick: show,
      onBlur: hide,
      // Reflow can send mouseenter under a stationary cursor during rotation.
      onMouseMove: show,
      onMouseLeave: () => {
        if (open && document.activeElement !== anchorRef.current) hide();
      },
      onKeyDown: (event: React.KeyboardEvent<T>) => {
        const tooltip = tooltipRef.current;
        if (!open || !tooltip || tooltip.scrollHeight <= tooltip.clientHeight) return;
        if (event.key === "ArrowUp" || event.key === "ArrowDown") {
          event.preventDefault();
          tooltip.scrollTop += event.key === "ArrowUp" ? -44 : 44;
        }
      }
    },
    tooltip: { id, ref: tooltipRef, role: "tooltip", hidden: !open }
  };
}
