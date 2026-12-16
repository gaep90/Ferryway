# Ferryway · Brand kit

Open [the overview sheet](anteprima.png) to see the mark, the setup illustrations and the six features. The SVG files are the editable sources. The PNG exports sit next to their originals, except the app icons, whose sources are in `icons/masters/`.

Where the files are used in the repository, and what must be uploaded by hand on GitHub, is described in [CONTRIBUTING.md](../CONTRIBUTING.md#branding).

## Which file to use

| Destination | File or folder | Size |
| --- | --- | --- |
| Symbol with clear space | `logo/symbol-*.svg` | 512 × 512 |
| Symbol for small spaces | `logo/compact-*.svg` | 128 × 128 |
| Wordmark only | `logo/wordmark-*` | 1200 × 320 |
| Horizontal lock-up | `logo/horizontal-*` | 1200 × 372 |
| Header lock-up (tight crop; not used in the app) | `logo/header-*.svg` | 152 × 32, for 28–32 px height |
| Vertical lock-up | `logo/vertical-*` | 800 × 800 |
| Adaptive favicon and fallback | `icons/favicon.svg`, `icons/favicon.ico` | 16 px in SVG, 16 / 32 / 48 px in ICO |
| Favicon proof sheet | `icons/favicon-proof.png` | ICO sizes at 8× and 1×, light and dark |
| iOS | `icons/apple-touch-icon.png` | 180 × 180, opaque |
| Web app install | `icons/icon-192.png`, `icons/icon-512.png` | 192 and 512 px |
| Web app mask | `icons/icon-maskable-512.png` | 512 × 512, full background |
| Repository README | `github/readme-light.*`, `github/readme-dark.*` | 1280 × 320 |
| GitHub social preview | `github/social-preview.png` | 1280 × 640 |
| GitHub avatar | `github/avatar.png` | 500 × 500 |
| Main illustration of the website | `web/hero-*.svg`, `web/hero-*.png` | 2400 × 1400 |
| Feature cards | `web/features/` | 6 subjects in SVG, 500 × 500 |
| Open Graph | `web/open-graph.png` | 1200 × 630 |

For colours, `-light` marks a file to use on a light background and `-dark` on a dark background. For one-colour print, `-mono-dark` means dark ink and `-mono-light` white ink. The logos have a transparent background.

The README banner holds the tagline in the band under the mark, between x = 75–670 and y = 215–280. In the hero, the title can take the rectangle between x = 120–940 and y = 250–840, in pixels on the original artboard. The English sentence of the two social previews is already converted to paths.

## Construction and minimum sizes

The wheelhouse and the stack of three containers share the longitudinal axis of the deck. The two lower containers sit side by side and the third is centred on top. The asymmetric profile keeps the cargo and the wheelhouse distinguishable in the three-quarter view. Pairs of parallel edges follow 30° and 150° slopes. The wordmark is optically centred, taking into account the descenders of the two "y".

Leave on every side a clear space of at least a quarter of the visible height of the symbol. The margin is already included in the logo artboards. Icons with a constrained display area have their own framing.

| Use | Recommended on-screen minimum |
| --- | --- |
| Horizontal lock-up | 176 px wide |
| Header lock-up | 28 px high |
| Vertical lock-up | 128 px wide |
| Wordmark alone | 96 px wide |
| Full symbol | 64 px artboard |
| Compact symbol | 32 px artboard |
| Favicon | 16 px |

The compact variant drops the ribs. At 16 px the silhouette prevails over the details of the cargo. The SVG favicon adapts to the system theme in browsers that support the `prefers-color-scheme` rule. The ICO uses the blue for light backgrounds. Its 16 px image is redrawn by hand (source `icons/masters/favicon-16.svg`) rather than scaled down; the 32 and 48 px images are unchanged. `icons/favicon-proof.png` compares the original and revised 16 px with the 32 and 48 px images, enlarged 8× and at actual size, on light and dark backgrounds.

The header lock-up is the symbol and the wordmark cropped tight to the artwork, without the clear space of the other logo artboards, for bars 28–32 px high. The app header keeps the compact symbol next to the wordmark (owner choice, 16 Dec). Its `-mono-*` variants follow the same naming as the other logos.

## App illustrations

The files in `app/` are SVG without text, each in a light and a dark variant.

| Stage | Base name | Artboard |
| --- | --- | --- |
| Welcome | `setup-welcome` | 800 × 480 |
| Saving the master key | `setup-master-key` | 800 × 480 |
| Setup complete | `setup-complete` | 800 × 480 |
| Sign-in panel | `login` | 800 × 1040 |

The six illustrations in `web/features/` cover consistent backups, encrypted append-only storage, restore, migration, integrity checks and monitoring with alerts.

## Colours and typefaces

| Element | Light theme | Dark theme |
| --- | --- | --- |
| Deck and roofs | `#0B5CAD` | `#5AA6EE` |
| Hull and walls | `#08427D` | `#B9D9F8` |
| Wordmark | `#0E1A2B` | `#E5ECF5` |
| Reference background | `#FFFFFF` | `#0A111D` |

The main blue has a contrast of 6.67:1 on white and 7.31:1 on the dark background in the respective variant. Coral stays reserved for interface highlights. The illustrations use tonal shades of blue and grey.

The wordmark is set in Space Grotesk Bold. The sentence of the previews is in Space Grotesk Regular. All letters are paths and the files work without installing fonts. The [SIL Open Font License 1.1](licenses/Space-Grotesk-OFL.txt) accompanies the typeface. The graphics are original and include no third-party logos.

## Additional material

- `extra/app/` holds the empty states, the search without results, the errors, the access denied screens and the restore and migration headers, in both themes.
- `extra/distribution/` contains the avatars for the image registry and Telegram, plus the icon for webhooks, at 512, 640 and 256 px respectively.

The kit contains graphic resources only. The integration, the documentation diagrams and the app screenshots are kept separate.
