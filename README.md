# Banjo-Tooie extractor

`bt_extract.py` takes a Banjo-Tooie (USA) ROM and writes out every asset and code block, decompressed.

```
python3 -m pip install -r requirements.txt
python3 bt_extract.py path/to/banjo_tooie_us.z64 extracted
```

A full run takes about 40 seconds on 4 cores. Options: `--no-disasm` skips the MIPS disassembly; `--jobs N` sets how many CPU cores to use.
The ROM can be .z64, .v64 or .n64; it is byte-swapped automatically. Offsets are for the USA ROM
(SHA-1 af1a89e12b638b8d82cc4c085c8e01d4cba03fb3); the script warns if yours is different.

## What it produces

| Folder | Contents |
|---|---|
| `assets_raw/` | all 10,333 asset-table entries, decompressed, by type, plus `asset_table.json` |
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

## Not converted (kept as raw bytes)

Model geometry, animations, level setups and other data files, the 2048-byte tables, and the encrypted text.

Format knowledge comes from the community's
[banjo-tooie decompilation](https://github.com/Mr-Wiseguy/banjo-tooie) and
[banjotooie-cleanroom](https://github.com/andrewnakas/banjotooie-cleanroom). The script itself contains no game data.
