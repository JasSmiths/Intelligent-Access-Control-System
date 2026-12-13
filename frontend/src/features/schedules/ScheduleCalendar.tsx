import React from "react";
import { PencilLine } from "lucide-react";
import { scheduleDays } from "../../lib/format";
import { formatSlotLabel, scheduleDayNames, scheduleSlotCount, scheduleSlotKey, type ScheduleCellPoint } from "./model";

type Props = {
  calendarRef: React.RefObject<HTMLDivElement | null>;
  selectedSlots: ReadonlySet<string>;
  onMenu: (day: number, slot: number, event: React.MouseEvent<HTMLButtonElement> | React.KeyboardEvent<HTMLButtonElement>) => void;
  onPaint: (day: number, slot: number, event: React.PointerEvent<HTMLButtonElement>) => void;
  onToggle: (key: string) => void;
};

export function ScheduleCalendar({ calendarRef, selectedSlots, onMenu, onPaint, onToggle }: Props) {
  const [draw, setDraw] = React.useState(false);
  const [cursor, setCursor] = React.useState<ScheduleCellPoint>({ day: 0, slot: 0 });
  const painted = React.useRef(false);

  // A touch scroll can be cancelled by the browser. Change a slot on tap only,
  // unless the user has explicitly enabled finger drawing for a range.
  const start = (day: number, slot: number, event: React.PointerEvent<HTMLButtonElement>) => {
    painted.current = event.button === 0 && !event.ctrlKey && (event.pointerType !== "touch" || draw);
    if (painted.current) onPaint(day, slot, event);
  };

  const move = (event: React.KeyboardEvent<HTMLButtonElement>, day: number, slot: number) => {
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    if (event.key === "ContextMenu" || (event.shiftKey && event.key === "F10")) {
      onMenu(day, slot, event);
      return;
    }
    switch (event.key) {
      case "ArrowUp": slot -= 1; break;
      case "ArrowDown": slot += 1; break;
      case "ArrowLeft": day -= 1; break;
      case "ArrowRight": day += 1; break;
      case "Home": slot = 0; break;
      case "End": slot = scheduleSlotCount - 1; break;
      default: return;
    }
    event.preventDefault();
    const target = calendarRef.current?.querySelector<HTMLButtonElement>(`[data-day="${day}"][data-slot="${slot}"]`);
    target?.focus({ preventScroll: true });
    target?.scrollIntoView({ block: "nearest", inline: "nearest" });
  };

  return (
    <>
      <div className="schedule-touch-tools">
        <span>{draw ? "Drag across slots to set a range." : "Tap a slot to change it. Swipe to scroll."}</span>
        <button aria-pressed={draw} className="secondary-button" onClick={() => setDraw(!draw)} type="button">
          <PencilLine size={15} /> Draw
        </button>
      </div>
      <div className={draw ? "schedule-calendar drawing" : "schedule-calendar"} onDragStart={(event) => event.preventDefault()} ref={calendarRef}>
        <div className="schedule-calendar-head">
          <span />
          {scheduleDays.map((day) => <strong key={day}>{day}</strong>)}
        </div>
        <div className="schedule-calendar-body">
          <div className="schedule-time-axis" aria-hidden="true">
            {Array.from({ length: 24 }, (_, hour) => (
              <span key={hour} style={{ gridRow: `${hour * 2 + 1} / span 2` }}>{`${hour.toString().padStart(2, "0")}:00`}</span>
            ))}
          </div>
          {scheduleDays.map((day, dayIndex) => (
            <div className="schedule-day-column" key={day}>
              {Array.from({ length: scheduleSlotCount }, (_, slot) => {
                const key = scheduleSlotKey(dayIndex, slot);
                const selected = selectedSlots.has(key);
                const previousSelected = selectedSlots.has(scheduleSlotKey(dayIndex, slot - 1));
                const nextSelected = selectedSlots.has(scheduleSlotKey(dayIndex, slot + 1));
                const className = [
                  "schedule-cell",
                  selected ? "selected" : "",
                  selected && !previousSelected ? "selected-start" : "",
                  selected && !nextSelected ? "selected-end" : ""
                ].filter(Boolean).join(" ");
                return (
                  <button
                    aria-label={`${scheduleDayNames[dayIndex]} ${formatSlotLabel(slot)} ${selected ? "allowed" : "blocked"}`}
                    className={className}
                    data-day={dayIndex}
                    data-schedule-cell="true"
                    data-slot={slot}
                    key={key}
                    tabIndex={cursor.day === dayIndex && cursor.slot === slot ? 0 : -1}
                    onFocus={() => setCursor({ day: dayIndex, slot })}
                    onKeyDown={(event) => move(event, dayIndex, slot)}
                    onContextMenu={(event) => onMenu(dayIndex, slot, event)}
                    onPointerDown={(event) => start(dayIndex, slot, event)}
                    onClick={(event) => {
                      if (!event.ctrlKey && (event.detail === 0 || !painted.current)) onToggle(key);
                    }}
                    type="button"
                  />
                );
              })}
            </div>
          ))}
        </div>
      </div>
    </>
  );
}
