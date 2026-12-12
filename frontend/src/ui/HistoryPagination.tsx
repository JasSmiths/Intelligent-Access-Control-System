import { ChevronLeft, ChevronRight } from "lucide-react";
import type { useHistoryPage } from "../lib/useHistoryPage";
import { HISTORY_PAGE_SIZE } from "../api/history";

export function HistoryPagination({ page, label, unit = "records" }: {
  page: ReturnType<typeof useHistoryPage>;
  label: string;
  unit?: string;
}) {
  if (!page.nextCursor && !page.index) return null;
  const offset = page.index * HISTORY_PAGE_SIZE;
  return <div className="history-pagination" aria-label={`${label} pagination`}>
    <span>{page.items.length ? `${offset + 1}–${offset + page.items.length}` : "0"} {unit} on this page{page.nextCursor ? " · more available" : ""}</span>
    <div className="history-pagination-controls">
      <button type="button" className="icon-button history-page-button" aria-label="Previous page" disabled={!page.index || page.loading} onClick={page.previous}><ChevronLeft size={17} /></button>
      <span>Page {page.index + 1}</span>
      <button type="button" className="icon-button history-page-button" aria-label="Next page" disabled={!page.nextCursor || page.loading} onClick={page.next}><ChevronRight size={17} /></button>
    </div>
  </div>;
}
