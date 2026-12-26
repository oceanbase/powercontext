# PowerContext website

The bilingual PowerContext website, built with Next.js and Fumadocs.

## Local development

Requires Node.js 22, pnpm 11, and uv.

```bash
cd website
pnpm install
pnpm dev
```

## Design

The site uses Sunbeam from [`@astrafoundry/design`](https://www.npmjs.com/package/@astrafoundry/design):
its tokens, Tailwind theme, flat and raised materials, base styles and components such as
`Button`, `Segmented` and `SiteFooterShell`. `src/app/sunbeam.css` imports the package and
holds only PowerContext's changes, chiefly PowerContext blue in the single-accent slot.
Fumadocs chrome is mapped onto the same tokens in `src/app/chrome.css`. Every page shares one
top bar and `src/components/site-footer.tsx`; the docs, HTTP API and Python API sections sit
under that bar through `src/components/docs-shell.tsx`. Blog and changelog pages share
`src/components/editorial.tsx`; diagrams in posts are static HTML drawn with the figure kit in
`src/components/figures.module.css` (see the `blog-figures` skill). Components use semantic
tokens only, so light and dark differ in the token layer alone.

The three Latin font families are bundled under [`src/app/fonts/`](src/app/fonts/README.md)
and loaded with `next/font/local`. Font compilation needs no network access. The font
directory records their pinned upstream sources, checksums, conversion procedure and licenses.

## Validation

Run from `website/`:

```bash
pnpm lint
pnpm test
pnpm build
```

`pnpm test` includes an actual Next.js build of the site's font configuration with HTTP
requests disabled, then checks that the static export contains the referenced font files.

Static output is written to `website/out/`.

Run the homepage browser regressions from the repository root against that
production export:

```bash
uv run --frozen --group website-tests playwright install chromium
POWERCONTEXT_TEST_HOMEPAGE_BROWSER=1 uv run --frozen --group website-tests pytest tests/e2e/test_homepage_browser.py -q
```

The website CI job builds the site, installs Chromium, and runs these tests in the
same job. Required browser checks fail if Playwright or the export is missing.
Each test saves a trace and screenshot in its pytest temporary directory; CI
retains them if a browser check fails. `POWERCONTEXT_WEBSITE_URL` can point the
tests at an existing preview.

## Content sources

- Bilingual content: `docs/en/` and `docs/zh/`.
- API references: generated from `openapi/powercontext.yaml` and `src/powercontext/`.
- Edit source files. Do not edit generated files in `website/.generated/` or `website/out/`.

## Deployment

The `Deploy website` workflow publishes the full site from `master` every Monday at
01:17 UTC and can also run manually. Both this workflow and release deployments
use `PC_REFRESH_CONTRIBUTORS=1 make docs-build` to refresh the reviewed contributor
snapshot with GitHub activity in `.generated/` before publishing
[powercontext.oceanbase.io](https://powercontext.oceanbase.io/).
