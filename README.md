# Banjo-Tooie extractor

`bt_extract.py` takes a Banjo-Tooie (USA) ROM and writes out every asset and code block, decompressed.
`bt_rebuild.py` packs an extracted (and edited) folder back into a working z64.
`bt_randomize.py` shuffles the key items, Jamjars' move silos and two characters from a seed (see
[Randomizer](#randomizer-bt_randomizepy)).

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
  is rewritten; they may grow into the ~110 KB of free space at the end of the ROM. Overlay section sizes can't change yet.
- core1 and core2 are each two Rare zips back to back (.text, then .data/.rodata). The game inflates the second from
  where the first stream ends, so they are written contiguously, and each pair must fit its original ROM range (core1
  has 1 spare byte, core2 6). If zlib's usual stream is a few bytes too big, other zlib settings are tried.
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
  (A Jiggy moved to another world was later played in an emulator; see the anti-tamper section.)

Mupen64plus finds a game's settings by its MD5, so a rebuilt ROM needs Banjo-Tooie's line from `mupen64plus.ini`
(`SaveType=Eeprom 16KB`) copied under its new MD5, or it crashes at boot. Other emulators may need the same.

## Removing the anti-tamper checks (`bt_untamper.py`)

Rare built checks into the game that make it misbehave when its code or boot environment isn't the original. A
randomizer needs them gone, so `bt_rebuild.py --untamper` patches them out while it rebuilds (the extracted folder is
left as it was), or `bt_untamper.py ROM extracted` patches the extracted code files in place. `bt_untamper.py --list`
prints the details below.

```
python3 bt_rebuild.py path/to/banjo_tooie_us.z64 extracted rebuilt.z64 --untamper
```

| Check | What it does in the original game | Patch |
|---|---|---|
| Collectibles locked to their world | When a map streams in, `gccollectDll` spawns each Jinjo, Jiggy, honeycomb, Glowbo, Cheato page, doubloon and ticket spawner only if core2's collectible table assigns that item to the current world. An item moved to another world never appears. This is the check that stops moving items between maps. | The skip branch (gccollectDll 0x80800AB4) becomes a nop. Collecting the item counts normally; totals follow the item, not the map. |
| Code checksum | Each frame the main loop checksums one more word of eight core1/core2 ranges (checksum code, overlay loader, player floor code, decompressor, collectibles and Jinjos, inventory) against values at ROM 0x50F0, and hangs in an endless loop on a mismatch. | The loop in `do_crc_check` (core1 0x8001EAF0) becomes a branch past it. |
| Boot-code check on map setup | A thread compares two words the CIC-6105 boot code leaves in RAM with what it expects. When they differ, `func_8001E204` returns 1 and the map loader and `chbaddieDll` skip setting up the map's object cubes and automatic enemy spawns. | `func_8001E204` returns 0. |
| Anti-tamper flags | The same two words, read back out of that thread's stack by `gleeprom`/`glreflight`, are turned into game flags 0x648–0x69F and 0x9C5–0x9D4 (recomputed every 1,024 frames). Jiggies, Cheato pages, honeycombs, Glowbos, doors, switches, warp and Mumbo pads, Mumbo, Humba Wumba, eggs, Klungo, Targitzan and others test them; with the wrong words a Jiggy can't be collected and doors stay shut. `gccollectDll` also turns off the collision of every collectible it spawns unless one word's low byte is 0xFE. The stick scale (1/80) is derived from one word too. | The three reads load the expected words as constants, taken from the comparison in the thread's own code. |
| EEPROM type from another thread's stack | `glgamestore` (saving) and `gldbDll` read a local variable of the controller thread from its stack and expect 2 (16 Kbit EEPROM). | Both reads become 2. |
| Hidden map ids | Silo (`chsilo`), train station (`chchuffy`), warp pad (`chwarppad`) and Jiggywiggy challenge (`sujiggy`) destination maps are stored as offsets into the first 64 KB of the ROM: the game adds the halfwords there plus 0xA0. | Each table entry is decoded from your ROM and stored as the plain map id; the decoders return their input. These map ids can now be edited directly in the overlay tables. |

Apart from the first row, the patches make the game compute what it computes on an intact cartridge, so an
unmodified game plays the same. The first row is the one that matters for moving items: without it, a collectible
placed in another world's map is never spawned. The others matter when code inside the checksummed ranges is edited,
or when the game runs where the boot code's leftovers differ (other CIC/IPL3, cheat devices, some flash carts and
emulator setups), which turns off collectibles and other objects.

Not covered yet: maps of a world that has no Jiggies of its own (Cauldron Keep, cutscene maps) don't run the
collectible spawner at all, so items placed there still won't appear.

Left in place on purpose: the overlays' header-CRC and relocation XOR (storage encoding that `bt_extract.py` removes and
`bt_rebuild.py` puts back automatically), puzzle piece values in `chjiggygamenew` that are read from the boot area (they
only change if `boot.bin` is edited), and the save file checksums. The patch file holds no game data: patches are new
MIPS instructions, the original code is checked by short SHA-1s, and constants and map ids are read from your ROM.
It works on the USA ROM; on any other code a patch reports "skipped" and `bt_rebuild.py` stops.

### What was tested (mupen64plus 2.5.9, scripted controller input)

- `--untamper` on an untouched extraction: re-extracting the patched ROM gives exactly the patched code, and the boot,
  title screen and attract demo screenshots at five points match the original ROM's pixel for pixel.
- Gameplay: a new game played through the intro into Spiral Mountain, with Mayahem Temple's Jiggy 9 moved from the
  temple into Spiral Mountain next to where Banjo starts.
  - Rebuilt without `--untamper`: the Jiggy never appears.
  - Rebuilt with `--untamper`: the Jiggy is there, Banjo collects it and the Jiggy counter shows 1.
  - Rebuilt with `--untamper`, with the boot-code word overwritten in RAM right after the save loads, to imitate a
    different boot environment (in the original game that value turns on the flag that makes Jiggies uncollectable):
    the Jiggy is still collected and the counter shows 1. The unpatched game wasn't played this way, because the moved
    Jiggy doesn't appear there at all.
- An untouched rebuild is still byte-identical, and `--recompress all` still re-extracts identically.
- Not played through: the checksum freeze, the map setup skip, the EEPROM read and the hidden map ids. The patched
  code for them was checked by disassembly, and the decoded map ids match the decompilation's names for every silo,
  station, warp pad and Jiggywiggy challenge.

## Randomizer (`bt_randomize.py`)

`bt_randomize.py` shuffles the game's key items, Jamjars' move silos and two characters, from a seed, and writes a
playable ROM (with the `bt_untamper.py` patches built in) and a spoiler log.

```
python3 bt_randomize.py path/to/banjo_tooie_us.z64 randomized.z64 --seed 1234
```

It works straight from the ROM (no extraction needed) and takes a few seconds. The same ROM, seed and options always
give the same output. Next to the ROM it writes `randomized.spoiler.txt` (what is where, sorted by map) and
`randomized.spoiler.json`; `--spoiler PATH` puts them elsewhere. Run it without `--seed` for a random seed (printed).

| Option | Effect |
|---|---|
| `--items jiggy,jinjo,...` | item kinds to shuffle: `jiggy`, `jinjo`, `honeycomb`, `glowbo` (accepted, but Glowbos stay put; see below), `cheato`, `note`, `clef`, `doubloon` (default all) |
| `--within-world` | every item stays inside its own world |
| `--no-moves` | leave Jamjars' silos where they are |
| `--no-characters` | leave Cheato and Honey B where they are |
| `--no-logic` | skip the Jiggy-cost check below |

### What is shuffled

- **279 key items** that the map setups place directly: 28 Jiggies, 39 Jinjos, 21 empty honeycombs,
  16 Cheato pages, 141 note nests, 9 treble clefs and 25 doubloons. Every one of these spots gets one of these items,
  of any kind. Each item keeps its own number (the id in its setup object), so collecting it sets the same flag as
  before and the pause-menu totals, the HUD, Jinjo colours and the rewards that count items all keep working; the
  totals follow the item, not the map.
- **Glowbos stay where they are.** A Glowbo that carries another Glowbo's number hangs the map while it loads (the
  screen stays black): this happened in Mayahem Temple, Mumbo's Skull, Pawno's Emporium and Witchyworld, even with a
  Glowbo from the same world on another Glowbo's own spot. `--items glowbo` is still accepted, but the 17 Glowbos are
  listed under "Left in place" in the spoiler log.
- **Pawno's Emporium keeps its items.** What stands on Pawno's shelves is what he sells; with other items put there
  the shop hangs while loading, so its items stay and nothing else is put there.
- **Notes and treble clefs stay in their own world** (they can land in any of its maps, on any item spot). The game
  numbers notes per world: each world has exactly 16 nest numbers and one clef number, and a nest's flag is worked out
  from the world it is in, so a nest carried to another world would share a flag with one of that world's own nests.
  Every world keeps its 100 notes, so Jamjars' note costs are unchanged.
- **Moves**: the 24 Jamjars silos swap places across all worlds. Each silo's Jamjars (who he is and which of his
  world's moves he teaches) moves to another silo's spot and faces the way that spot faces.
- **Characters**: Cheato and Honey B swap places (Cheato in the Honey B hive, Honey B outside Gruntilda's Lair). Their
  code doesn't check which map they are in and their dialogue camera follows them, so they work anywhere.
- **Logic (light)**: the shuffle is redrawn, from the same seed, until every world's Jiggywiggy cost (1, 4, 8, 14,
  20, 28, 36, 45, 55, read from the ROM) can be paid with the Jiggies that are in Isle o' Hags, Spiral Mountain and
  the worlds opened before it. It does not check which moves or transformations a spot needs, so a seed can still put
  something where it can't be reached yet. A full dependency graph (every spot's required moves, transformations and
  events) was not built: it needs a hand-made list of requirements for each of the ~300 spots.

### What stays in place, and why

The spoiler log lists every item left in place with its reason.

- **Items that appear after an event** (39 in the setups: 27 Jiggies, which are rewards from characters, bosses,
  mini-games and puzzles; 4 Cheato pages, a honeycomb, 3 doubloons and the 4 Big Top tickets), and the items that
  exist only in code (Jingaling's first Jiggy and others). The game spawns these from the event's own code, at a position it keeps in a per-world
  table, so moving their setup object doesn't move the item. Shuffling them needs code patches to the reward calls.
- **Items in mini-game, race, boss, lobby and cutscene maps** (26: 15 Jiggies, 6 Jinjos, 5 Cheato pages), and items that are placed in two maps at once (a
  world map and its race copy, 8). No item is moved into those maps either.
- **Cauldron Keep and cutscene maps** never receive items: the game doesn't run the collectible spawner there.
- **Other characters.** Their code is tied to their own map or to their quest:

| Character | Why it stays |
|---|---|
| Mumbo, Humba Wumba | check which map they are in (Mumbo's payment flag, Humba's transformation) and look for props in their own hut |
| Chuffy | checks the station map; his cab, doors and the train route are map objects |
| Jolly Roger, Klungo, Sabreman, Mr. Ice Cube, the Mayan stone heads | check the map id |
| Heggy, Captain Blubber, Pawno, Loggo, Dippy, Mrs. Ice Cube, Evil Mumbo | look up nearby props (egg points, spawn points) in their own map |
| King Jingaling, Bottles and family, Jinjo families | cutscene and quest characters, placed in two map versions or counted per house |
| Boggy and his kids, Tiptup and his choir, Oogle Boogles, Terry and babies, Canary Mary, bosses | quest groups whose members, paths and props belong together in one map |

These lists come from the JiggyIndustries decompilation; Jamjars' own code isn't decompiled yet.

### How it works

The script reads the collectible tables in core2 (world and spawn flag of every Jiggy, Jinjo, honeycomb, Glowbo,
Cheato page and note, the doubloon and ticket spawn slots), the map-to-world table and map flags in `gcsectionDll`,
the code-only item list in `gccollectDll` and the Jiggywiggy costs in `sujiggy`, all from the ROM. An item can go
anywhere because `bt_untamper.py` removes the check that ties each item to its world. Each item spot keeps its setup
record and position; only the item in it changes, so no map's object count or cube grid changes.

Each changed setup is written back into exactly the ROM space its original took, so no asset moves and the asset
table stays as it was. That matters because the table lies in the first megabyte of the ROM, which the header
checksum covers, and emulators look the game up by that checksum to give it its 16 Kbit EEPROM. With an unknown
checksum they fall back to a 4 Kbit EEPROM, and Banjo-Tooie then shows "No controller" on the title screen (the game
reads a too-small EEPROM as a missing controller). A setup is packed with zlib when that fits its space, and with
zopfli (about 3% smaller) when it doesn't, which is about 15 maps a seed; zopfli is needed for that
(`python3 -m pip install zopfli`). The randomized ROM keeps the original header checksum (C2E9AA9A 475D70AA) and its
first megabyte is byte-identical to the original.

### What was tested

mupen64plus 2.5.9, run headless with a small scripted front end (controller input, screenshots, and RAM writes to
move Banjo), played from power-on through the intro into Spiral Mountain.

- **Every changed map loads** (seed 1, all options: 279 items, 24 silos and both characters moved, 67 maps changed).
  Each changed map was loaded in the emulator by sending Banjo from Spiral Mountain into it through the game's own map
  change, and all 67 reached the map with Banjo standing in it. The earlier version (Glowbos shuffled) hung on a black
  screen in Mayahem Temple, Mumbo's Skull, Pawno's Emporium and Witchyworld; see "Glowbos stay where they are".
- **Seed 1, earlier version** (300 items with Glowbos and Pawno's items): re-extracting the ROM gives every item at
  the spot the spoiler log names (300 of 300), every map keeps its node ids, and building it again gives the same ROM
  byte for byte. 13 more seeds, `--within-world` and a reduced run all build with the
  original header checksum.
  - It boots and plays through the intro into Spiral Mountain.
  - Jiggy 39 (normally in Pawno's shop in Jolly Roger's Lagoon) is in Spiral Mountain at the spot of Spiral
    Mountain's Jinjo; Banjo collects it there, the Jiggy dance plays and the HUD shows 1 Jiggy.
  - Walking into Gruntilda's Lair entrance, Honey B is standing where Cheato normally is, and talks when Banjo goes up to
    her (her dialogue camera works there).
- **Save type**: with the emulator left to choose the save type from its own game list (as most emulators do), a
  ROM from the first version of this script got a 4 Kbit EEPROM and showed "No controller" on the title screen;
  seed 1 from this version keeps the original checksum, gets its 16 Kbit EEPROM and shows "Press Start". Played that
  way with every changed map packed by zopfli, it goes through the intro into Spiral Mountain, the moved Jiggy is
  collected and Honey B talks outside Gruntilda's Lair, so the game reads zopfli-packed maps fine.
- **A Mayahem Temple silo in Spiral Mountain** (test ROM with one MT Jamjars object added next to Banjo's start): the
  silo stands there, the HUD shows its cost (25 notes), Jamjars pops out and talks ("Pah", not enough notes).
- **Cheato in Spiral Mountain** (test ROM): he appears and flies about as usual, and the intro carries on.
- **Honey B right where Banjo first lands in Spiral Mountain** (test ROM): the game switches from the opening scene with
  Bottles to a Klungo scene that keeps repeating. Her greeting seems to clash with that opening scene. The randomizer
  only ever puts her in Cheato's spot outside Gruntilda's Lair, which works (above).
- Not played: walking through the worlds and collecting items there, the 23 other silo spots, Cheato inside the
  Honey B hive, buying a move from a moved silo, and whole-game beatability. The load test only checks that each map
  loads; it does not walk to the moved items.
- Found while testing: setup objects carry a map-local node id; an object moved to another map with its own node id
  can clash with an object already there. Moved items and characters now take the node id of the spot they land on.

## Not converted (kept as raw bytes)

Model geometry, animations, other data files and the 2048-byte tables.

Format knowledge comes from the community's
[banjo-tooie decompilation](https://github.com/Mr-Wiseguy/banjo-tooie) and
[banjotooie-cleanroom](https://github.com/andrewnakas/banjotooie-cleanroom); the setup format and names come from the
[JiggyIndustries/banjo-tooie](https://github.com/JiggyIndustries/banjo-tooie) decompilation. The scripts contain no game data.
