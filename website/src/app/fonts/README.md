# Website fonts

These are complete normal-style variable fonts from
[`google/fonts` at `38f49ace70adb7c6cfa5953562eba3fd59a01cb7`](https://github.com/google/fonts/tree/38f49ace70adb7c6cfa5953562eba3fd59a01cb7).
They are served locally so website builds do not fetch fonts. No glyphs, languages,
variation axes, named instances, or font naming records were removed or changed.
The conversion does not subset or instantiate the fonts.

`../fonts.ts` retains the existing CSS variables and declared weights. `fallbacks.css`
preserves the fallback metrics previously emitted by Next.js 16.4.1's Google font
loader. Calculating new fallback metrics from Fraunces' default weight of 900 would
enlarge its fallback even when the page uses weight 400. Review these metrics when
updating font versions.

| Family | Immutable source | Local WOFF2 | TTF bytes | WOFF2 bytes |
| --- | --- | --- | ---: | ---: |
| Fraunces | [TTF](https://github.com/google/fonts/blob/38f49ace70adb7c6cfa5953562eba3fd59a01cb7/ofl/fraunces/Fraunces%5BSOFT%2CWONK%2Copsz%2Cwght%5D.ttf) | [fraunces.woff2](fraunces/fraunces.woff2) | 360440 | 198788 |
| IBM Plex Sans | [TTF](https://github.com/google/fonts/blob/38f49ace70adb7c6cfa5953562eba3fd59a01cb7/ofl/ibmplexsans/IBMPlexSans%5Bwdth%2Cwght%5D.ttf) | [ibm-plex-sans.woff2](ibm-plex-sans/ibm-plex-sans.woff2) | 537244 | 236616 |
| JetBrains Mono | [TTF](https://github.com/google/fonts/blob/38f49ace70adb7c6cfa5953562eba3fd59a01cb7/ofl/jetbrainsmono/JetBrainsMono%5Bwght%5D.ttf) | [jetbrains-mono.woff2](jetbrains-mono/jetbrains-mono.woff2) | 187208 | 78656 |

The three WOFF2 files total 514060 bytes and are preloaded. This preserves complete
character coverage and adds about 322 KB to the former Latin-subset preload of
192304 bytes. Their source variation ranges and defaults are preserved:

| Family | Axis | Minimum | Default | Maximum |
| --- | --- | ---: | ---: | ---: |
| Fraunces | `opsz` | 9 | 9 | 144 |
| Fraunces | `wght` | 100 | 900 | 900 |
| Fraunces | `SOFT` | 0 | 0 | 100 |
| Fraunces | `WONK` | 0 | 1 | 1 |
| IBM Plex Sans | `wght` | 100 | 400 | 700 |
| IBM Plex Sans | `wdth` | 75 | 100 | 100 |
| JetBrains Mono | `wght` | 100 | 400 | 800 |

## Conversion and verification

Conversion uses FontTools 4.69.1 and Brotli 1.2.1. For each downloaded source TTF,
run the following command, substituting its source and destination paths:

```sh
uv run --no-project --with fonttools==4.69.1 --with brotli==1.2.1 python - source.ttf output.woff2 <<'PY'
import sys
from fontTools.ttLib import woff2

woff2.compress(sys.argv[1], sys.argv[2], transform_tables=set())
PY
```

`woff2.compress` opens the TTF with `recalcBBoxes=False` and
`recalcTimestamp=False`. The empty transform set disables glyph, location, and
metrics table transformations. FontTools performs the WOFF2 container conversion:
it updates `head.checkSumAdjustment`, sets bit 11 of `head.flags` to mark a
lossless conversion, and removes the empty eight-byte `DSIG` tables from Fraunces
and JetBrains Mono. Those tables contain zero signatures; IBM Plex Sans has no
`DSIG` table.

Verification compared every decompressed SFNT table with its source bytes. All
tables match byte for byte after accounting only for the `head` fields and empty
`DSIG` removal above, including all glyphs, mappings, metrics, names, variation
data, and timestamps. Fraunces retains 698 glyphs and 624 mapped code points;
IBM Plex Sans retains 1025 glyphs and 891 mapped code points; JetBrains Mono
retains 1179 glyphs and 976 mapped code points.

### SHA-256

| Family | File | SHA-256 |
| --- | --- | --- |
| Fraunces | Source TTF | `177ff6c0f14e5550a3c624247cd1189611d4eb65d000b14944c63d967958abbb` |
| Fraunces | Local WOFF2 | `0b50f9cb68316dd386713b7be9c90deea56c5621307db877ae64a455452994fd` |
| IBM Plex Sans | Source TTF | `3b031aa4216174205bd8471f88a49b91f093169e9e87bd5262242bc5967fe2e3` |
| IBM Plex Sans | Local WOFF2 | `e291b60bbb1859d657bb5ce619ac7bb72f66b65eaad569ca1248ce668f04361c` |
| JetBrains Mono | Source TTF | `48715a42ec242c21e9f02692891e147d022299a52e48d5e413e1a942193ffeda` |
| JetBrains Mono | Local WOFF2 | `7acb7f8cb869509e3f8ba737c9ea1126c911c76ecf552c3c2ef9934ab0823c8e` |

## Licenses and updates

All three fonts use the SIL Open Font License 1.1. Their copyright notices and
license texts come from the same pinned commit, with their wording preserved.
Line endings use LF and trailing whitespace is removed:

- Fraunces: [local license](fraunces/LICENSE), [upstream OFL.txt](https://github.com/google/fonts/blob/38f49ace70adb7c6cfa5953562eba3fd59a01cb7/ofl/fraunces/OFL.txt).
- IBM Plex Sans: [local license](ibm-plex-sans/LICENSE), [upstream OFL.txt](https://github.com/google/fonts/blob/38f49ace70adb7c6cfa5953562eba3fd59a01cb7/ofl/ibmplexsans/OFL.txt). Preserve the reserved font name and original naming records.
- JetBrains Mono: [local license](jetbrains-mono/LICENSE), [upstream OFL.txt](https://github.com/google/fonts/blob/38f49ace70adb7c6cfa5953562eba3fd59a01cb7/ofl/jetbrainsmono/OFL.txt).

To update, choose an immutable upstream commit and download each complete normal
variable TTF and its accompanying `OFL.txt`. Re-run the pinned conversion without
subsetting, instantiation, renaming, or axis changes. Verify the decompressed
tables against the source, review any differences beyond the container changes
listed above, and update the assets, licenses, source links, sizes, axes, and
hashes together. Run the website checks and visually inspect the affected pages.
