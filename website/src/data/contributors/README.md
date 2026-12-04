# Contributor records

This directory contains a reviewed snapshot of public oceanbase/powercontext activity through December 2, 2026. It includes issue reporters, PR authors, Git authors and co-authors. A shared commit can appear in more than one profile. An authored PR does not imply that it merged.

Each row in records.jsonl identifies a GitHub issue, pull request or commit. Each row in people.jsonl references its records and one representative contribution supporting its bilingual nickname. Keep serial numbers stable when adding records or resolving aliases. Preserve unlinked Git signatures until an account association can be verified. These entries use an initial instead of another person's avatar.

For an update, verify authorship, titles and dates against the linked GitHub records. Update both nickname translations and the corresponding illustration when changing a representative contribution. Record the verified numeric GitHub user ID in avatarId. The build fetches its thumbnail from GitHub, caches it locally and generates same-origin assets for the page and PNG export. The build renders the personalized illustrations using the pinned Lucide dependency and the drawing parameters in each record. Run the website tests and build to check the snapshot and regenerate share images. The public profile includes the full recorded history. The card back shows up to four highlights.

The seal on each card is engraved from the contributor's first recorded commit hash, so it needs no data of its own. A contributor without a commit is seeded by their first issue or pull request. When profiles share a first record, each keeps it as the origin of their seal and all but the lowest card number mix their login into the seed, so every seal stays unique. Changing a contributor's earliest record changes their seal.

Each person's role is either `Maintainer` or `Contributor`. A Maintainer has write access to the repository or a seat in its governance; everyone else is a Contributor. The card, the directory and the profile all read this one field, and the card sets a Maintainer's label in a muted gold instead of silver.
