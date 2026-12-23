#!/usr/bin/env python3
"""
bt_extract.py - extract every asset and code block from a Banjo-Tooie (USA) N64 ROM.

Usage:
    python3 bt_extract.py <rom.z64|.v64|.n64> <output dir> [--no-disasm] [--jobs N] [--setups-only]

What it writes (under <output dir>):
    rom_regions/        header, IPL3, boot build data, any unused tail of the ROM
    assets_raw/         every asset-table entry, decompressed, grouped by type (+ asset_table.json)
    setups/             every map's setup file (objects, static props, cameras, lights), see bt_setup.py
        bin/              decrypted, decompressed setup per map  (<map id>_<map name>.bin)
        json/             the same file decoded, every object with all its fields and offsets
        index.json        maps with their object counts
    images/             textures and sprites as PNG
        models/           textures embedded in models          (<model uid>_<n>[_<frame>].png)
        model_external/   shared textures that models point to (<asset uid>[_<frame>].png)
        sprites/          sprite frames                         (<uid>/frame_<n>.png)
        fonts/            font glyphs + one sheet per font      (<uid>/glyph_<n>.png, <uid>_sheet.png)
    audio/
        samples/          every sound-bank wave as 16-bit WAV (loop points in a 'smpl' chunk)
        soundbank.json    instruments, key maps, envelopes, which WAV each sound plays
        music_midi/       music sequences converted to Standard MIDI Files
        soundbank_raw/    the bank's ctl and tbl regions as stored
    code/
        bin/              decompressed boot, core1, core2 and all overlays (relocated to 0x80800000)
        asm/              MIPS disassembly of each segment (needs spimdisasm, see below)
        overlays.json     name, sizes, entry points and relocations of every overlay
    INDEX.md, index.json  what is where, with counts and anything that could not be converted

Requirements: Python 3.8+, numpy, Pillow.  Optional: spimdisasm (pip install spimdisasm) for asm/.

Format notes are based on the community's work: the Mr-Wiseguy/banjo-tooie decompilation (ROM layout,
code compression and overlay obfuscation) and andrewnakas/banjotooie-cleanroom (asset table, texture,
sprite, font and sound-bank layouts). Offsets are for the USA ROM (SHA-1 af1a89e12b638b8d82cc4c085c8e01d4cba03fb3).
"""
import argparse
import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import wave
import zlib
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bt_setup  # noqa: E402  (map setup files)

try:
    import numpy as np
    from PIL import Image
except ImportError:
    sys.exit("This script needs numpy and Pillow:  python3 -m pip install numpy pillow")

USA_SHA1 = "af1a89e12b638b8d82cc4c085c8e01d4cba03fb3"

# ---------------------------------------------------------------- ROM layout (USA v1.0)
ASSET_TABLE = 0x5180
ASSET_END = 0x1A14580
CTL_START, TBL_START, TBL_END = 0x1A14580, 0x1A46560, 0x1E29B60
# (the *_TEXT_END values are where the .data stream starts in the original ROM; a rebuilt ROM can
# differ, so split_core() finds it from the end of the .text stream)
CORE1_START, CORE1_TEXT_END, CORE1_END = 0x1E29B60, 0x1E3F718, 0x1E42550
CORE2_START, CORE2_TEXT_END, CORE2_END = 0x1E42550, 0x1E86C76, 0x1E899B0
OVERLAY_TABLE = 0x1E899B0
BOOT_START, BOOT_DATA, BOOT_RODATA, BOOT_END, BOOT_VRAM = 0x1000, 0x4E40, 0x4F00, 0x50E0, 0x80000400
CORE1_VRAM, CORE2_VRAM, OVERLAY_VRAM = 0x80012030, 0x800815C0, 0x80800000

ASSET_TYPE_DIRS = {
    0x04: None, 0x06: "animations_uncompressed", 0x07: "sprites_uncompressed", 0x10: "models",
    0x12: "tables_2048", 0x13: "binary_and_shared_textures", 0x16: "animations", 0x17: "sprites",
    0x18: "fonts", 0x19: "music_sequences", 0x1A: "setups_encrypted",
}
RAW_ASSET_TYPES = (0x04, 0x06, 0x07, 0x1A)     # stored without compression
EXT_TEXTURE_BASE = 0x1EF6                     # models with external textures index from this uid


def be16(b, o):
    return struct.unpack_from(">H", b, o)[0]


def be32(b, o):
    return struct.unpack_from(">I", b, o)[0]


def inflate_raw(b):
    d = zlib.decompressobj(-15)
    return d.decompress(bytes(b)) + d.flush()


def load_rom(path):
    rom = bytearray(open(path, "rb").read())
    magic = rom[:4]
    if magic == b"\x37\x80\x40\x12":            # .v64, byte-swapped 16-bit
        rom[0::2], rom[1::2] = rom[1::2], rom[0::2]
    elif magic == b"\x40\x12\x37\x80":          # .n64, little-endian 32-bit
        a = np.frombuffer(bytes(rom), ">u4").byteswap()
        rom = bytearray(a.tobytes())
    elif magic != b"\x80\x37\x12\x40":
        sys.exit("Not an N64 ROM (unknown header magic %s)" % magic.hex())
    return bytes(rom)


# ---------------------------------------------------------------- texture decoding
RGBA, YUV, CI, IA, I = range(5)
B4, B8, B16, B32 = range(4)
BITS = {B4: 4, B8: 8, B16: 16, B32: 32}
FMT_NAME = {RGBA: "RGBA", YUV: "YUV", CI: "CI", IA: "IA", I: "I"}


def _nibbles(b, n):
    a = np.frombuffer(b, np.uint8)
    out = np.empty(len(a) * 2, np.uint8)
    out[0::2] = a >> 4
    out[1::2] = a & 15
    return out[:n]


def decode_texels(data, w, h, fmt, siz, palette=None):
    """N64 texels -> (h, w, 4) uint8 RGBA."""
    n = w * h
    need = (n * BITS[siz] + 7) // 8
    data = bytes(data[:need]).ljust(need, b"\0")
    out = np.zeros((n, 4), np.uint8)
    if fmt == RGBA and siz == B16:
        v = np.frombuffer(data, ">u2").astype(np.int32)
        out[:, 0] = ((v >> 11) & 31) * 255 // 31
        out[:, 1] = ((v >> 6) & 31) * 255 // 31
        out[:, 2] = ((v >> 1) & 31) * 255 // 31
        out[:, 3] = (v & 1) * 255
    elif fmt == RGBA and siz == B32:
        out[:] = np.frombuffer(data, np.uint8).reshape(n, 4)
    elif fmt == IA and siz == B16:
        v = np.frombuffer(data, np.uint8).reshape(n, 2)
        out[:, 0] = out[:, 1] = out[:, 2] = v[:, 0]
        out[:, 3] = v[:, 1]
    elif fmt == IA and siz == B8:
        v = np.frombuffer(data, np.uint8).astype(np.int32)
        out[:, 0] = out[:, 1] = out[:, 2] = (v >> 4) * 17
        out[:, 3] = (v & 15) * 17
    elif fmt == IA and siz == B4:
        v = _nibbles(data, n).astype(np.int32)
        out[:, 0] = out[:, 1] = out[:, 2] = (v >> 1) * 255 // 7
        out[:, 3] = (v & 1) * 255
    elif fmt == I and siz == B8:
        v = np.frombuffer(data, np.uint8)
        out[:, 0] = out[:, 1] = out[:, 2] = out[:, 3] = v
    elif fmt == I and siz == B4:
        v = _nibbles(data, n) * 17
        out[:, 0] = out[:, 1] = out[:, 2] = out[:, 3] = v
    elif fmt == CI:
        idx = np.frombuffer(data, np.uint8) if siz == B8 else _nibbles(data, n)
        if palette is None:
            out[:, 0] = out[:, 1] = out[:, 2] = idx
            out[:, 3] = 255
        else:
            pal = np.asarray(palette, np.uint8)
            idx = np.minimum(idx, len(pal) - 1)
            out[:] = pal[idx]
    else:
        raise ValueError("unsupported texture format %d/%d" % (fmt, siz))
    return out.reshape(h, w, 4)


def decode_palette(b):
    n = len(b) // 2
    return decode_texels(b, n, 1, RGBA, B16)[0]


def save_png(path, rgba):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    Image.fromarray(np.ascontiguousarray(rgba), "RGBA").save(path, optimize=False)


# model texture list types
MODEL_TEX = {1: (CI, B4), 2: (CI, B8), 4: (RGBA, B16), 8: (RGBA, B32), 0x10: (IA, B8)}


def tex_list(d):
    """Model texture list -> (flags, inline data base, inline size, [(offset|ext index, type, w, h)])."""
    if len(d) < 0x38 or be32(d, 0) != 0xB:
        return 0, 0, 0, []
    tl = be16(d, 8)
    if not tl or tl + 8 > len(d):
        return 0, 0, 0, []
    size, cnt, flags = be32(d, tl), be16(d, tl + 4), be16(d, tl + 6)
    if tl + 8 + 8 * cnt > len(d):
        return 0, 0, 0, []
    infos = [struct.unpack_from(">IHBB", d, tl + 8 + 8 * i) for i in range(cnt)]
    return flags, tl + 8 + 8 * cnt, size - 8 - 8 * cnt, infos


def texture_frames(typ, w, h, start, total):
    """Regions (one per stacked frame) of a model texture slot of `total` bytes at `start`."""
    fs = MODEL_TEX.get(typ & 0xFF)
    if fs is None:
        return []
    w, h = w or 256, h or 256
    fmt, siz = fs
    paln = (0x20 if siz == B4 else 0x200) if fmt == CI else 0
    unit = lambda fh: paln + w * fh * BITS[siz] // 8
    n, fh = 1, h
    if unit(h) != total and not (typ & 0x8000):      # stacked animation frames, each with its palette
        k = h
        while k >= 4:
            if h % k == 0 and total % unit(k) == 0:
                n, fh = total // unit(k), k
                break
            k //= 2
    out = []
    for f in range(n):
        p = start + f * unit(fh)
        plen = w * fh * BITS[siz] // 8
        if p + paln + plen > start + total:
            break
        out.append({"fmt": fmt, "siz": siz, "w": w, "h": fh, "pal": (p, paln) if paln else None,
                    "pix": (p + paln, plen)})
    return out


def region_rgba(d, r):
    pal = None
    if r.get("pal"):
        po, pn = r["pal"]
        pal = decode_palette(d[po:po + pn])
    return decode_texels(d[r["pix"][0]:r["pix"][0] + r["pix"][1]], r["w"], r["h"], r["fmt"], r["siz"], pal)


def sprite_chunks(d):
    """Sprite -> {frame: [chunk regions with x, y placement]} (layout from its F3DEX2 display list)."""
    if len(d) < 0x20:
        return {}
    n = be16(d, 0)
    po, vo, go = (0x1C + 12 * n + 7) & ~7, be32(d, 0x14), be32(d, 0x18)
    if not go or go >= len(d):                       # no display list: one plain image after the header
        fmt = {0x400: (RGBA, B16), 0x800: (RGBA, B32), 0x40: (I, B8), 0x20: (I, B4),
               0x200: (IA, B8), 0x100: (IA, B4)}.get(be16(d, 2))
        w, h = be16(d, 8), be16(d, 10)
        if fmt is None or not w or not h or po + w * h * BITS[fmt[1]] // 8 > len(d):
            return {}
        return {0: [{"fmt": fmt[0], "siz": fmt[1], "w": w, "h": h, "pal": None,
                     "pix": (po, w * h * BITS[fmt[1]] // 8), "x": 0, "y": 0}]}
    ng = (len(d) - go) // 8
    if 0x1C + 12 * n > len(d):
        return {}
    starts = [be16(d, 0x20 + 12 * f) for f in range(n)] + [ng]
    frames = {}
    for f in range(n):
        pal = timg = cur = None
        vbase = 0
        chunks = []
        for i in range(starts[f], min(starts[f + 1], ng)):
            w0, w1 = struct.unpack_from(">II", d, go + 8 * i)
            op = w0 >> 24
            if op == 0xFD:
                timg = w1 & 0xFFFFFF
            elif op == 0xF0 and timg is not None:      # LOADTLUT
                pal = (po + timg, (((w1 >> 14) & 0x3FF) + 1) * 2)
            elif op == 0xF5 and (w1 >> 24) & 7 == 0 and timg is not None:
                cur = {"fmt": (w0 >> 21) & 7, "siz": (w0 >> 19) & 3, "off": po + timg}
            elif op == 0xF2 and cur is not None:
                cur["w"] = ((w1 >> 12) & 0xFFF) // 4 + 1
                cur["h"] = (w1 & 0xFFF) // 4 + 1
            elif op == 0x01:
                vbase = (w1 & 0xFFFFFF) // 16
            elif op in (0x05, 0x06) and cur is not None and "w" in cur:
                xs, ys = [], []
                for k in range(4):
                    if vo + 16 * (vbase + k) + 4 > len(d):
                        break
                    x, y = struct.unpack_from(">hh", d, vo + 16 * (vbase + k))
                    xs.append(x)
                    ys.append(y)
                if xs:
                    c = dict(cur, vx=(min(xs), max(xs)), vy=(min(ys), max(ys)))
                    c["pal"] = pal if c["fmt"] == CI else None
                    chunks.append(c)
                cur = None
        if not chunks:
            continue
        sx = sorted((c["vx"][1] - c["vx"][0]) / c["w"] for c in chunks if c["vx"][1] > c["vx"][0])
        sy = sorted((c["vy"][1] - c["vy"][0]) / c["h"] for c in chunks if c["vy"][1] > c["vy"][0])
        ux = sx[len(sx) // 2] if sx else 1.0
        uy = sy[len(sy) // 2] if sy else 1.0
        x0 = min(c["vx"][0] for c in chunks)
        y1 = max(c["vy"][1] for c in chunks)
        out = []
        for c in chunks:
            if c["siz"] not in BITS or c["fmt"] > I:
                continue
            nb = (c["w"] * c["h"] * BITS[c["siz"]] + 7) // 8
            if c["off"] + nb > len(d):
                continue
            out.append({"fmt": c["fmt"], "siz": c["siz"], "w": c["w"], "h": c["h"], "pal": c["pal"],
                        "pix": (c["off"], nb), "x": int(round((c["vx"][0] - x0) / ux)),
                        "y": int(round((y1 - c["vy"][1]) / uy))})
        if out:
            frames[f] = out
    return frames


def compose(d, chunks):
    fw = max(c["x"] + c["w"] for c in chunks)
    fh = max(c["y"] + c["h"] for c in chunks)
    img = np.zeros((fh, fw, 4), np.uint8)
    for c in chunks:
        x, y = max(0, c["x"]), max(0, c["y"])
        t = region_rgba(d, c)[: fh - y, : fw - x]
        img[y:y + t.shape[0], x:x + t.shape[1]] = t
    return img


def font_glyphs(d):
    n, form, cw, ch = struct.unpack_from(">HHHH", d, 0)
    base = be32(d, 8)
    out = []
    for i in range(n):
        if 12 + 8 * i + 8 > len(d):
            break
        w, h, a, b, off = struct.unpack_from(">BBBBI", d, 12 + 8 * i)
        if w and h and base + off + w * h <= len(d):
            out.append((i, w, h, decode_texels(d[base + off:base + off + w * h], w, h, IA if form == 0x100 else I, B8)))
    return out


# ---------------------------------------------------------------- audio: VADPCM sound bank
def adpcm_table(book, order, npred):
    """Expand a VADPCM codebook into per-predictor 8 x (order + 8) matrices."""
    tabs = []
    for p in range(npred):
        t = [[0] * (order + 8) for _ in range(8)]
        for j in range(order):
            for k in range(8):
                t[k][j] = book[p * order * 8 + j * 8 + k]
        for k in range(1, 8):
            t[k][order] = t[k - 1][order - 1]
        t[0][order] = 2048
        for k in range(1, 8):
            for j in range(8):
                t[j][k + order] = 0 if j < k else t[j - k][order]
        tabs.append(t)
    return tabs


def adpcm_decode(data, book, order, npred):
    tabs = adpcm_table(book, order, npred)
    out = []
    state = [0] * order
    for f in range(0, len(data) - 8, 9):
        hdr = data[f]
        scale, pred = 1 << (hdr >> 4), hdr & 15
        if pred >= npred:
            pred = 0
        t = tabs[pred]
        nib = []
        for b in data[f + 1:f + 9]:
            hi, lo = b >> 4, b & 15
            nib.append((hi - 16 if hi >= 8 else hi) * scale)
            nib.append((lo - 16 if lo >= 8 else lo) * scale)
        for g in range(2):
            vec = state + nib[g * 8:g * 8 + 8]
            grp = []
            for i in range(8):
                row = t[i]
                acc = 0
                for k in range(order + 8):
                    acc += row[k] * vec[k]
                v = acc >> 11                       # floor division by 2048, as the SDK does
                grp.append(-32768 if v < -32768 else 32767 if v > 32767 else v)
            out.extend(grp)
            state = grp[8 - order:]
    return out


def write_wav(path, pcm, rate, loop=None):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack("<%dh" % len(pcm), *pcm))
    data = bytearray(buf.getvalue())
    if loop:                                        # 'smpl' chunk so samplers see the loop
        st, en, cnt = loop
        smpl = struct.pack("<9I", 0, 0, int(1e9 / rate), 60, 0, 0, 0, 1, 0)
        smpl += struct.pack("<6I", 0, 0, st, max(st, en - 1), 0, 0 if cnt == 0xFFFFFFFF else cnt)
        data += b"smpl" + struct.pack("<I", len(smpl)) + smpl
        struct.pack_into("<I", data, 4, len(data) - 8)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "wb").write(data)


def soundbank_layout(ctl):
    ninst, _, rate = struct.unpack_from(">HHI", ctl, 0)
    insts, nsnd = [], 0
    for i in range(ninst):
        f = struct.unpack_from(">12BhHH", ctl, 8 + 18 * i)
        insts.append({"index": i, "volume": f[0], "pan": f[1], "priority": f[2], "flags": f[3],
                      "tremolo": list(f[4:8]), "vibrato": list(f[8:12]), "bend_range": f[12],
                      "sound_count": f[13], "first_sound": f[14]})
        nsnd = max(nsnd, f[13] + f[14])
    s0 = 8 + 18 * ninst
    sounds = []
    for s in range(nsnd):
        o = s0 + 216 * s
        if o + 216 > len(ctl):
            break
        att, dec, rel = struct.unpack_from(">iii", ctl, o + 2)
        avol, dvol = ctl[o + 14], ctl[o + 15]
        km = list(ctl[o + 18:o + 24])
        base, ln, lst, len_, lcnt = struct.unpack_from(">5I", ctl, o + 26)
        order = struct.unpack_from(">i", ctl, o + 78)[0]
        npred = struct.unpack_from(">i", ctl, o + 210)[0]
        sounds.append({"index": s, "attack_us": att, "decay_us": dec, "release_us": rel,
                       "attack_volume": avol, "decay_volume": dvol,
                       "keymap": {"vel_min": km[0], "vel_max": km[1], "key_min": km[2], "key_max": km[3],
                                  "key_base": km[4], "detune": km[5] - 256 if km[5] > 127 else km[5]},
                       "wave_offset": base, "wave_length": ln, "loop": [lst, len_, lcnt],
                       "order": order, "npred": npred, "_rec": o,
                       "sample_pan": ctl[o + 214], "sample_volume": ctl[o + 215]})
    return rate, insts, sounds


def _decode_wave_job(args):
    path, data, book, order, npred, rate, loop = args
    pcm = adpcm_decode(data, book, order, npred)
    write_wav(path, pcm, rate, loop)
    return len(pcm)


# ---------------------------------------------------------------- audio: music sequences -> MIDI
class SeqTrack:
    """Byte reader for libultra compressed-MIDI tracks: 0xFE hi lo len repeats earlier bytes."""

    def __init__(self, d, pos, end):
        self.d, self.p, self.end = d, pos, end
        self.bu = 0
        self.bulen = 0

    def byte(self):
        if self.bulen:
            b = self.d[self.bu]
            self.bu += 1
            self.bulen -= 1
            return b
        if self.p >= self.end:
            raise EOFError
        b = self.d[self.p]
        self.p += 1
        if b == 0xFE:
            nb = self.d[self.p]
            self.p += 1
            if nb != 0xFE:
                back = (nb << 8) | self.d[self.p]
                ln = self.d[self.p + 1]
                self.p += 2
                self.bu = self.p - (back + 4)
                if self.bu < 0 or ln == 0:
                    raise ValueError("bad back-reference")
                self.bulen = ln
                b = self.d[self.bu]
                self.bu += 1
                self.bulen -= 1
        return b

    def varlen(self):
        v = self.byte()
        if v & 0x80:
            v &= 0x7F
            while True:
                c = self.byte()
                v = (v << 7) + (c & 0x7F)
                if not c & 0x80:
                    break
        return v


def parse_track(d, start, end, max_events=400000, first_status=0):
    """-> list of (abs tick, midi bytes) and a status string. first_status is the running status a
    track starts with (some tracks open with a bare note, which reads as note-on on the track's channel)."""
    tr = SeqTrack(d, start, end)
    ev, t, last = [], 0, first_status
    try:
        t += tr.varlen()
        for _ in range(max_events):
            st = tr.byte()
            if st == 0xFF:
                typ = tr.byte()
                if typ == 0x51:
                    b = bytes(tr.byte() for _ in range(3))
                    ev.append((t, b"\xFF\x51\x03" + b))
                elif typ == 0x2F:
                    return ev, "ok", t
                elif typ == 0x2E:                    # loop start
                    a, b = tr.byte(), tr.byte()
                    ev.append((t, b"\xFF\x06\x09loopStart"))
                elif typ == 0x2D:                    # loop end: count, current, u32 offset back
                    cnt = tr.byte()
                    tr.byte()
                    for _ in range(4):
                        tr.byte()
                    txt = ("loopEnd x%d" % cnt if cnt != 0xFF else "loopEnd forever").encode()
                    ev.append((t, b"\xFF\x06" + bytes([len(txt)]) + txt))
                else:
                    return ev, "unknown meta 0x%02X" % typ, t
                # running status survives meta events, as in libultra's cseq reader
            else:
                if 0xF8 <= st <= 0xFE:                 # one-byte real-time message: no data, skip it
                    t += tr.varlen()
                    continue
                if st & 0x80:
                    status, b1, last = st, tr.byte(), st
                else:
                    if not last:
                        return ev, "data byte without status", t
                    status, b1 = last, st
                kind = status & 0xF0
                if kind in (0xC0, 0xD0):
                    ev.append((t, bytes([status, b1 & 0x7F])))
                elif kind == 0xF0:
                    return ev, "system event 0x%02X" % status, t
                else:
                    b2 = tr.byte()
                    if kind == 0x90:
                        dur = tr.varlen()
                        ev.append((t, bytes([status, b1 & 0x7F, b2 & 0x7F])))
                        ev.append((t + dur, bytes([0x80 | (status & 15), b1 & 0x7F, 0])))
                    else:
                        ev.append((t, bytes([status, b1 & 0x7F, b2 & 0x7F])))
            t += tr.varlen()
        return ev, "too many events", t
    except (EOFError, IndexError):
        return ev, "ran past end of track", t
    except ValueError as e:
        return ev, str(e), t


def _vlq(v):
    out = [v & 0x7F]
    v >>= 7
    while v:
        out.append((v & 0x7F) | 0x80)
        v >>= 7
    return bytes(reversed(out))


def sequence_to_midi(d):
    """Banjo-Tooie sequence (u32 division, u32 track count, u32 track offsets, compressed-MIDI tracks)
    -> (SMF bytes or None, per-track status list)."""
    if len(d) < 8:
        return None, ["too short"]
    div, nt = be32(d, 0), be32(d, 4)
    if not (0 < nt <= 64) or 8 + 4 * nt > len(d) or not (0 < div < 0x8000):
        return None, ["unrecognised header"]
    offs = [be32(d, 8 + 4 * i) for i in range(nt)]
    bounds = sorted(set(offs + [len(d)]))
    chunks, status = [], []
    for o in offs:
        end = next((b for b in bounds if b > o), len(d))
        if o >= len(d):
            status.append("offset past end")
            continue
        ev, st, tend = parse_track(d, o, len(d))
        if st == "data byte without status" and not ev:
            ev, st, tend = parse_track(d, o, len(d), first_status=0x90 | (len(status) & 15))
        status.append(st)
        if st == "ok":                              # a note cannot outlast its track's end-of-track
            ev = [(min(tk, tend), b) for tk, b in ev]
        ev.sort(key=lambda e: (e[0], 0 if e[1][0] & 0xF0 == 0x80 else 1))
        body = bytearray()
        now = 0
        for tick, b in ev:
            body += _vlq(tick - now) + b
            now = tick
        body += _vlq(max(0, tend - now)) + b"\xFF\x2F\x00"
        chunks.append(b"MTrk" + struct.pack(">I", len(body)) + bytes(body))
    smf = b"MThd" + struct.pack(">IHHH", 6, 1, len(chunks), div) + b"".join(chunks)
    return smf, status


# ---------------------------------------------------------------- code: cores and overlays
def bk_crc(b):
    c1 = c2 = 0
    for x in b:
        c1 = (c1 + x) & 0xFFFFFFFF
        c2 = (c2 ^ (x << (c1 & 0x17))) & 0xFFFFFFFF
    return c1, c2


def decompress_core(rom, start, end):
    size = be16(rom, start) * 16
    return inflate_raw(rom[start + 2:end])[:size]


def rare_stream_len(rom, start, end):
    """Length in bytes (2-byte header included) of the Rare zip that starts at `start`."""
    d = zlib.decompressobj(-15)
    d.decompress(bytes(rom[start + 2:end]))
    return end - start - len(d.unused_data)


def split_core(rom, start, end):
    """core1 and core2 are two Rare zips back to back: .text, then .data/.rodata straight after it
    (the game inflates both from one buffer, so the second starts where the first stream ends).
    Returns (text, data, ROM offset where the data stream starts)."""
    mid = start + rare_stream_len(rom, start, end)
    return decompress_core(rom, start, mid), decompress_core(rom, mid, end), mid


def extract_overlays(rom):
    """Decompress, de-obfuscate and relocate (to 0x80800000) every overlay. Yields dicts."""
    table_size = be32(rom, OVERLAY_TABLE)
    count = table_size // 4 - 1
    table = [be32(rom, OVERLAY_TABLE + 4 * i) for i in range(count + 1)]
    for idx in range(1, count + 1):
        start, end = table[idx - 1], table[idx]
        if start == end:
            continue
        rs = OVERLAY_TABLE + start
        hdr = bytearray(rom[rs:rs + 0x10])
        flags = be32(hdr, 0xC)
        if flags & 0x80:
            dsize = be16(rom, rs + 0x10) * 16
            contents = bytearray(inflate_raw(rom[rs + 0x12:OVERLAY_TABLE + end])[:dsize])
            contents += bytes(dsize - len(contents))
            c1, c2 = bk_crc(contents)
            struct.pack_into(">I", hdr, 0, be32(hdr, 0) ^ c1)
            struct.pack_into(">I", hdr, 8, be32(hdr, 8) ^ c2)
            xor = be32(rom, 0x40 + idx * 4) & 0xFFFF
            undo = True
        else:
            contents = bytearray(rom[rs + 0x10:OVERLAY_TABLE + end])
            undo = False
        text, rodata, data, bss = (be16(hdr, k) * 16 for k in (0, 2, 4, 6))
        n_ent, n_rel = be16(hdr, 8), be16(hdr, 10)
        name_len = hdr[0xE]
        ent_off = 0x28
        name_off = ent_off + 4 * n_ent
        name = bytes(contents[name_off:name_off + name_len]).split(b"\0")[0].decode("ascii", "replace")
        rel_off = name_off + ((name_len + 3) & ~3)
        if undo:
            for r in range(n_rel):
                o = rel_off + 2 * r
                struct.pack_into(">H", contents, o, be16(contents, o) ^ xor)
        relocs = [be16(contents, rel_off + 2 * r) for r in range(n_rel)]
        code_off = (rel_off + 2 * n_rel + 15) & ~15
        entry = [be32(contents, ent_off + 4 * i) for i in range(n_ent)]
        code = bytearray(contents[code_off:])
        # apply relocations so the code reads as if loaded at OVERLAY_VRAM
        kinds = Counter()
        for rv in relocs:
            typ, off = rv & 3, rv & ~3
            if off + 4 > len(code):
                continue
            w = be32(code, off)
            if typ == 0:
                w = (w | OVERLAY_VRAM) & 0xFFFFFFFF
            elif typ == 1:
                w |= (OVERLAY_VRAM & 0x3FFFFFF) >> 2
            elif typ == 2:
                w |= OVERLAY_VRAM >> 16
            struct.pack_into(">I", code, off, w)
            kinds[("R_MIPS_32", "R_MIPS_26", "R_MIPS_HI16", "R_MIPS_LO16")[typ]] += 1
        yield {"index": idx, "name": name or "overlay_%03d" % idx, "rom_offset": rs, "compressed": bool(flags & 0x80),
               "text_size": text, "rodata_size": rodata, "data_size": data, "bss_size": bss,
               "entrypoints": ["0x%08X" % (OVERLAY_VRAM + e) for e in entry],
               "relocs": relocs, "reloc_counts": dict(kinds), "code": bytes(code[:text + rodata + data]),
               "header": bytes(hdr), "contents": bytes(contents)}


def _disasm_job(args):
    binpath, outdir, vram, text_end, data_end, entry_syms = args
    os.makedirs(outdir, exist_ok=True)
    cmd = [sys.executable, "-m", "spimdisasm", "singleFileDisasm", binpath, outdir, "--vram", hex(vram),
           "--start", "0", "--end", hex(text_end), "--no-write-binary", "--asm-comments"]
    if data_end > text_end:
        cmd += ["--data-start", hex(text_end), "--data-end", hex(data_end), "--data-output", outdir]
    if entry_syms:
        symf = os.path.join(outdir, "_symbols.txt")
        with open(symf, "w") as f:
            for nm, addr in entry_syms:
                f.write("%s = 0x%08X; // type:func\n" % (nm, addr))
        cmd += ["--symbol-addrs", symf]
    r = subprocess.run(cmd, capture_output=True, text=True)
    n = sum(len(fs) for _, _, fs in os.walk(outdir))
    return r.returncode, n, r.stderr[-400:]


def have_spimdisasm():
    try:
        import spimdisasm  # noqa: F401
        return True
    except ImportError:
        return False


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("rom")
    ap.add_argument("out")
    ap.add_argument("--no-disasm", action="store_true", help="skip MIPS disassembly")
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 2)
    ap.add_argument("--setups-only", action="store_true", help="write only assets_raw/ and setups/")
    a = ap.parse_args()

    rom = load_rom(a.rom)
    sha1 = hashlib.sha1(rom).hexdigest()
    title = rom[0x20:0x34].decode("ascii", "replace").strip()
    code = rom[0x3B:0x3F].decode("ascii", "replace")
    print("ROM: %s [%s] sha1 %s" % (title, code, sha1))
    if sha1 != USA_SHA1:
        print("WARNING: this is not the Banjo-Tooie USA ROM this script was written for; offsets may be wrong.")
    out = a.out
    os.makedirs(out, exist_ok=True)
    report = {"rom": {"title": title, "game_code": code, "sha1": sha1, "size": len(rom)}, "counts": {}, "problems": []}
    counts = report["counts"]
    problems = report["problems"]

    # ---- ROM regions that are not assets or code
    rd = os.path.join(out, "rom_regions")
    os.makedirs(rd, exist_ok=True)
    open(os.path.join(rd, "header_0x0000.bin"), "wb").write(rom[:0x40])
    open(os.path.join(rd, "ipl3_bootcode_0x0040.bin"), "wb").write(rom[0x40:0x1000])
    open(os.path.join(rd, "build_data_0x50E0.bin"), "wb").write(rom[0x50E0:ASSET_TABLE])
    ovl_tab_size = be32(rom, OVERLAY_TABLE)
    ovl_end = OVERLAY_TABLE + be32(rom, OVERLAY_TABLE + ovl_tab_size - 4)
    tail = rom[ovl_end:]
    tail_nz = len(tail.rstrip(b"\0").rstrip(b"\xff"))
    if tail_nz:
        open(os.path.join(rd, "after_overlays_0x%X.bin" % ovl_end), "wb").write(tail)
    report["rom"]["unused_tail"] = {"start": "0x%X" % ovl_end, "length": len(tail), "non_padding_bytes": tail_nz}

    # ---- asset table
    print("Asset table ...")
    n = be32(rom, ASSET_TABLE)
    ents = struct.unpack_from(">%dI" % n, rom, ASSET_TABLE + 8)
    base = ASSET_TABLE + 8 + 4 * n
    assets = {}
    table = []
    raw_dir = os.path.join(out, "assets_raw")
    type_counts = Counter()
    for i in range(n):
        o = (ents[i] >> 8) * 4
        e = (ents[i + 1] >> 8) * 4 if i + 1 < n else o
        typ = ents[i] & 0xFF
        stored = rom[base + o:base + e]
        if not stored:
            type_counts["empty slot"] += 1
            continue
        sub = ASSET_TYPE_DIRS.get(typ) or "type_%02X" % typ
        try:
            data = bytes(stored) if typ in RAW_ASSET_TYPES else inflate_raw(stored[2:])
        except zlib.error as ex:
            problems.append("asset %04X type 0x%02X: could not inflate (%s); stored bytes kept" % (i, typ, ex))
            data, sub = bytes(stored), "undecompressable"
        p = os.path.join(sub, "%04X.bin" % i)
        os.makedirs(os.path.join(raw_dir, sub), exist_ok=True)
        open(os.path.join(raw_dir, p), "wb").write(data)
        assets[i] = (typ, data)
        type_counts[sub] += 1
        table.append({"uid": "%04X" % i, "type": "0x%02X" % typ, "stored_size": len(stored), "size": len(data), "file": p})
    json.dump(table, open(os.path.join(raw_dir, "asset_table.json"), "w"), indent=1)
    counts["asset_table_slots"] = n
    counts["assets"] = dict(type_counts)

    # ---- map setups
    print("Map setups ...")
    counts["setups"] = bt_setup.export_setups(assets, out, problems)
    if a.setups_only:
        json.dump(report, open(os.path.join(out, "index.json"), "w"), indent=1)
        write_index_md(out, report)
        print(json.dumps(counts, indent=1))
        print("%d problems noted in INDEX.md" % len(problems))
        return

    # ---- images
    print("Images ...")
    img = os.path.join(out, "images")
    ic = Counter()
    ext_info = {}
    for uid, (typ, d) in assets.items():
        if typ != 0x10:
            continue
        flags, ibase, isize, infos = tex_list(d)
        if not infos:
            continue
        if flags & 0x100:
            for off, t, w, h in infos:
                ext_info.setdefault(EXT_TEXTURE_BASE + off, (t, w, h))
            continue
        offs = sorted(set(x[0] for x in infos)) + [isize]
        for k, (off, t, w, h) in enumerate(infos):
            nxt = min([x for x in offs if x > off] or [isize])
            frames = texture_frames(t, w, h, ibase + off, nxt - off)
            if not frames:
                ic["model texture skipped (unknown type)"] += 1
                problems.append("model %04X texture %d: unknown texture type 0x%X" % (uid, k, t))
            for f, r in enumerate(frames):
                nm = "%04X_%02d%s.png" % (uid, k, "_%d" % f if len(frames) > 1 else "")
                try:
                    save_png(os.path.join(img, "models", nm), region_rgba(d, r))
                    ic["model textures"] += 1
                except Exception as ex:
                    problems.append("model %04X texture %d: %s" % (uid, k, ex))
    for uid, (t, w, h) in sorted(ext_info.items()):
        if uid not in assets:
            problems.append("shared texture %04X referenced by a model is missing" % uid)
            continue
        d = assets[uid][1]
        frames = texture_frames(t, w, h, 0, len(d))
        for f, r in enumerate(frames):
            save_png(os.path.join(img, "model_external", "%04X%s.png" % (uid, "_%d" % f if len(frames) > 1 else "")),
                     region_rgba(d, r))
            ic["shared model textures"] += 1
    for uid, (typ, d) in assets.items():
        if typ not in (0x17, 0x07):
            continue
        try:
            frames = sprite_chunks(d)
        except Exception as ex:
            frames = {}
            problems.append("sprite %04X: %s" % (uid, ex))
        if not frames:
            ic["sprites not decoded"] += 1
            problems.append("sprite %04X: layout not recognised; raw asset kept" % uid)
            continue
        ic["sprites"] += 1
        for f, chunks in frames.items():
            save_png(os.path.join(img, "sprites", "%04X" % uid, "frame_%02d.png" % f), compose(d, chunks))
            ic["sprite frames"] += 1
    for uid, (typ, d) in assets.items():
        if typ != 0x18:
            continue
        gl = font_glyphs(d)
        for i, w, h, px in gl:
            save_png(os.path.join(img, "fonts", "%04X" % uid, "glyph_%03d.png" % i), px)
        if gl:
            cw = max(g[1] for g in gl) + 2
            chh = max(g[2] for g in gl) + 2
            cols = 16
            sheet = np.zeros((chh * ((len(gl) + cols - 1) // cols), cw * cols, 4), np.uint8)
            for k, (i, w, h, px) in enumerate(gl):
                y, x = (k // cols) * chh, (k % cols) * cw
                sheet[y:y + h, x:x + w] = px
            save_png(os.path.join(img, "fonts", "%04X_sheet.png" % uid), sheet)
        ic["fonts"] += 1
        ic["font glyphs"] += len(gl)
    unref13 = sum(1 for u, (t, _) in assets.items() if t == 0x13 and u not in ext_info)
    counts["images"] = dict(ic)
    counts["type 0x13 assets that are not textures (level setups and other data, raw only)"] = unref13

    # ---- sound bank
    print("Sound bank ...")
    aud = os.path.join(out, "audio")
    os.makedirs(os.path.join(aud, "soundbank_raw"), exist_ok=True)
    ctl, tbl = rom[CTL_START:TBL_START], rom[TBL_START:TBL_END]
    open(os.path.join(aud, "soundbank_raw", "bank.ctl"), "wb").write(ctl)
    open(os.path.join(aud, "soundbank_raw", "bank.tbl"), "wb").write(tbl)
    rate, insts, sounds = soundbank_layout(ctl)
    waves = {}
    for s in sounds:
        waves.setdefault((s["wave_offset"], s["wave_length"]), []).append(s)
    jobs = []
    for (wo, wl), ss in sorted(waves.items()):
        s = ss[0]
        rec = s["_rec"]
        book = list(struct.unpack_from(">%dh" % (16 * s["npred"]), ctl, rec + 82)) if 0 < s["npred"] <= 8 else []
        if s["order"] != 2 or not book or wo + wl > len(tbl):
            problems.append("sound wave at tbl 0x%X: unexpected codec parameters; skipped" % wo)
            continue
        looped = next((x for x in ss if x["loop"][2]), None)
        loop = tuple(looped["loop"]) if looped else None
        fn = "wave_%06X.wav" % wo
        for x in ss:
            x["wav"] = "samples/" + fn
        jobs.append((os.path.join(aud, "samples", fn), bytes(tbl[wo:wo + wl // 9 * 9]), book, 2, s["npred"], rate, loop))
    for i in insts:
        for s in sounds[i["first_sound"]:i["first_sound"] + i["sound_count"]]:
            s["instrument"] = i["index"]
    nsamples = 0
    if a.jobs > 1:
        from multiprocessing import Pool
        with Pool(a.jobs) as pool:
            nsamples = sum(pool.map(_decode_wave_job, jobs, chunksize=8))
    else:
        nsamples = sum(map(_decode_wave_job, jobs))
    for s in sounds:
        s.pop("_rec", None)
    json.dump({"sample_rate": rate, "instruments": insts, "sounds": sounds,
               "note": "Instrument 0 holds the sound effects; the others are music instruments."},
              open(os.path.join(aud, "soundbank.json"), "w"), indent=1)
    counts["audio"] = {"instruments": len(insts), "sounds": len(sounds), "wav_files": len(jobs),
                       "sample_rate": rate, "total_seconds": round(nsamples / rate, 1)}

    # ---- music
    print("Music ...")
    mc = Counter()
    for uid, (typ, d) in sorted(assets.items()):
        if typ != 0x19:
            continue
        smf, st = sequence_to_midi(d)
        good = smf is not None and all(x == "ok" for x in st)
        if smf is not None:
            os.makedirs(os.path.join(aud, "music_midi"), exist_ok=True)
            open(os.path.join(aud, "music_midi", "%04X.mid" % uid), "wb").write(smf)
        mc["sequences"] += 1
        mc["converted cleanly" if good else "converted with warnings" if smf else "not converted"] += 1
        if not good:
            bad = Counter(x for x in st if x != "ok")
            problems.append("music %04X: %s" % (uid, ", ".join("%s (%d tracks)" % kv for kv in bad.items())))
    counts["music"] = dict(mc)

    # ---- code
    print("Code ...")
    cd = os.path.join(out, "code")
    bind = os.path.join(cd, "bin")
    os.makedirs(os.path.join(bind, "overlays"), exist_ok=True)
    segs = []
    boot = rom[BOOT_START:BOOT_END]
    open(os.path.join(bind, "boot.bin"), "wb").write(boot)
    segs.append(("boot", os.path.join(bind, "boot.bin"), BOOT_VRAM, BOOT_DATA - BOOT_START, len(boot), []))
    for nm, s, e, vram in (("core1", CORE1_START, CORE1_END, CORE1_VRAM),
                           ("core2", CORE2_START, CORE2_END, CORE2_VRAM)):
        text, data, _ = split_core(rom, s, e)
        p = os.path.join(bind, nm + ".bin")
        open(p, "wb").write(text + data)
        open(os.path.join(bind, nm + "_text.bin"), "wb").write(text)
        open(os.path.join(bind, nm + "_data.bin"), "wb").write(data)
        segs.append((nm, p, vram, len(text), len(text) + len(data), []))
    ovls = []
    names = Counter()
    for ov in extract_overlays(rom):
        names[ov["name"]] += 1
        fn = ov["name"] if names[ov["name"]] == 1 else "%s_%d" % (ov["name"], names[ov["name"]])
        p = os.path.join(bind, "overlays", fn + ".bin")
        open(p, "wb").write(ov["code"])
        ent = [("%s_entrypoint_%d" % (fn, k), int(e, 16)) for k, e in enumerate(ov["entrypoints"])]
        segs.append(("overlays/" + fn, p, OVERLAY_VRAM, ov["text_size"], len(ov["code"]), ent))
        ovls.append({**{k: v for k, v in ov.items() if k not in ("code", "header", "contents", "relocs")},
                    "file": "bin/overlays/%s.bin" % fn, "vram": "0x%08X" % OVERLAY_VRAM,
                     "relocs": ["0x%04X" % r for r in ov["relocs"]]})
    json.dump(ovls, open(os.path.join(cd, "overlays.json"), "w"), indent=1)
    counts["code"] = {"segments": 3 + len(ovls), "overlays": len(ovls),
                      "code_bytes": sum(s[4] for s in segs), "text_bytes": sum(s[3] for s in segs)}

    if a.no_disasm:
        counts["code"]["disassembly"] = "skipped (--no-disasm)"
    elif not have_spimdisasm():
        counts["code"]["disassembly"] = "skipped: install spimdisasm (pip install spimdisasm) and run again"
        print("spimdisasm not installed; skipping disassembly")
    else:
        print("Disassembling %d segments with spimdisasm ..." % len(segs))
        asm = os.path.join(cd, "asm")
        jobs = [(p, os.path.join(asm, nm), vram, te, de, ent) for nm, p, vram, te, de, ent in segs]
        from multiprocessing import Pool
        with Pool(a.jobs) as pool:
            res = pool.map(_disasm_job, jobs, chunksize=4)
        okc = sum(1 for rc, nf, _ in res if rc == 0 and nf)
        for (nm, *_), (rc, nf, err) in zip(segs, res):
            if rc != 0 or not nf:
                problems.append("disassembly of %s failed: %s" % (nm, err.strip().splitlines()[-1:] if err else rc))
        counts["code"]["disassembled_segments"] = okc
        counts["code"]["asm_files"] = sum(len(fs) for _, _, fs in os.walk(asm))

    # ---- index
    json.dump(report, open(os.path.join(out, "index.json"), "w"), indent=1)
    write_index_md(out, report)
    print(json.dumps(counts, indent=1))
    print("%d problems noted in INDEX.md" % len(problems))


def write_index_md(out, rep):
    c = rep["counts"]
    L = ["# Banjo-Tooie extraction", "",
         "ROM: %s [%s], SHA-1 %s, %d bytes" % (rep["rom"]["title"], rep["rom"]["game_code"], rep["rom"]["sha1"], rep["rom"]["size"]), "",
         "## What is where", "",
         "| Folder | Contents | Count |", "|---|---|---|"]
    ac = c.get("assets", {})
    L.append("| assets_raw/ | every asset-table entry, decompressed (asset_table.json maps uid, type, sizes) | %d |" %
             sum(v for k, v in ac.items() if k != "empty slot"))
    for k, v in sorted(ac.items()):
        if k != "empty slot":
            L.append("| assets_raw/%s/ | | %d |" % (k, v))
    im = c.get("images", {})
    L += ["| images/models/ | textures embedded in models | %d |" % im.get("model textures", 0),
          "| images/model_external/ | shared textures used by models | %d |" % im.get("shared model textures", 0),
          "| images/sprites/ | sprite frames (%d sprites) | %d |" % (im.get("sprites", 0), im.get("sprite frames", 0)),
          "| images/fonts/ | font glyphs (%d fonts) | %d |" % (im.get("fonts", 0), im.get("font glyphs", 0))]
    au = c.get("audio", {})
    mu = c.get("music", {})
    L += ["| audio/samples/ | sound-bank waves as WAV, %s Hz, %s s total | %d |" % (au.get("sample_rate"), au.get("total_seconds"), au.get("wav_files", 0)),
          "| audio/soundbank.json | %d instruments, %d sounds with key maps and envelopes | 1 |" % (au.get("instruments", 0), au.get("sounds", 0)),
          "| audio/music_midi/ | music as Standard MIDI Files (%d clean) | %d |" % (mu.get("converted cleanly", 0), mu.get("sequences", 0) - mu.get("not converted", 0))]
    co = c.get("code", {})
    L += ["| code/bin/ | boot, core1, core2 and %d overlays, decompressed | %d |" % (co.get("overlays", 0), co.get("segments", 0)),
          "| code/asm/ | MIPS disassembly (%s) | %s |" % (co.get("disassembly", "spimdisasm"), co.get("asm_files", 0)),
          "| rom_regions/ | ROM header, IPL3 boot code, build data | |"]
    se = c.get("setups", {})
    L += ["| setups/bin/ | map setup files, decrypted and decompressed | %d |" % se.get("maps", 0),
          "| setups/json/ | the same, decoded: %d objects, %d static props | %d |" % (
              se.get("objects", 0), se.get("static_props", 0), se.get("maps", 0)), ""]
    L += ["## Not converted to a standard format (raw bytes kept in assets_raw/)", "",
          "- Models (type 0x10): geometry and display lists stay as raw files; only their textures were converted.",
          "- Animations (0x16, 0x06), 2048-byte tables (0x12) and other data (0x13 that are not textures).",
          "- Map setups (0x1A) are kept as stored (encrypted) in assets_raw/setups_encrypted/; setups/ has them decoded.", ""]
    if rep["problems"]:
        L += ["## Problems (%d)" % len(rep["problems"]), ""] + ["- " + p for p in rep["problems"][:400]]
        if len(rep["problems"]) > 400:
            L.append("- ... and %d more in index.json" % (len(rep["problems"]) - 400))
    open(os.path.join(out, "INDEX.md"), "w").write("\n".join(L) + "\n")


if __name__ == "__main__":
    main()
