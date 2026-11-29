/**
 * The one address people are told to write to: in the site footer and in the
 * terms, privacy and refund pages. Kept in one place so a change cannot leave
 * an old address on a page nobody remembered to update.
 *
 * Set as NEXT_PUBLIC_CONTACT_EMAIL on each host rather than written here, so
 * the address is not published with the code. Read at build time like every
 * NEXT_PUBLIC_ value. Until it is set the pages point to the project's issue
 * tracker, so a build never ships a page with no way to reach anyone.
 */
export const CONTACT_EMAIL = process.env.NEXT_PUBLIC_CONTACT_EMAIL?.trim() || null;

const ISSUES_URL = "https://github.com/Raahul-Thakur/Space-Debris-SSA-Tool/issues";

/** Where a contact link points: the email address, or the issue tracker. */
export const CONTACT_HREF = CONTACT_EMAIL ? `mailto:${CONTACT_EMAIL}` : ISSUES_URL;

/** What a contact link says. */
export const CONTACT_LABEL = CONTACT_EMAIL ?? "the project's GitHub issues";
