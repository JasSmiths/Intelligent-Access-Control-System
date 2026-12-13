import React from "react";
import { createPortal } from "react-dom";
import { CalendarDays, Clock3 } from "lucide-react";
import { MonthCalendar, type CalendarDate } from "../../ui/MonthCalendar";
import { getUsableViewportBounds, observeOverlayPlacement, placeOverlay } from "../../lib/viewportPlacement";
import { parseDateTimeInput, toDateTimeInputValue } from "./model";

function formatReportPickerValue(date: Date) {
  return new Intl.DateTimeFormat(undefined, {
    timeZone: "UTC",
    day: "2-digit",
    hour: "2-digit",
    hour12: false,
    minute: "2-digit",
    month: "short",
    year: "numeric"
  }).format(date);
}

function clampDateTimePart(value: number, min: number, max: number) {
  if (!Number.isFinite(value)) return min;
  return Math.min(max, Math.max(min, value));
}

export function ReportsDateTimePicker({
  label,
  onChange,
  value
}: {
  label: string;
  onChange: (value: string) => void;
  value: string;
}) {
  const pickerId = React.useId();
  const [open, setOpen] = React.useState(false);
  const buttonRef = React.useRef<HTMLButtonElement | null>(null);
  const popoverRef = React.useRef<HTMLDivElement | null>(null);
  const calendarRef = React.useRef<HTMLDivElement | null>(null);
  const selectedDate = React.useMemo(() => parseDateTimeInput(value), [value]);
  const finish = React.useCallback(() => {
    setOpen(false);
    buttonRef.current?.focus({ preventScroll: true });
  }, []);

  React.useEffect(() => {
    if (!open) return undefined;
    const closeOnOutside = (event: Event) => {
      const target = event.target;
      if (!(target instanceof Node)) return;
      if (buttonRef.current?.contains(target) || popoverRef.current?.contains(target)) return;
      setOpen(false);
    };
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") finish();
    };
    window.addEventListener("pointerdown", closeOnOutside);
    window.addEventListener("focusin", closeOnOutside);
    window.addEventListener("keydown", closeOnEscape);
    return () => {
      window.removeEventListener("pointerdown", closeOnOutside);
      window.removeEventListener("focusin", closeOnOutside);
      window.removeEventListener("keydown", closeOnEscape);
    };
  }, [open, finish]);

  React.useLayoutEffect(() => {
    if (!open) return undefined;
    let lastCalendarHeight = -1;
    const update = () => {
      const button = buttonRef.current;
      const popover = popoverRef.current;
      const calendar = calendarRef.current;
      if (!button || !popover || !calendar) return;
      const bounds = getUsableViewportBounds();
      const available = bounds.bottom - bounds.top;
      const usableWidth = bounds.right - bounds.left;
      // The software keyboard changes the visual viewport without a media-query resize.
      // Leave room for six weeks, the month navigation and the time fields.
      const compact = available < 510;
      popover.toggleAttribute("data-compact", compact);
      popover.toggleAttribute("data-split", compact && usableWidth >= 464);
      popover.style.maxWidth = `${usableWidth}px`;
      // Measure against this viewport, independent of the previous anchor or orientation.
      popover.style.setProperty("--picker-available", `${available}px`);
      const { width, height } = popover.getBoundingClientRect();
      const placement = placeOverlay(button.getBoundingClientRect(), { width, height }, bounds, { gap: 10, alignment: "center" });
      const top = placement.maxHeight < height ? bounds.top + (available - height) / 2 : placement.top;
      popover.style.setProperty("--picker-left", `${placement.left}px`);
      popover.style.setProperty("--picker-top", `${top}px`);
      popover.style.setProperty("--picker-height", `${height}px`);
      popover.style.visibility = "visible";

      // Re-centre on open or resize only. Scrolling to another week is intentional.
      if (calendar.clientHeight !== lastCalendarHeight) {
        lastCalendarHeight = calendar.clientHeight;
        const cursor = calendar.querySelector<HTMLButtonElement>("button[tabindex='0']");
        const weekday = calendar.querySelector("span");
        if (!cursor || !weekday) return;
        const day = cursor.getBoundingClientRect();
        const firstRow = weekday.getBoundingClientRect().bottom;
        const bottom = calendar.getBoundingClientRect().bottom;
        if (day.top < firstRow || day.bottom > bottom) {
          calendar.scrollTop += (day.top + day.bottom - firstRow - bottom) / 2;
        }
      }
    };
    const disconnect = observeOverlayPlacement(buttonRef.current, popoverRef.current, update);
    calendarRef.current?.querySelector<HTMLButtonElement>("button[tabindex='0']")?.focus({ preventScroll: true });
    return disconnect;
  }, [open]);

  const updateDate = (nextDate: Date) => {
    onChange(toDateTimeInputValue(nextDate));
  };

  const setDay = ({ year, monthIndex, day }: CalendarDate) => {
    const next = new Date(selectedDate);
    next.setUTCFullYear(year, monthIndex, day);
    next.setUTCSeconds(0, 0);
    updateDate(next);
  };

  const setTimePart = (part: "hour" | "minute", rawValue: string) => {
    const parsed = Number(rawValue);
    const next = new Date(selectedDate);
    if (part === "hour") next.setUTCHours(clampDateTimePart(parsed, 0, 23));
    if (part === "minute") next.setUTCMinutes(clampDateTimePart(parsed, 0, 59));
    next.setUTCSeconds(0, 0);
    updateDate(next);
  };

  return (
    <div className="report-date-time-field">
      <span>{label}</span>
      <button
        aria-label={label}
        aria-haspopup="dialog"
        disabled={!value}
        aria-controls={open ? pickerId : undefined}
        aria-expanded={open}
        className="report-date-time-trigger"
        onClick={() => setOpen((current) => !current)}
        ref={buttonRef}
        type="button"
      >
        <CalendarDays size={15} />
        <strong>{value ? formatReportPickerValue(selectedDate) : "Loading site time…"}</strong>
        <Clock3 size={14} />
      </button>
      {open ? createPortal(
        <div
          className="report-date-time-popover"
          aria-label={`${label} date and time`}
          id={pickerId}
          ref={popoverRef}
          role="dialog"
        >
          <MonthCalendar
            calendarRef={calendarRef}
            selected={{ year: selectedDate.getUTCFullYear(), monthIndex: selectedDate.getUTCMonth(), day: selectedDate.getUTCDate() }}
            onSelect={setDay}
          />
          <div className="report-date-time-footer">
            <label>
              <span>Hour</span>
              <input
                inputMode="numeric"
                max={23}
                min={0}
                onFocus={event => event.currentTarget.select()}
                onChange={event => setTimePart("hour", event.target.value)}
                type="number"
                value={String(selectedDate.getUTCHours()).padStart(2, "0")}
              />
            </label>
            <label>
              <span>Min</span>
              <input
                inputMode="numeric"
                max={59}
                min={0}
                onFocus={event => event.currentTarget.select()}
                onChange={event => setTimePart("minute", event.target.value)}
                type="number"
                value={String(selectedDate.getUTCMinutes()).padStart(2, "0")}
              />
            </label>
            <button className="primary-button" type="button" onClick={finish}>Done</button>
          </div>
        </div>,
        document.body
      ) : null}
    </div>
  );
}
