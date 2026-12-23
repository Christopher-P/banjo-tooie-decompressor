# Banjo-Tooie extractor

`bt_extract.py` takes a Banjo-Tooie (USA) ROM and writes out every asset and code block, decompressed.
`bt_rebuild.py` packs an extracted (and edited) folder back into a working z64.

```
python3 -m pip install -r requirements.txt
python3 bt_extract.py path/to/banjo_tooie_us.z64 extracted
```

A full run takes about 40 seconds on 4 cores. Options: `--no-disasm` skips the MIPS disassembly; `--jobs N` sets how many CPU cores to use;
`--setups-only` writes just `assets_raw/` and `setups/` (about 3 seconds).
The ROM can be .z64, .v64 or .n64; it is byte-swapped automatically. Offsets are for the USA ROM
(SHA-1 af1a89e12b638b8d82cc4c085c8e01d4cba03fb3); the script warns if yours is different.

## What it produces

| Folder | Contents |
|---|---|
| `assets_raw/` | all 10,333 asset-table entries, decompressed, by type, plus `asset_table.json` |
| `setups/bin/` | each of the 235 map setup files, decrypted and decompressed (`<map id>_<map name>.bin`) |
| `setups/json/` | the same files decoded: every object with type, position, rotation or id, scale, radius, links, raw bits and offsets |
| `setups/index.json` | every map with its object, static prop, camera and light counts |
| `images/models/` | textures embedded in models (PNG) |
| `images/model_external/` | shared textures that models point to (PNG) |
| `images/sprites/<uid>/` | every sprite frame (PNG) |
| `images/fonts/` | font glyphs and one sheet per font (PNG) |
| `audio/samples/` | every sound-bank wave as 16-bit WAV, with loop points |
| `audio/soundbank.json` | instruments, key maps, envelopes, and which WAV each sound uses |
| `audio/music_midi/` | the 145 music sequences as Standard MIDI Files |
| `code/bin/` | boot, core1, core2 and 851 overlays, decompressed and de-obfuscated |
| `code/asm/` | MIPS disassembly of each segment (needs spimdisasm) |
| `code/overlays.json` | overlay names, section sizes, entry points, relocations |
| `INDEX.md`, `index.json` | counts and anything that could not be converted |

## How it works

- **Asset table** (ROM 0x5180): 13,927 slots; each entry is raw deflate behind a 2-byte size, except
  uncompressed types. Every entry is inflated and saved.
- **Textures**: model texture lists (CI4, CI8, RGBA16, RGBA32, IA8, stacked animation frames), shared
  textures, sprites laid out from their F3DEX2 display lists, and IA8 fonts are decoded to PNG.
- **Sound**: the single sound bank (ctl at 0x1A14580, tbl at 0x1A46560) is VADPCM; each wave is decoded with
  its own codebook at the bank's 22,050 Hz rate.
- **Music**: each sequence is a small header (division, track count, track offsets) followed by libultra
  compressed-MIDI tracks (notes carry durations, 0xFE back-references). These are expanded into
  Type 1 MIDI files; loop points become "loopStart"/"loopEnd" markers.
- **Code**: core1 and core2 are inflated; the overlays are inflated, their CRC and relocation XOR obfuscation
  is undone, and they are relocated to 0x80800000. The output matches the Mr-Wiseguy/banjo-tooie
  decompilation's own decompressor byte for byte.

## Map setups (`bt_setup.py`)

Each map's setup is asset slot `0x955 + map id` (type 0x1A; these were listed as "encrypted text" before).

- **Encryption**: the stored bytes are XORed with a 14-byte key, then they are a normal Rare zip. The key is the
  CIC-NUS-6105 lockout chip's answer to a challenge made from the map id (`gl/dbDll.c`), so `bt_setup.py`
  computes it with the known 6105 algorithm.
- **Layout**: a byte-tagged stream (`gs/maker.c`, `gs/worldDll.c`): camera nodes (tag 6), lights (4), a flat object
  list (7) or a cube grid of object lists (1), empty markers (2, 3, 5).
- **Objects** are 0x14-byte records: position (s16 x, y, z), type id, category (6 = actor; 7, 9 and 12 = trigger
  volumes; 11 = spline node; others kept as `marker_N`), radius, `rotation_or_id` (yaw in degrees, or the
  collectible's number for Jiggy, Jinjo, Cheato page and similar spawners), scale (percent), node and next-node ids,
  and the remaining bits, raw. **Static props** are 0x0C-byte sprite or model placements.
- Every object keeps its `offset` in the `.bin` and its `raw` bytes. `bt_setup.build_setup()` turns a parsed (or
  edited) JSON back into the binary; on this ROM it rebuilds all 235 files byte for byte. The game files each object
  into a cube by its position when the map loads, so moving an object only needs a new position.

Totals on the USA ROM: 235 maps, 16,000 objects (7,093 actors), 159 static props, 4,048 camera nodes, 1,709 lights.
Object type and map names come from the decompilation's `props.h` and `maps.h` (`bt_names.py`).

## Rebuilding a ROM (`bt_rebuild.py`)

`bt_rebuild.py` puts an extracted folder back into a working z64, using the base ROM for everything it doesn't rebuild.

```
python3 bt_extract.py path/to/banjo_tooie_us.z64 extracted --no-disasm
# edit extracted/setups/json/<map>.json (move an object, change a type id, ...)
python3 bt_rebuild.py path/to/banjo_tooie_us.z64 extracted rebuilt.z64 --report report.json
```

It reads back, in this order of preference:

| What | From |
|---|---|
| map setups | `setups/json/<map>.json`, else `setups/bin/<map>.bin` (JSON wins when both exist) |
| other assets | `assets_raw/<type>/<uid>.bin` |
| code | `code/bin/boot.bin`, `core1_text.bin`, `core1_data.bin`, `core2_text.bin`, `core2_data.bin`, `code/bin/overlays/*.bin` |

PNG, WAV and MIDI files are one-way conversions and are not read back; the sound bank, ROM header and IPL3 come from the base ROM.

- Anything identical to the base ROM keeps the base ROM's stored bytes, so a rebuild of an untouched extraction gives
  back the original ROM byte for byte (SHA-1 af1a89e1…). The run takes about 2 seconds.
- Changed files are compressed again as a Rare zip (u16 size/16, raw deflate with zlib level 9, memory level 9, which
  reproduces Rare's own stream for 92% of the assets), padded to 8 bytes with 0xAA, and setups are XORed with their map
  key again. The asset table offsets are rewritten and the header checksum (CIC-NUS-6105, 0x1000–0x101000) is fixed.
- Changed overlays are un-relocated, their relocation XOR and header CRC obfuscation is put back, and the overlay table
  is rewritten; they may grow into the ~110 KB of free space at the end of the ROM. core1 and core2 must still fit their
  original ROM ranges, and overlay section sizes can't change yet.
- **Space**: the asset area ends where the sound bank starts (0x1A14580), with 12 bytes to spare. When edited assets need
  more, unchanged assets whose zlib stream is smaller than Rare's are recompressed to free up to about 2 KB. Moving
  objects in a setup normally changes its compressed size by a few bytes at most.
- `--recompress all` compresses every asset and code file again (keeping Rare's stream where zlib's would be larger),
  to test the compressor.
- zopfli and similar stronger deflate encoders are deliberately not used: in testing, the game crashed when its largest
  assets were packed with zopfli.

### What was tested (mupen64plus 2.5.9, HLE RSP, Rice video, run headless)

- Untouched extraction: byte-identical ROM.
- `--recompress all` (9,782 assets, core1 and all 851 overlays recompressed; 28 MB of the ROM moves): re-extracting it
  gives exactly the same files, and the boot, title screen and attract demo screenshots match the original ROM's.
- One object moved in the title-screen map's setup (`18B_CS_STARTUP_INTRO`, object 83): the title screen shows it
  moved, and the attract demo afterwards is unchanged. The attract demo itself does not read setup files.
- A Jiggy moved in Mayahem Temple: re-extracting the rebuilt ROM shows the new position and every other setup unchanged.
  It was not checked in gameplay, since the emulator run has no controller input.

Mupen64plus finds a game's settings by its MD5, so a rebuilt ROM needs Banjo-Tooie's line from `mupen64plus.ini`
(`SaveType=Eeprom 16KB`) copied under its new MD5, or it crashes at boot. Other emulators may need the same.

## Not converted (kept as raw bytes)

Model geometry, animations, other data files and the 2048-byte tables.

Format knowledge comes from the community's
[banjo-tooie decompilation](https://github.com/Mr-Wiseguy/banjo-tooie) and
[banjotooie-cleanroom](https://github.com/andrewnakas/banjotooie-cleanroom); the setup format and names come from the
[JiggyIndustries/banjo-tooie](https://github.com/JiggyIndustries/banjo-tooie) decompilation. The scripts contain no game data.
