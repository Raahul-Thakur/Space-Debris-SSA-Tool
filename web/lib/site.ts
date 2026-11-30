/**
 * The site's public address, for anything that must be absolute: social
 * preview images, the sitemap, robots.txt. Baked in at build time like every
 * NEXT_PUBLIC_ value, so a change of domain needs a rebuild.
 */
//
// The default is the Cloudflare Pages address, the site's main one. The same
// code also builds on Vercel; defaulting there to the Pages address too keeps
// one canonical address in previews, the sitemap and search results, rather
// than two copies of every page competing. (The old default,
// astra-ssa.vercel.app, was never this site's address at all.)
export const SITE_URL = (
  process.env.NEXT_PUBLIC_SITE_URL || "https://space-debris-ssa-tool.pages.dev"
).replace(/\/+$/, "");
