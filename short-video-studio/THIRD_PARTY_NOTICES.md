# Third-Party Notices and License Attributions

This package includes selected **MIT-licensed** code and metadata derived from third-party open-source software, strictly respecting each upstream license boundary.

---

## 1. Lemo-Opuscar (MIT-Licensed Code & Style Metadata Subset)

- **Upstream Project**: Lemo-Opuscar by Lemomo (LemoLab)
- **Source Repository**: https://github.com/lemomo-ai/lemo-opuscar
- **License**: MIT License (full text in [LICENSES/MIT-LemoLab.txt](LICENSES/MIT-LemoLab.txt))
- **Copyright Notice**:
  - `Copyright (c) 2026 SecondFirst Pty Ltd, trading as LemoLab`
  - `Copyright (c) 2026 EianLu` — contributed style metadata `styles/memphis-diorama/style.json` (*Memphis Diorama by EianLu, in Lemo-Opuscar by Lemomo (LemoLab)*, https://x.com/EianLu)
  - `Copyright (c) 2026 2nd1st` — contributed style metadata `styles/crayon-world/style.json` (*Crayon World 3D by 2nd1st, in Lemo-Opuscar by Lemomo (LemoLab)*, https://github.com/2nd1st)

### Vendored MIT Files in `short-video-studio/`

| Local Path | Upstream Source | License | Notes |
|---|---|---|---|
| `LICENSES/MIT-LemoLab.txt` | `LICENSES/MIT.txt` | MIT | Full MIT license text and copyright notices |
| `assets/opuscar_vendor/lib.js` | `core/lib.js` | MIT | Deterministic easing, RNG, monotone cubic spline (`Fritsch–Carlson`) |
| `assets/opuscar_vendor/crt.js` | `core/post/crt.js` | MIT | WebGL2 videotape & CRT phosphor post-processing shader |
| `assets/opuscar_vendor/readcheck.mjs` | `core/render/readcheck.mjs` | MIT | Reading-time gate reference implementation (runtime integrated in `scripts/capture_html_video.mjs`) |
| `assets/opuscar_vendor/three_post.js` | `core/three/post.js` | MIT | Optional Tier-2 Three.js post-processing pipeline (DoF, GTAO, bloom, vignette) |
| `scripts/opuscar_audio/pluck.py` | `core/audio/pluck.py` | MIT | Extended Karplus-Strong waveguide & modal physical instrument synthesis (adapted with pure-NumPy fallback when `numba` is unavailable) |
| `scripts/opuscar_audio/sfx.py` | `core/audio/sfx.py` | MIT | Procedural Foley and DSP audio utility primitives |
| `assets/opuscar_catalog/styles_index.json` | `styles/*/style.json` (99 styles) | MIT | Offline metadata index derived solely from MIT `style.json` files (including `memphis-diorama` by EianLu and `crayon-world` by 2nd1st); third-party character/trademark strings redacted; zero Markdown documentation extracted |

---

## 2. Strictly Excluded Upstream Materials & BYOL Policy

In accordance with upstream `LICENSE` and `REUSE.toml`, the following upstream materials are **NOT** copied into, bundled with, or redistributed by this repository or its release packages:

1. **Upstream Markdown Documentation (`CC BY-NC 4.0`)**: No `*.md` files (`DIRECTOR.md`, `TECHNIQUE.md`, `STYLE.md`, `DEMO.md`, `MY-STYLES.md`, `README*.md`, `INSTRUMENTS.md`) are included or paraphrased verbatim.
2. **Image-Generation Prompts (`CC BY-NC 4.0`)**: No `styles/*/demo/prompts/**` or prompt template files are included.
3. **Demo Films, Posters, Stills & Subtitles (`CC BY 4.0` / mixed third-party terms)**: No demo media, posters, or `.srt` files are included.
4. **Excluded Characters & Third-Party Trademarks**: No `Clawd` assets or drawing code (`LicenseRef-Clawd`), and no third-party product interfaces, names, or logos (`LicenseRef-ThirdPartyMarks`) are included.
5. **Third-Party Media & Tooling Dependencies**: No upstream OFL font subsets, CC0 3D models/textures, third-party TTS outputs, or optional sample libraries are redistributed here.

### Bring Your Own Library (BYOL) Local Bridge

Upstream Lemo-Opuscar licenses its Markdown guides under **CC BY-NC 4.0** (https://creativecommons.org/licenses/by-nc/4.0/) together with its **ADDITIONAL PERMISSION FOR THE DOCS**, which allows individual users who independently obtain Lemo-Opuscar to read and follow those docs locally when producing their own films (including commercial and client films).

- `scripts/opuscar_bridge.py` provides an optional local BYOL discovery bridge that checks `$LEMO_OPUSCAR_HOME` (falling back to `~/lemo-opuscar`) and `$LEMO_MY_STYLES_DIR` (falling back to `~/lemo-my-styles`) at runtime without ever copying upstream docs into this package.
- When no local BYOL directory is installed, all 99 catalog entries remain usable offline by mapping cleanly to the 6 built-in clean-room WebGL2 material compositors in `assets/opuscar_runtime/`.

---

## 3. Deliverable & End-Card Credit Policy

- Rendered films, subtitles, titles, and end cards produced by `short-video-studio` belong to the creator and must **not** insert upstream brand attributions as video end-card credits.
- If a user separately installs optional Tier-2 sampled instrument libraries (`check_and_setup.py --install-sampler`), any CC BY or third-party sample `CREDITS` required by those external sample packs remain the responsibility of the user per the sample pack's own license.
