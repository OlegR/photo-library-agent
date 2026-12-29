# Third-Party Notices & License Compatibility

`photo-library-agent` source code is licensed under the MIT License (`LICENSE`).
When installing runtime Python wheels or invoking optional external system binaries, the following upstream notices and redistribution terms apply:

1. **`timezonefinder-data`** (`ODbL v1.0`)
   - Timezone polygon database derived from OpenStreetMap data is distributed under the Open Database License (ODbL v1.0). Attribution belongs to OpenStreetMap contributors and `timezonefinder` / `timezonefinder-data`.
2. **`pillow-heif`** (`BSD-3-Clause` Python wrapper; binary wheels bundle `libheif` LGPLv3, `libde265` LGPLv3, and `x265` GPLv2)
   - Source integration is BSD-3-Clause (`GPLv2`-compatible with `MIT` source). If redistributing binary bundles containing prebuilt `pillow-heif` wheels, ensure compliance with upstream `GPLv2` (`x265`) / `LGPLv3` (`libheif`, `libde265`) terms or build without `x265`.
3. **`rawpy`** (`MIT` Python wrapper; binary wheels bundle `LibRaw` `LGPL-2.1` or `CDDL-1.0`)
   - Respect `LibRaw` `LGPL-2.1` / `CDDL-1.0` terms if redistributing binary wheels.
4. **Other Direct Python Dependencies**
   - `defusedxml` (`PSFL`), `pillow` (`MIT-CMU`), `numpy` (`BSD-3-Clause` / `0BSD` / `MIT` / `Zlib` / `CC0-1.0`), `pydantic` (`MIT`), `rich` (`MIT`), `typer` (`MIT`), `timezonefinder` (`MIT`).
5. **External CLI Tools (Invoked via `subprocess` only, not bundled in source):**
   - `ExifTool` (`>= 13.68` recommended, Artistic License 2.0 / GPL)
   - `FFmpeg` / `FFprobe` (LGPLv2.1+ or GPLv2+/GPLv3+ depending on Homebrew/distro build)
   - `Ollama` (`MIT`) and optional default local model `gemma3:4b` (subject to **Gemma Terms of Use**, pulled locally by user).
