#!/usr/bin/env python3
"""Rebuild a Banjo-Tooie (USA) z64 from the base ROM and an extracted directory.

    python3 bt_rebuild.py rom/banjo_tooie_us.z64 extracted rebuilt.z64

The extracted directory is the one bt_extract.py writes. The script reads back:

* setups/json/<map>.json   map setups (edit these for the randomizer); rebuilt with bt_setup,
                           then recompressed and re-encrypted with the map's key
* setups/bin/<map>.bin     used for a map whose JSON is missing
* assets_raw/<type>/<uid>.bin   every other asset, decompressed
* code/bin/boot.bin, core1_text.bin, core1_data.bin, core2_text.bin, core2_data.bin
* code/bin/overlays/*.bin  (code/overlays.json says which file is which overlay)

Anything that is the same as in the base ROM keeps the base ROM's exact stored bytes, so a
rebuild of unchanged files gives back the original ROM byte for byte. Changed files are
compressed again (raw deflate behind the u16 size/16 header Rare uses), setups are XORed with
their map key again, overlays get their relocation XOR and header CRC obfuscation back, the
asset and overlay tables are rewritten, and the header checksum (CIC-NUS-6105) is fixed.

Not read back: PNG, WAV and MIDI files (they are one-way conversions), the sound bank, and the
ROM header and boot code, which come from the base ROM.

Space: the asset area ends where the sound bank starts (0x1A14580) and has 12 spare bytes. When
edited assets need more room, unchanged assets whose zlib stream is smaller than Rare's are
compressed again to free some (about 2 KB is available that way). core1 and core2 are each
two zips back to back (.text then .data, which the game inflates from one buffer, so they must stay
contiguous); each pair must fit its original ROM range, and when zlib's usual stream is a few bytes too
big, other zlib settings are tried. Overlays may grow into the free space at the end of the ROM (110 KB).

Compression is zlib level 9, memory level 9, which gives back Rare's exact stream for 92% of
the assets. Stronger encoders such as zopfli are not used: the game crashed in testing when
large assets were packed with zopfli.
"""
import argparse
import hashlib
import json
import os
import struct
import sys
import zlib

import bt_extract as bx
import bt_setup

# ---------------------------------------------------------------- compression helpers
ASSET_ALIGN = 8
ASSET_PAD = b"\xAA"


def deflate(data):
    """Raw deflate stream. zlib level 9 reproduces most of Rare's original streams exactly."""
    c = zlib.compressobj(9, zlib.DEFLATED, -15, 9)
    return c.compress(bytes(data)) + c.flush()


# zlib settings tried, in order, when the default stream is too big for a fixed ROM range (core1, core2):
# still plain zlib output, just different block splitting.
FALLBACK_DEFLATE = [(9, 8), (8, 8), (8, 9), (7, 8)]


def rarezip_fit(data, limit):
    """A Rare zip of data no longer than limit bytes if any zlib setting gets there, else the smallest."""
    best = rarezip(data)
    if len(best) <= limit:
        return best
    size16 = struct.pack(">H", (len(data) + 15) // 16)
    for level, mem in FALLBACK_DEFLATE:
        c = zlib.compressobj(level, zlib.DEFLATED, -15, mem)
        z = size16 + c.compress(bytes(data)) + c.flush()
        if len(z) < len(best):
            best = z
        if len(best) <= limit:
            break
    return best


def rarezip(data):
    """Rare zip: u16 (size rounded up to 16) / 16, then raw deflate."""
    size16 = (len(data) + 15) // 16
    if size16 > 0xFFFF:
        raise ValueError("file too large for a Rare zip header (%d bytes)" % len(data))
    return struct.pack(">H", size16) + deflate(data)


def unrarezip(blob):
    return bx.inflate_raw(blob[2:])


def pad_to(b, align, fill):
    return bytes(b) + fill * ((-len(b)) % align)


# ---------------------------------------------------------------- N64 header checksum
def n64_crc_6105(rom):
    """CRC1/CRC2 over 0x1000-0x101000 for a CIC-NUS-6105 ROM (the algorithm from n64crc.c)."""
    M = 0xFFFFFFFF
    seed = 0xDF26F436
    t1 = t2 = t3 = t4 = t5 = t6 = seed
    words = struct.unpack_from(">262144I", rom, 0x1000)
    boot = rom[0x40 + 0x710:0x40 + 0x710 + 0x100 + 4]
    for k, d in enumerate(words):
        i = 0x1000 + 4 * k
        if (t6 + d) & M < t6:
            t4 = (t4 + 1) & M
        t6 = (t6 + d) & M
        t3 ^= d
        s = d & 0x1F
        r = ((d << s) | (d >> (32 - s))) & M if s else d
        t5 = (t5 + r) & M
        if t2 > d:
            t2 ^= r
        else:
            t2 ^= t6 ^ d
        t1 = (t1 + (struct.unpack_from(">I", boot, i & 0xFF)[0] ^ d)) & M
    return t6 ^ t4 ^ t3, t5 ^ t2 ^ t1


def fix_header_crc(rom):
    c1, c2 = n64_crc_6105(rom)
    struct.pack_into(">II", rom, 0x10, c1, c2)
    return c1, c2


# ---------------------------------------------------------------- reading the base ROM
def read_asset_table(rom):
    n = bx.be32(rom, bx.ASSET_TABLE)
    word1 = bx.be32(rom, bx.ASSET_TABLE + 4)
    ents = struct.unpack_from(">%dI" % n, rom, bx.ASSET_TABLE + 8)
    base = bx.ASSET_TABLE + 8 + 4 * n
    slots = []
    for i in range(n):
        o = (ents[i] >> 8) * 4
        e = (ents[i + 1] >> 8) * 4 if i + 1 < n else o
        slots.append({"type": ents[i] & 0xFF, "stored": bytes(rom[base + o:base + e])})
    return word1, base, slots


def setup_map_id(slot):
    m = slot - bt_setup.SETUP_ASSET_BASE
    return m if bt_setup.FIRST_MAP <= m <= bt_setup.LAST_MAP else None


def decode_stored(slot, typ, stored):
    """Stored asset bytes -> what bt_extract writes to assets_raw/ (and, for setups, setups/bin/)."""
    if typ == 0x1A and setup_map_id(slot) is not None:
        return bytes(stored), bt_setup.decrypt_setup(stored, setup_map_id(slot))[0]
    if typ in bx.RAW_ASSET_TYPES:
        return bytes(stored), None
    return bx.inflate_raw(stored[2:]), None


def encode_asset(slot, typ, data):
    """Decompressed asset (or setup) -> stored bytes, padded for the asset area."""
    if typ == 0x1A and setup_map_id(slot) is not None:
        return pad_to(bt_setup.xor_setup(rarezip(data), setup_map_id(slot)), ASSET_ALIGN, ASSET_PAD)
    if typ in bx.RAW_ASSET_TYPES:
        return pad_to(data, ASSET_ALIGN, ASSET_PAD)
    return pad_to(rarezip(data), ASSET_ALIGN, ASSET_PAD)


# ---------------------------------------------------------------- reading the extracted directory
def find_setup_input(ext, map_id):
    label = bt_setup.map_label(map_id)
    jp = os.path.join(ext, "setups", "json", label + ".json")
    if os.path.exists(jp):
        return "json", jp
    bp = os.path.join(ext, "setups", "bin", label + ".bin")
    if os.path.exists(bp):
        return "bin", bp
    return None, None


def load_asset_files(ext):
    """uid -> path of its assets_raw file, from asset_table.json (falls back to scanning)."""
    raw = os.path.join(ext, "assets_raw")
    tp = os.path.join(raw, "asset_table.json")
    files = {}
    if os.path.exists(tp):
        for e in json.load(open(tp)):
            files[int(e["uid"], 16)] = os.path.join(raw, e["file"])
    else:
        for sub in os.listdir(raw):
            d = os.path.join(raw, sub)
            if os.path.isdir(d):
                for f in os.listdir(d):
                    if f.endswith(".bin"):
                        files[int(f[:-4], 16)] = os.path.join(d, f)
    return files


# ---------------------------------------------------------------- assets
def rebuild_assets(rom, ext, report, recompress="changed"):
    word1, base, slots = read_asset_table(rom)
    budget = bx.ASSET_END - base
    files = load_asset_files(ext)
    stats = report.setdefault("assets", {"changed": [], "recompressed": 0, "kept_larger": 0, "missing_files": 0})
    out = []   # per slot: dict(type, stored, data, changed)
    for i, s in enumerate(slots):
        typ, stored = s["type"], s["stored"]
        ent = {"type": typ, "stored": stored, "data": None, "changed": False, "edited": False}
        out.append(ent)
        if not stored:
            continue
        raw_data, setup_plain = decode_stored(i, typ, stored)
        mid = setup_map_id(i) if typ == 0x1A else None
        new = None
        if mid is not None:
            kind, path = find_setup_input(ext, mid)
            if kind == "json":
                try:
                    new = bt_setup.build_setup(json.load(open(path)))
                except (ValueError, KeyError, TypeError, StopIteration, struct.error) as ex:
                    raise SystemExit("%s could not be turned back into a setup file: %s: %s"
                                     % (path, type(ex).__name__, ex))
            elif kind == "bin":
                new = open(path, "rb").read()
            if new is None:   # no setup file: fall back to the stored copy in assets_raw/
                p = files.get(i)
                if p and os.path.exists(p):
                    rd = open(p, "rb").read()
                    if rd != raw_data:
                        ent.update(stored=pad_to(rd, ASSET_ALIGN, ASSET_PAD), changed=True, edited=True)
                        stats["changed"].append({"uid": "%04X" % i, "type": "0x%02X" % typ, "source": p})
                else:
                    stats["missing_files"] += 1
                continue
            base_plain = setup_plain
            ent["data"] = new
            src = path
        else:
            p = files.get(i)
            if not p or not os.path.exists(p):
                stats["missing_files"] += 1
                continue
            new = open(p, "rb").read()
            base_plain = raw_data
            ent["data"] = new
            src = p
        changed = new != base_plain
        if changed:
            stats["changed"].append({"uid": "%04X" % i, "type": "0x%02X" % typ, "source": os.path.relpath(src, ext),
                                     "map": bt_setup.map_label(mid) if mid is not None else None})
        if changed or (recompress == "all" and typ not in bx.RAW_ASSET_TYPES):
            enc = encode_asset(i, typ, new)
            if not changed and len(enc) > len(stored):
                stats["kept_larger"] += 1      # 'all' mode: Rare's stream is smaller, keep it so everything fits
                continue
            ent["stored"] = enc
            ent["changed"] = True
            ent["edited"] = changed
            stats["recompressed"] += 1

    used = sum(len(e["stored"]) for e in out)
    stats["area_bytes"] = budget
    stats["needed_before_squeeze"] = used
    if used > budget:
        used = free_asset_space(out, used, budget, stats)
    if used > budget:
        raise SystemExit("The assets need %d bytes but the asset area holds %d (%d over), even after packing "
                         "unchanged assets tighter. Make the edits smaller." % (used, budget, used - budget))
    stats["used_bytes"] = used
    stats["spare_bytes"] = budget - used

    # write the area and the table
    table = bytearray()
    area = bytearray()
    for e in out:
        table += struct.pack(">I", ((len(area) // 4) << 8) | e["type"])
        area += e["stored"]
    if len(table) // 4 != len(slots):
        raise AssertionError("asset table size changed")
    struct.pack_into(">II", rom, bx.ASSET_TABLE, len(slots), word1)
    rom[bx.ASSET_TABLE + 8:base] = table
    rom[base:base + budget] = bytes(area) + bytes(budget - len(area))
    return out


def free_asset_space(out, used, budget, stats):
    """Recompress unchanged assets whose zlib stream is smaller than Rare's. Returns the new total."""
    squeezed = stats.setdefault("squeezed", {"assets": 0, "bytes_freed": 0})
    for i, e in enumerate(out):
        if used <= budget:
            break
        if (not e["stored"] or e["changed"] or e["type"] in bx.RAW_ASSET_TYPES
                or (e["type"] == 0x1A and setup_map_id(i) is not None)):
            continue
        data = e["data"] if e["data"] is not None else decode_stored(i, e["type"], e["stored"])[0]
        new = encode_asset(i, e["type"], data)
        if len(new) < len(e["stored"]):
            used -= len(e["stored"]) - len(new)
            squeezed["bytes_freed"] += len(e["stored"]) - len(new)
            squeezed["assets"] += 1
            e["stored"], e["changed"] = new, True
    return used


# ---------------------------------------------------------------- code
def unrelocate(code, relocs, vram=bx.OVERLAY_VRAM):
    """Undo bt_extract's relocation to 0x80800000 (it ORs the load address into each target)."""
    code = bytearray(code)
    for rv in relocs:
        typ, off = rv & 3, rv & ~3
        if off + 4 > len(code):
            continue
        w = bx.be32(code, off)
        if typ == 0:
            w &= ~vram & 0xFFFFFFFF
        elif typ == 1:
            w &= ~((vram & 0x3FFFFFF) >> 2) & 0xFFFFFFFF
        elif typ == 2:
            w &= ~(vram >> 16) & 0xFFFFFFFF
        struct.pack_into(">I", code, off, w)
    return bytes(code)


def build_overlay(ov, new_code, idx, rom):
    """Splice new (relocated) code into the base overlay's contents and store it the game's way."""
    contents = bytearray(ov["contents"])
    hdr = bytearray(ov["header"])           # de-obfuscated header
    relocs = ov["relocs"]
    text, rodata, data = (bx.be16(hdr, k) * 16 for k in (0, 2, 4))
    if len(new_code) != text + rodata + data:
        raise SystemExit("overlay %s: code is %d bytes but its header says %d; section sizes can't change yet"
                         % (ov["name"], len(new_code), text + rodata + data))
    n_ent, n_rel, name_len = bx.be16(hdr, 8), bx.be16(hdr, 10), hdr[0xE]
    rel_off = 0x28 + 4 * n_ent + ((name_len + 3) & ~3)
    code_off = (rel_off + 2 * n_rel + 15) & ~15
    contents[code_off:code_off + len(new_code)] = unrelocate(new_code, relocs)
    flags = bx.be32(hdr, 0xC)
    if not flags & 0x80:
        return bytes(hdr) + bytes(contents)
    xor = bx.be32(rom, 0x40 + idx * 4) & 0xFFFF
    for r in range(n_rel):
        o = rel_off + 2 * r
        struct.pack_into(">H", contents, o, bx.be16(contents, o) ^ xor)
    c1, c2 = bx.bk_crc(contents)            # the CRC covers the contents as stored (relocations XORed)
    stored_hdr = bytearray(hdr)
    struct.pack_into(">I", stored_hdr, 0, bx.be32(hdr, 0) ^ c1)
    struct.pack_into(">I", stored_hdr, 8, bx.be32(hdr, 8) ^ c2)
    z = struct.pack(">H", len(contents) // 16) + deflate(contents)
    return bytes(stored_hdr) + z


def rebuild_code(rom, base_rom, ext, report, recompress="changed", untamper=False):
    bind = os.path.join(ext, "code", "bin")
    st = report.setdefault("code", {"changed": [], "missing_files": []})
    patched = {}

    def read(rel):
        if rel in patched:
            return patched[rel]
        p = os.path.join(bind, rel)
        if not os.path.exists(p):
            st["missing_files"].append(rel)
            return None
        return open(p, "rb").read()

    if untamper:
        # patch the code as it is read, so the extracted folder itself stays as it was
        import bt_untamper
        files = {}
        for f in bt_untamper.code_files_needed():
            rel = bt_untamper.rel_name(f)
            p = os.path.join(bind, rel)
            if os.path.exists(p):
                files[rel] = open(p, "rb").read()
        patched, rep = bt_untamper.patch_code_dict(base_rom, files, bt_untamper.load_relocs(ext))
        report["untamper"] = rep
        bad = [r for r in rep if r["status"].startswith("skipped")]
        if bad:
            raise SystemExit("--untamper: " + "; ".join("%s %s" % (r["check"], r["status"]) for r in bad))

    boot = read("boot.bin")
    if boot is not None and boot != base_rom[bx.BOOT_START:bx.BOOT_END]:
        if len(boot) != bx.BOOT_END - bx.BOOT_START:
            raise SystemExit("boot.bin must stay %d bytes" % (bx.BOOT_END - bx.BOOT_START))
        rom[bx.BOOT_START:bx.BOOT_END] = boot
        st["changed"].append("boot")

    # core1 and core2: two Rare zips back to back (.text, then .data/.rodata). The game inflates the second
    # from where the first stream ends, so they must stay contiguous; the pair has to fit the original range.
    for nm, s, e in (("core1", bx.CORE1_START, bx.CORE1_END), ("core2", bx.CORE2_START, bx.CORE2_END)):
        old_text, old_data, mid = bx.split_core(base_rom, s, e)
        stored = {"text": bytes(base_rom[s:mid]),
                  "data": bytes(base_rom[mid:mid + bx.rare_stream_len(base_rom, mid, e)])}
        news, changed = {}, []
        for part, old in (("text", old_text), ("data", old_data)):
            new = read("%s_%s.bin" % (nm, part))
            news[part] = old if new is None else new
            if news[part] != old:
                changed.append("%s_%s" % (nm, part))
        if not changed and recompress != "all":
            continue
        zs = {}
        for part, old in (("text", old_text), ("data", old_data)):
            if news[part] == old:
                zs[part] = stored[part]
                if recompress == "all":
                    z = rarezip(old)
                    if len(z) <= len(stored[part]):
                        zs[part] = z
                    else:
                        st.setdefault("kept_larger", []).append("%s_%s" % (nm, part))
            else:
                zs[part] = rarezip(news[part])
        room = e - s
        if len(zs["text"]) + len(zs["data"]) > room:
            # try other zlib settings on the changed parts until the pair fits
            for part in ("text", "data"):
                if news[part] != (old_text, old_data)[part == "data"]:
                    other = len(zs["data" if part == "text" else "text"])
                    zs[part] = rarezip_fit(news[part], room - other)
        blob = zs["text"] + zs["data"]
        if len(blob) > room:
            raise SystemExit("%s compresses to %d bytes but its ROM range holds %d" % (nm, len(blob), room))
        rom[s:e] = blob + bytes(room - len(blob))
        st["changed"].extend(changed)
        st.setdefault("core_bytes_spare", {})[nm] = room - len(blob)

    # overlays: rebuilt one by one, then the overlay area and table are laid out again
    meta = {}
    mp = os.path.join(ext, "code", "overlays.json")
    if os.path.exists(mp):
        meta = {o["index"]: o for o in json.load(open(mp))}
    T = bx.OVERLAY_TABLE
    tsize = bx.be32(base_rom, T)
    count = tsize // 4 - 1
    tab = [bx.be32(base_rom, T + 4 * i) for i in range(count + 1)]
    base_ovl = {ov["index"]: ov for ov in bx.extract_overlays(base_rom)}
    blobs = []
    n_changed = 0
    for idx in range(1, count + 1):
        stored = bytes(base_rom[T + tab[idx - 1]:T + tab[idx]])
        ov = base_ovl.get(idx)
        if ov is not None and idx in meta:
            rel = meta[idx]["file"][len("bin/"):]
            new = read(rel)
            if new is not None and (new != ov["code"] or recompress == "all"):
                stored = pad_to(build_overlay(ov, new, idx, base_rom), 4, b"\0")
                if new != ov["code"]:
                    st["changed"].append(rel)
                    n_changed += 1
        blobs.append(stored)
    area_end = len(rom)
    offs = [tsize]
    for b in blobs:
        offs.append(offs[-1] + len(b))
    if T + offs[-1] > area_end:
        raise SystemExit("overlays need %d bytes past the end of the ROM" % (T + offs[-1] - area_end))
    old_end = T + tab[-1]
    new_area = b"".join(struct.pack(">I", o) for o in offs) + b"".join(blobs)
    rom[T:T + len(new_area)] = new_area
    if T + len(new_area) < old_end:          # shrank: clear what is left of the old area
        rom[T + len(new_area):old_end] = b"\0" * (old_end - T - len(new_area))
    st["overlay_area_end"] = "0x%X" % (T + len(new_area))
    st["rom_bytes_free_after_overlays"] = area_end - (T + len(new_area))


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("rom", help="the base Banjo-Tooie (USA) ROM")
    ap.add_argument("extracted", help="directory written by bt_extract.py")
    ap.add_argument("out", help="z64 to write")
    ap.add_argument("--recompress", choices=("changed", "all"), default="changed",
                    help="compress only changed files (default), or every file, to test the compressor "
                         "('all' keeps Rare's stream where zlib's would be larger, so everything still fits)")
    ap.add_argument("--report", help="write a JSON report of what changed here")
    ap.add_argument("--untamper", action="store_true",
                    help="strip the game's anti-tamper checks and hidden map ids while rebuilding "
                         "(see bt_untamper.py --list)")
    a = ap.parse_args()

    base = bx.load_rom(a.rom)
    sha1 = hashlib.sha1(base).hexdigest()
    if sha1 != bx.USA_SHA1:
        print("WARNING: this is not the Banjo-Tooie USA ROM these offsets are for (sha1 %s)." % sha1)
    rom = bytearray(base)
    report = {"base_sha1": sha1}
    print("Assets ...")
    rebuild_assets(rom, a.extracted, report, a.recompress)
    print("Code ...")
    rebuild_code(rom, base, a.extracted, report, a.recompress, a.untamper)
    c1, c2 = fix_header_crc(rom)
    if len(rom) != len(base):
        raise AssertionError("ROM size changed")
    open(a.out, "wb").write(rom)

    out_sha1 = hashlib.sha1(rom).hexdigest()
    diff = sum(1 for x, y in zip(rom, base) if x != y) if out_sha1 != sha1 else 0
    report.update(out_sha1=out_sha1, header_crc="%08X %08X" % (c1, c2), identical_to_base=out_sha1 == sha1,
                  bytes_different_from_base=diff)
    ast, cst = report["assets"], report["code"]
    print("Changed assets: %d (%s)" % (len(ast["changed"]), ", ".join(
        (c["map"] or c["uid"]) for c in ast["changed"][:8]) + (" ..." if len(ast["changed"]) > 8 else "")))
    for r in report.get("untamper", []):
        print("Untamper %-24s %s" % (r["check"], r["status"]))
    print("Changed code: %d %s" % (len(cst["changed"]), ", ".join(cst["changed"][:8]) +
                                   (" ..." if len(cst["changed"]) > 8 else "")))
    if ast.get("squeezed"):
        print("Freed %(bytes_freed)d bytes by recompressing %(assets)d unchanged assets" % ast["squeezed"])
    if a.recompress == "all":
        print("Recompressed %d assets; kept Rare's stream for %d where zlib's is larger"
              % (ast["recompressed"], ast["kept_larger"]))
    print("Asset area: %d of %d bytes used, %d spare" % (ast["used_bytes"], ast["area_bytes"], ast["spare_bytes"]))
    if ast["missing_files"] or cst["missing_files"]:
        print("Not in the extracted folder, kept from the base ROM: %d assets, %d code files"
              % (ast["missing_files"], len(cst["missing_files"])))
    print("Header CRC %08X %08X" % (c1, c2))
    print("Wrote %s  sha1 %s  (%s)" % (a.out, out_sha1, "identical to the base ROM" if out_sha1 == sha1
                                        else "%d bytes differ from the base ROM" % diff))
    if a.report:
        json.dump(report, open(a.report, "w"), indent=1)


if __name__ == "__main__":
    main()
