import { PageButtons } from "../../ui/primitives";
type Pagination = { total: number; loading: boolean; next_cursor: string | null; canPrevious: boolean; next: () => void; previous: () => void; error: string };
export function DirectoryPagination({ page }: { page: Pagination }) {
  return <div className="directory-pagination" aria-label="Directory pages">
    <span aria-live="polite">{page.loading ? "Loading directory…" : `${page.total} results`}</span>
    <PageButtons context="directory" className="secondary-button" loading={page.loading}
      previous={page.canPrevious ? page.previous : undefined} next={page.next_cursor ? page.next : undefined} />
    {page.error ? <span className="auth-error" role="alert">{page.error}</span> : null}
  </div>;
}
