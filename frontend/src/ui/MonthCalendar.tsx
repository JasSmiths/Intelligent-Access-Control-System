import React from "react";
import { ChevronLeft, ChevronRight } from "lucide-react";

const weekdayLabels = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"];
const dayLabel = new Intl.DateTimeFormat(undefined, { dateStyle: "long", timeZone: "UTC" });
const monthLabel = new Intl.DateTimeFormat(undefined, { month: "long", year: "numeric", timeZone: "UTC" });

// Only calendar dates cross this boundary. The caller owns the time and timezone.
// UTC arithmetic keeps every grid row seven days long across daylight-saving changes.
export type CalendarDate = { year: number; monthIndex: number; day: number };

function calendarDays(year: number, monthIndex: number) {
  const firstDay = new Date(Date.UTC(year, monthIndex, 1));
  const mondayOffset = (firstDay.getUTCDay() + 6) % 7;
  const start = new Date(firstDay);
  start.setUTCDate(firstDay.getUTCDate() - mondayOffset);
  return Array.from({ length: 42 }, (_, index) => {
    const next = new Date(start);
    next.setUTCDate(start.getUTCDate() + index);
    return next;
  });
}

type Props = {
  calendarRef?: React.RefObject<HTMLDivElement | null>;
  selected: CalendarDate;
  onSelect: (date: CalendarDate) => void;
};

export function MonthCalendar({ calendarRef, selected, onSelect }: Props) {
  const localRef = React.useRef<HTMLDivElement>(null);
  const gridRef = calendarRef ?? localRef;
  const selectedKey = Date.UTC(selected.year, selected.monthIndex, selected.day);
  const [cursor, setCursor] = React.useState(() => new Date(selectedKey));
  const moveFocus = React.useRef(false);
  const year = cursor.getUTCFullYear();
  const month = cursor.getUTCMonth();
  const days = React.useMemo(() => calendarDays(year, month), [year, month]);

  React.useLayoutEffect(() => {
    if (!moveFocus.current) return;
    moveFocus.current = false;
    const day = gridRef.current?.querySelector<HTMLButtonElement>("button[tabindex='0']");
    day?.focus({ preventScroll: true });
    day?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [gridRef, cursor]);

  function changeMonth(offset: number) {
    if (gridRef.current) gridRef.current.scrollTop = 0;
    setCursor(new Date(Date.UTC(year, month + offset, 1)));
  }

  function move(event: React.KeyboardEvent<HTMLButtonElement>, day: Date) {
    if (event.ctrlKey || event.altKey || event.metaKey) return;
    const weekday = (day.getUTCDay() + 6) % 7;
    let step: number;
    switch (event.key) {
      case "ArrowLeft": step = -1; break;
      case "ArrowRight": step = 1; break;
      case "ArrowUp": step = -7; break;
      case "ArrowDown": step = 7; break;
      case "Home": step = -weekday; break;
      case "End": step = 6 - weekday; break;
      default: return;
    }
    event.preventDefault();
    const next = new Date(day);
    next.setUTCDate(day.getUTCDate() + step);
    moveFocus.current = true;
    setCursor(next);
  }

  return (
    <>
      <div className="month-picker-header">
        <button aria-label="Previous month" onClick={() => changeMonth(-1)} type="button"><ChevronLeft size={16} /></button>
        <strong aria-live="polite">{monthLabel.format(cursor)}</strong>
        <button aria-label="Next month" onClick={() => changeMonth(1)} type="button"><ChevronRight size={16} /></button>
      </div>
      <div className="month-picker-days" ref={gridRef}>
        {weekdayLabels.map(day => <span key={day}>{day}</span>)}
        {days.map(day => {
          const key = day.getTime();
          return (
            <button
              className={key === selectedKey ? "active" : day.getUTCMonth() === month ? undefined : "muted"}
              key={key}
              tabIndex={key === cursor.getTime() ? 0 : -1}
              aria-pressed={key === selectedKey}
              aria-label={dayLabel.format(day)}
              onClick={() => {
                setCursor(day);
                onSelect({ year: day.getUTCFullYear(), monthIndex: day.getUTCMonth(), day: day.getUTCDate() });
              }}
              onKeyDown={event => move(event, day)}
              type="button"
            >
              {day.getUTCDate()}
            </button>
          );
        })}
      </div>
    </>
  );
}
