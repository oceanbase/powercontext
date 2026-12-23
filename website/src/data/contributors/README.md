# Contributor records

This directory contains a reviewed snapshot of public oceanbase/powercontext activity with issue and PR activity refreshed on December 14, 2026 and Git commits through the v1.6.3 preparation baseline `4f1b1df7ae33374ef73a9934f2772f5f16cc97f1`. It includes issue reporters, PR authors, Git authors and co-authors. A shared commit can appear in more than one profile. An authored PR does not imply that it merged. Automated dependency-update accounts and AI assistant co-author trailers are not added as personal profiles.

## Weekly refresh

Production builds run `PC_REFRESH_CONTRIBUTORS=1 make docs-build` from the repository root.
The refresh reads public issues and pull requests after #3274, including closed ones,
and commits on master since the snapshot. The workflow token also lets GitHub resolve
linked co-authors. Without a token, local previews include only primary commit authors.
Unlinked signatures need manual review. GitHub account IDs identify people across
records, and shared commits are stored once. Existing cards retain their numbers,
roles, illustrations and featured work. New accounts get cards in first-activity
order with a bilingual label based on the first record.

Every refresh starts from the reviewed files and writes only to
`website/.generated/contributors/`. A missed week requires no catch-up job.
A failed API request stops publication. Normal development builds use only the
reviewed files. When advancing the reviewed baseline, update both cutoffs in
`website/scripts/contributor-activity.ts` after checking the full interval.

## Reviewed cards

Each row in records.jsonl identifies a GitHub issue, pull request or commit. Each row in people.jsonl references its records and one representative contribution supporting its bilingual nickname. Keep serial numbers stable when adding records or resolving aliases. Preserve unlinked Git signatures until an account association can be verified. These entries use an initial instead of another person's avatar.

For an update, verify authorship, titles and dates against the linked GitHub records. Update both nickname translations and the corresponding illustration when changing a representative contribution. Record the verified numeric GitHub user ID in avatarId. The build fetches its thumbnail from GitHub, caches it locally and generates same-origin assets for the page and PNG export. The build renders the personalized illustrations using the pinned Lucide dependency and the drawing parameters in each record. Run the website tests and build to check the snapshot and regenerate share images. The public profile includes the full recorded history. The card back shows up to four highlights.

The seal on each card is engraved from the contributor's first recorded commit hash, so it needs no data of its own. A contributor without a commit is seeded by their first issue or pull request. When profiles share a first record, each keeps it as the origin of their seal and all but the lowest card number mix their login into the seed, so every seal stays unique. Changing a contributor's earliest record changes their seal.

Each person's role is `PMC`, `Maintainer`, `Active Committer`, or `Contributor`. Use the PMC and Maintainer rosters in the repository's `GOVERNANCE.md` and the module-owner column in `MAINTAINERS.md`. When appointments overlap, display one label in this order: PMC, Maintainer, Active Committer. Everyone else is a Contributor; repository write access, contribution counts and community fallback duties do not establish an appointment. Update this snapshot alongside roster changes; the website tests check it against those authoritative records.

The card, directory, profile and generated share images read the same role field. All appointed roles receive a badge, and Contributors retain the ordinary presentation. The card sets appointed roles in muted gold instead of silver.
