/**
 * Why a suggested reply deserves a second look (from the server, domain/drafts.py): a draft
 * written after reading customer text can be steered by it, e.g. into "pay into this account".
 */
export function DraftWarnings({ warnings }: { warnings: string[] }) {
  if (warnings.length === 0) return null;
  return (
    <p className="draft-warn" role="note">
      ⚠ Check this draft: it {warnings.join(", ")}. Make sure that's really
      yours before sending.
    </p>
  );
}
