#!/usr/bin/env python3
"""Strip Banjo-Tooie's (USA) anti-tamper checks and hidden-value obfuscation from the code.

    python3 bt_untamper.py --list
    python3 bt_untamper.py rom/banjo_tooie_us.z64 extracted          # patch extracted/code/bin in place
    python3 bt_rebuild.py rom/banjo_tooie_us.z64 extracted out.z64 --untamper   # or patch while rebuilding

Collectibles (Jiggies, Jinjos, honeycombs, Glowbos, Cheato pages, doubloons, tickets) only spawn in maps of the
world the game's tables assign them to, so an item moved to another world never appears. Rare also built several
checks into the game that misbehave when the code or the boot environment is not exactly the original: a running checksum over parts of core1/core2 that freezes the game, a check on
words the CIC-6105 boot code leaves in RAM that stops map actors from spawning and changes a set of
"anti-tamper" game flags (Jiggies, Cheato pages, doors, switches, Mumbo and Humba Wumba and more stop
working), and an EEPROM check read out of another thread's stack. Some map ids (silo, train and warp
pad destinations, Jiggywiggy challenge maps) are also stored as offsets into the first 64 KB of the ROM
instead of as plain numbers.

Each patch below replaces the check with what the game computes on an intact cartridge, so the game
behaves exactly as it does unmodified, and nothing breaks when items are moved between maps, setups or
code are edited, or the game runs from a different boot environment. The hidden map ids are decoded from
your own ROM and written back into the overlay tables as plain numbers.

No game data is stored in this file: patches are new MIPS instructions, the original bytes are only
checked by a short SHA-1, and every constant or map id written is read from your ROM.

Addresses are virtual addresses as bt_extract.py writes the code: core1 .text at 0x80012030, core2
.text at 0x800815C0, overlays relocated to 0x80800000. Names follow the JiggyIndustries/banjo-tooie
decompilation (its ANTI_TAMPER=0 build is the reference for what each patch should do).
"""
import argparse
import hashlib
import json
import os
import struct
import sys

import bt_extract as bx

CORE_VRAM = {"core1_text": 0x80012030, "core2_text": 0x800815C0}
OVL_VRAM = bx.OVERLAY_VRAM

# MIPS encodings used below
JR_RA = 0x03E00008
NOP = 0x00000000
BEQ_ZERO_NEXT = 0x10000001       # b +1: skip the next instruction (the delay slot still runs)


def move(rd, rs):                 # or rd, rs, $zero
    return (rs << 21) | (rd << 11) | 0x25


def lui(rt, imm):
    return (0x0F << 26) | (rt << 16) | (imm & 0xFFFF)


def ori(rt, rs, imm):
    return (0x0D << 26) | (rs << 21) | (rt << 16) | (imm & 0xFFFF)


def addiu(rt, rs, imm):
    return (0x09 << 26) | (rs << 21) | (rt << 16) | (imm & 0xFFFF)


ZERO, V0, V1, A0, T6 = 0, 2, 3, 4, 14


def words(*ws):
    return b"".join(struct.pack(">I", w & 0xFFFFFFFF) for w in ws)


def sha8(b):
    return hashlib.sha1(bytes(b)).hexdigest()[:8]


class Context:
    """The code being patched (file name -> bytearray) plus the base ROM."""

    def __init__(self, rom, code):
        self.rom = rom
        self.code = code

    def vram(self, f):
        return CORE_VRAM.get(f, OVL_VRAM)

    def get(self, f, addr, n):
        o = addr - self.vram(f)
        return bytes(self.code[f][o:o + n])

    def put(self, f, addr, b):
        o = addr - self.vram(f)
        self.code[f][o:o + len(b)] = b

    def word(self, f, addr):
        return struct.unpack(">I", self.get(f, addr, 4))[0]

    def rom_half(self, off):
        """The ROM halfword a ROM_HIDDEN offset names (the game reads the word at off & ~3 and takes
        its low half when bit 1 is clear, its high half when it is set)."""
        return bx.be16(self.rom, off ^ 2)

    def unhide(self, enc):
        v = self.rom_half(enc & 0xFFFF)
        if enc >> 16:
            v += self.rom_half(enc >> 16)
        return (v + 0xA0) & 0xFFFFFFFF


def ipl3_words(ctx):
    """The two words the CIC thread expects to find left in RAM by the boot code, taken from the
    comparison in that thread's own code (core1 0x8001DEAC..0x8001DEC0: lui/ori pairs)."""
    def li(addr):
        hi, lo = ctx.word("core1_text", addr), ctx.word("core1_text", addr + 4)
        if hi >> 16 != 0x3C01 or lo >> 16 != 0x3421:        # lui at / ori at, at
            raise PatchError("core1: CIC thread comparison not found at 0x%08X" % addr)
        return ((hi & 0xFFFF) << 16) | (lo & 0xFFFF)
    return li(0x8001DEAC), li(0x8001DEBC)    # (word at D_8007DB54, word at D_8007DB50)


class PatchError(Exception):
    pass


# ---------------------------------------------------------------- the checks
# Each check is a list of edits: (file, vram address, sha8 of the original bytes, length,
# builder(ctx) -> new bytes). A check is applied whole or not at all.

def _code_edit(f, addr, orig, build):
    return {"file": f, "addr": addr, "orig": orig, "build": build}


def _table_edit(f, base, count, stride, fields, orig, skip=(0xFFFFFFFF, 0xFFFFFFFE)):
    """Decode every ROM_HIDDEN word in a table of `count` records (`stride` bytes, s32 fields at
    the given offsets) and store it as a plain number."""
    def build(ctx):
        out = bytearray(ctx.get(f, base, count * stride))
        for i in range(count):
            for fo in fields:
                o = i * stride + fo
                enc = struct.unpack_from(">I", out, o)[0]
                if enc in skip:
                    continue
                val = ctx.unhide(enc)
                if not 0x80 <= val < 0x10000:
                    raise PatchError("%s: hidden value at 0x%08X decodes to 0x%X, which is not a map id"
                                     % (f, base + o, val))
                struct.pack_into(">I", out, o, val)
        return bytes(out)
    return {"file": f, "addr": base, "orig": orig, "len": count * stride, "build": build}


CHECKS = [
    {
        "key": "level_locked_collectibles",
        "title": "collectibles only spawn in their own world (the check on moving items between maps)",
        "what": "When a map streams in, gccollectDll_entrypoint_8 goes through the setup's Jinjo, Jiggy, honeycomb, "
                "Glowbo, Cheato page, doubloon and ticket spawners and looks each one's number up in core2's "
                "collectible tables, which name the world it belongs to. It only spawns the item when that world is "
                "the current one (or the table says -1). A Jiggy moved from Mayahem Temple into Spiral Mountain, or "
                "any collectible moved to another world, silently never appears.",
        "how": "The branch that skips a collectible from another world (gccollectDll 0x80800AB4, `bne v0, at`) "
               "becomes a nop, so every spawner in a setup spawns its item. Collecting it counts as usual: the "
               "item's flag and totals don't depend on where it was.",
        "edits": [_code_edit("overlay:gccollectDll", 0x80800AB4, "54e9f21f", lambda c: words(NOP))],
    },
    {
        "key": "code_checksum",
        "title": "core1/core2 code checksum (freezes the game)",
        "what": "Every frame the main loop checksums one more word of eight code ranges in core1 and core2 "
                "(the checksum code itself, the overlay loader, the player floor code, the decompressor, "
                "collectibles and Jinjos, the inventory) and compares each range with values stored at ROM "
                "0x50F0. On a mismatch do_crc_check() enters an endless loop, so any edit there freezes the game "
                "a few seconds to a minute later.",
        "how": "The endless loop in do_crc_check (core1 0x8001EAF0, `b .`) becomes a branch past it, so a "
               "mismatch is noted and ignored. (A one-word change: core1 has no spare room in its ROM range, "
               "and this edit compresses smaller than the original.)",
        "edits": [_code_edit("core1_text", 0x8001EAF0, "b09154a5", lambda c: words(BEQ_ZERO_NEXT))],
    },
    {
        "key": "cic_actor_spawn",
        "title": "boot-code check that skips a map's object and enemy setup",
        "what": "A thread started from core1_init compares two words the CIC-6105 boot code leaves in RAM with "
                "the values it expects and keeps the result (D_8007DB79). func_8001E204 returns it, and both "
                "the map loader (core2 func_800A5C28) and chbaddieDll skip setting up the map's object cubes "
                "(gccubeDll entrypoints 0 and 5) and the automatic enemy spawns (suautobaddies) when it is set, "
                "which happens with a different boot environment (other CIC or IPL3, cheat devices, some flash "
                "carts and emulator setups).",
        "how": "func_8001E204 (core1 0x8001E204) always returns 0.",
        "edits": [_code_edit("core1_text", 0x8001E204, "7f373227", lambda c: words(JR_RA, move(V0, ZERO), NOP))],
    },
    {
        "key": "anti_tamper_words",
        "title": "anti-tamper flags taken from the CIC thread's stack",
        "what": "The same thread leaves the two boot-code words in its stack (read as D_8007DB50 and D_8007DB54). "
                "gleeprom_entrypoint_0 and glreflight_entrypoint_0 return them XORed with a key; gldbDll turns "
                "their bits into game flags 0x648-0x69F and 0x9C5-0x9D4, which Jiggies, Cheato pages, honeycombs, "
                "Glowbos, doors, switches, warp and Mumbo pads, Mumbo, Humba Wumba, eggs, Klungo, Targitzan and "
                "others test. If the words differ, those objects stop working (a Jiggy can't be collected, a "
                "door won't open), and gccollectDll turns off the collision of every collectible it spawns "
                "(glreflight's low byte must be 0xFE). The analogue stick scale (1/80) is also computed from one of "
                "them.",
        "how": "The three reads load the expected words as constants instead (taken from the comparison in "
                "the CIC thread's own code), so the flags always get their intact-cartridge values.",
        "edits": [
            _code_edit("overlay:gleeprom", 0x80800000, "c9718e3e",
                       lambda c: words(lui(V0, ipl3_words(c)[1] >> 16), ori(V0, V0, ipl3_words(c)[1]))),
            _code_edit("overlay:glreflight", 0x80800000, "ee788aea",
                       lambda c: words(lui(V0, ipl3_words(c)[0] >> 16), ori(V0, V0, ipl3_words(c)[0]))),
            _code_edit("core1_text", 0x80015D60, "b2210170",
                       lambda c: words(lui(T6, ipl3_words(c)[0] >> 16), ori(T6, T6, ipl3_words(c)[0]))),
        ],
    },
    {
        "key": "eeprom_type_stack_read",
        "title": "EEPROM type read out of the controller thread's stack",
        "what": "glgamestore (save writes) and gldbDll (the anti-tamper flags) read a local variable of the "
                "controller thread straight out of its stack (sJoyThreadStack[0x7B], 0x80079F5C) and expect 2, "
                "the 16 Kbit EEPROM. Any change to that thread's code or stack layout, or a different save chip, "
                "stops saving and flips the anti-tamper flags.",
        "how": "Both reads become the constant 2.",
        "edits": [
            _code_edit("overlay:glgamestore", 0x80800140, "ffe77d74", lambda c: words(addiu(T6, ZERO, 2))),
            _code_edit("overlay:gldbDll", 0x80800410, "ffe77d74", lambda c: words(addiu(T6, ZERO, 2))),
        ],
    },
    {
        "key": "hidden_map_ids",
        "title": "map ids hidden in the boot code (silos, train, warp pads, Jiggywiggy)",
        "what": "Destination maps for Jamjars' silos (chsilo), Chuffy's stations (chchuffy), warp pads "
                "(chwarppad) and the maps of Jiggywiggy's challenges (sujiggy) are stored as one or two ROM "
                "offsets into the first 64 KB of the ROM; the game reads the halfwords there, adds them and "
                "adds 0xA0. Any change to the boot area sends those warps to the wrong map, and the real map ids "
                "can't be edited in the tables.",
        "how": "Each table entry is decoded from your ROM and stored as the plain map id, and each decoding "
                "function returns its input (or the table value) unchanged. Randomizers can now edit the map ids "
                "in these tables directly.",
        "edits": [
            _table_edit("overlay:chsilo", 0x808012EC, 7, 8, (0,), "2bed2315"),
            _code_edit("overlay:chsilo", 0x80800010, "4255c76a", lambda c: words(JR_RA, move(V0, V1))),
            _table_edit("overlay:chchuffy", 0x808024B4, 7, 4, (0,), "9434e482"),
            _code_edit("overlay:chchuffy", 0x8080001C, "4255c76a", lambda c: words(JR_RA, move(V0, V1))),
            _table_edit("overlay:chwarppad", 0x808010B0, 49, 12, (0,), "fe0ad7d4"),
            _code_edit("overlay:chwarppad", 0x80800E10, "9be36a6f", lambda c: words(JR_RA, move(V0, A0))),
            _table_edit("overlay:sujiggy", 0x808008E0, 11, 0x18, (4, 0xC), "c5a76e50"),
            _code_edit("overlay:sujiggy", 0x80800000, "9be36a6f", lambda c: words(JR_RA, move(V0, A0))),
        ],
    },
]

NOT_PATCHED = [
    ("overlay CRC and relocation XOR",
     "Overlay headers are XORed with the CRC of the overlay's contents and relocation entries with a key from "
     "ROM 0x40. This is storage encoding, not a check: bt_extract removes it and bt_rebuild puts it back for "
     "every changed overlay, so edited overlays load normally."),
    ("Jiggywiggy puzzle pieces (chjiggygamenew)",
     "The puzzle board reads some piece values from ROM halfwords in the boot area at 22 call sites. They only "
     "change if the boot area (ROM 0x40-0x10000) is edited, which bt_rebuild never does unless code/bin/boot.bin "
     "is changed; they don't affect items or maps."),
    ("save file checksums",
     "Save blocks carry a checksum that is checked on load. That is ordinary save validation, not tamper "
     "detection, and is left alone."),
    ("boot checksums of core1",
     "The boot code checksums core1 into 0x80012000-0x8001200C; nothing in the game reads those values."),
]


# ---------------------------------------------------------------- applying
def _edit_bytes(ctx, e):
    new = e["build"](ctx)
    return len(new), new


def apply_checks(ctx, relocs=None, only=None):
    """Patch ctx.code in place. relocs: overlay name -> list of relocation offsets (from overlays.json),
    used to make sure no patched word is a relocation target. Returns a report list."""
    report = []
    for chk in CHECKS:
        if only and chk["key"] not in only:
            continue
        status, staged = "applied", []
        try:
            # tables can't be decoded twice, so decide "already applied" from the code edits alone
            code_edits = [e for e in chk["edits"] if "len" not in e]
            if code_edits and all(e["file"] in ctx.code and
                                  ctx.get(e["file"], e["addr"], len(e["build"](ctx))) == e["build"](ctx)
                                  for e in code_edits):
                report.append({"check": chk["key"], "title": chk["title"], "status": "already applied"})
                continue
            for e in chk["edits"]:
                f = e["file"]
                if f not in ctx.code:
                    raise PatchError("%s is not in the extracted code" % f)
                n, new = _edit_bytes(ctx, e)
                cur = ctx.get(f, e["addr"], n)
                if f.startswith("overlay:") and relocs is not None:
                    name = f.split(":", 1)[1]
                    lo, hi = e["addr"] - OVL_VRAM, e["addr"] - OVL_VRAM + n
                    if any(lo <= (r & ~3) < hi for r in relocs.get(name, [])):
                        raise PatchError("%s 0x%08X: patch would overwrite a relocated word" % (f, e["addr"]))
                staged.append((e, cur, new))
            done = [cur == new for e, cur, new in staged]
            if all(done):
                status = "already applied"
            else:
                for e, cur, new in staged:
                    if cur != new and sha8(cur) != e["orig"]:
                        # tables are rewritten, so their hash only matches before patching
                        raise PatchError("%s 0x%08X: code is not what this patch expects (sha1 %s, expected %s); "
                                         "is this the USA ROM?" % (e["file"], e["addr"], sha8(cur), e["orig"]))
                for e, cur, new in staged:
                    ctx.put(e["file"], e["addr"], new)
        except PatchError as ex:
            status = "skipped: %s" % ex
        report.append({"check": chk["key"], "title": chk["title"], "status": status})
    return report


def load_relocs(ext):
    p = os.path.join(ext, "code", "overlays.json")
    out = {}
    if os.path.exists(p):
        for o in json.load(open(p)):
            out[o["name"]] = [int(r, 16) for r in o.get("relocs", [])]
    return out


def code_files_needed():
    fs = set()
    for chk in CHECKS:
        for e in chk["edits"]:
            fs.add(e["file"])
    return sorted(fs)


def file_path(ext, f):
    if f.startswith("overlay:"):
        return os.path.join(ext, "code", "bin", "overlays", f.split(":", 1)[1] + ".bin")
    return os.path.join(ext, "code", "bin", f + ".bin")


def rel_name(f):
    """The name bt_rebuild's read() uses for a code file."""
    if f.startswith("overlay:"):
        return "overlays/%s.bin" % f.split(":", 1)[1]
    return f + ".bin"


def patch_code_dict(rom, files, relocs=None):
    """files: rel name (as bt_rebuild reads it, e.g. 'core1_text.bin', 'overlays/chsilo.bin') -> bytes.
    Returns (patched files, report)."""
    code = {}
    for f in code_files_needed():
        b = files.get(rel_name(f))
        if b is not None:
            code[f] = bytearray(b)
    if "core1_text" not in code:
        raise SystemExit("--untamper needs code/bin/core1_text.bin")
    ctx = Context(rom, code)
    rep = apply_checks(ctx, relocs)
    out = dict(files)
    for f, b in code.items():
        out[rel_name(f)] = bytes(b)
    return out, rep


def print_list():
    for i, chk in enumerate(CHECKS, 1):
        print("%d. %s [%s]" % (i, chk["title"], chk["key"]))
        print("   Check: " + chk["what"])
        print("   Patch: " + chk["how"])
        print()
    print("Left in place:")
    for t, why in NOT_PATCHED:
        print(" - %s: %s" % (t, why))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("rom", nargs="?", help="the base Banjo-Tooie (USA) ROM")
    ap.add_argument("extracted", nargs="?", help="directory written by bt_extract.py; its code/bin files are patched in place")
    ap.add_argument("--list", action="store_true", help="describe every check and patch, then exit")
    a = ap.parse_args()
    if a.list:
        print_list()
        return
    if not a.rom or not a.extracted:
        ap.error("give the ROM and the extracted directory, or --list")
    rom = bx.load_rom(a.rom)
    code = {}
    for f in code_files_needed():
        p = file_path(a.extracted, f)
        if os.path.exists(p):
            code[f] = bytearray(open(p, "rb").read())
    ctx = Context(rom, code)
    rep = apply_checks(ctx, load_relocs(a.extracted))
    for f, b in code.items():
        p = file_path(a.extracted, f)
        if open(p, "rb").read() != bytes(b):
            open(p, "wb").write(bytes(b))
    # keep the combined core1.bin / core2.bin that bt_extract writes in step with the patched .text
    for core in ("core1", "core2"):
        parts = [file_path(a.extracted, "%s_%s" % (core, k)) for k in ("text", "data")]
        whole = file_path(a.extracted, core)
        if os.path.exists(whole) and all(os.path.exists(p) for p in parts):
            joined = b"".join(open(p, "rb").read() for p in parts)
            if open(whole, "rb").read() != joined:
                open(whole, "wb").write(joined)
    bad = 0
    for r in rep:
        print("%-24s %s" % (r["check"], r["status"]))
        bad += r["status"].startswith("skipped")
    if bad:
        sys.exit(1)


if __name__ == "__main__":
    main()
