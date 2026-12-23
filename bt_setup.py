"""Banjo-Tooie map setup files: decrypt, parse, export and rebuild.

Every map has one setup file in the asset table, at slot 0x955 + map id. It holds the map's
object placements (actors such as Jiggies, Jinjos and note nests, trigger volumes, warps,
spline nodes), its static sprite/model props, camera nodes and lights.

Format notes (from the community decompilation, github.com/JiggyIndustries/banjo-tooie):

* Storage (gl/dbDll.c): the stored bytes are XORed with a 14-byte key, then they are a normal
  Rare zip (u16 size/16, raw deflate). The key is the console's CIC-NUS-6105 answer to a challenge
  built from the map id, so the game only reads its levels on a real 6105 lockout chip.
* Reader (gs/maker.c): a byte-tag stream. Reading a tag that doesn't match keeps the byte as
  "pending" for the next tag test, so tests chain like a switch.
* Top level (gs/worldDll.c): 1 cube grid, 4 lights, 6 camera nodes, 7 flat object list,
  2 and 5 empty markers, 3 an empty legacy section, 0 end.
* Objects (core2 Prop, 0x14 bytes, include/common.h) and static props (PropPropRecord,
  0x0C bytes, include/gs/propprop.h): decoded field by field below.

This module has no game data; it reads the ROM you give it.
"""
import json
import os
import struct
import zlib

from bt_names import MAP_NAMES, PROP_NAMES

SETUP_ASSET_BASE = 0x955
FIRST_MAP, LAST_MAP = 0xA0, 0x1A9

# gc/mapDll.c: cube edge length per map; every other map uses DEFAULT_CUBE_SIZE.
CUBE_SIZES = {
    0x0B8: 1500, 0x178: 800, 0x166: 800, 0x0DC: 800, 0x0F9: 2200, 0x181: 2600, 0x0FC: 1800,
    0x1A7: 1750, 0x1A8: 1750, 0x1A9: 1750, 0x112: 1500, 0x123: 1000, 0x106: 1100, 0x108: 1100,
    0x10B: 1100, 0x10E: 1000, 0x162: 800, 0x128: 1000, 0x136: 1500, 0x139: 1600, 0x143: 800,
    0x183: 1000, 0x164: 800, 0x165: 800,
}
DEFAULT_CUBE_SIZE = 1300

# Prop.unk6_1, the object's category (gs/propsDll.c, gs/propmarker.c, gl/spline/Dll.c).
CATEGORY_NAMES = {
    6: "actor",              # spawns actor `type_id` with yaw, scale and path links
    7: "bound_volume_a",     # trigger cylinder, gcboundDll_entrypoint_3
    9: "bound_volume_b",     # trigger cylinder, gcboundDll_entrypoint_4
    12: "bound_volume_c",    # trigger cylinder, gcboundDll_entrypoint_5
    11: "spline_node",
}
BOUND_CATEGORIES = (7, 9, 12)


# ---------------------------------------------------------------- decryption
_LUT0 = (0x4, 0x7, 0xA, 0x7, 0xE, 0x5, 0xE, 0x1, 0xC, 0xF, 0x8, 0xF, 0x6, 0x3, 0x6, 0x9)
_LUT1 = (0x4, 0x1, 0xA, 0x7, 0xE, 0x5, 0xE, 0x1, 0xC, 0x9, 0x8, 0x5, 0x6, 0x3, 0xC, 0x9)


def _cic6105(nibbles):
    """The CIC-NUS-6105 challenge/response, nibble by nibble."""
    key, lut, out = 0xB, _LUT0, []
    for c in nibbles:
        r = (key + 5 * c) & 0xF
        out.append(r)
        key = lut[r]
        sgn = (r >> 3) & 1
        mag = (~r if sgn else r) & 7
        mod = sgn if mag % 3 == 1 else 1 - sgn
        if lut is _LUT1 and r in (0x1, 0x9):
            mod = 1
        if lut is _LUT1 and r in (0xB, 0xE):
            mod = 0
        lut = _LUT1 if mod else _LUT0
    return out


def setup_key(map_id):
    """14-byte XOR key for a map's setup file (gldbDll func_80800000/func_808000E8)."""
    chl = [0] * 16
    for i in range(0, 14, 2):
        v = ((map_id >> i) | (map_id << (16 - i))) & 0xFFFF
        chl[i] = v & 0xFF                    # the odd bytes are stored as (u8)(v & 0xFF00) == 0
    chl[15] = 2                              # PIF command byte: CIC challenge
    nib = []
    for b in chl[:15]:
        nib += [b >> 4, b & 0xF]
    r = _cic6105(nib)
    return bytes((r[2 * i] << 4) | r[2 * i + 1] for i in range(14))


def xor_setup(data, map_id):
    """Encrypts or decrypts (the XOR is its own inverse)."""
    k = setup_key(map_id)
    return bytes(b ^ k[i % 14] for i, b in enumerate(data))


def decrypt_setup(stored, map_id):
    """Stored asset bytes -> (decompressed setup, size field from the zip header)."""
    x = xor_setup(stored, map_id)
    size_field = struct.unpack_from(">H", x, 0)[0] * 16
    d = zlib.decompressobj(-15)
    return d.decompress(x[2:]) + d.flush(), size_field


# ---------------------------------------------------------------- reader with the game's tag semantics
class SetupFormatError(ValueError):
    pass


class _Reader:
    def __init__(self, data):
        self.d, self.p, self.pending = data, 0, -1

    def raw(self, n):
        if self.p + n > len(self.d):
            raise SetupFormatError("unexpected end of file at 0x%X" % self.p)
        b = self.d[self.p:self.p + n]
        self.p += n
        return b

    def byte(self):
        return self.raw(1)[0]

    def tag(self, expected):
        if self.pending == -1:
            b = self.byte()
            if b == expected:
                return True
            self.pending = b
            return False
        if self.pending == expected:
            self.pending = -1
            return True
        return False

    def need(self, expected, where):
        if not self.tag(expected):
            raise SetupFormatError("expected tag 0x%02X in %s at 0x%X" % (expected, where, self.p))

    def words(self, n):
        return list(struct.unpack(">%di" % n, self.raw(4 * n)))

    def floats(self, n):
        return list(struct.unpack(">%df" % n, self.raw(4 * n)))

    def unknown(self, where):
        return SetupFormatError("unknown tag 0x%02X in %s at 0x%X" % (self.pending, where, self.p - 1))


# ---------------------------------------------------------------- record decoding
def _bits(v, hi, lo):
    return (v >> lo) & ((1 << (hi - lo + 1)) - 1)


def decode_object(b, offset):
    """One 0x14-byte object record (Prop). Every bit of the record is kept."""
    x, y, z, w6, type_id, wA, wC, w10, w12 = struct.unpack(">hhhHHHIHH", b)
    w10_32 = (w10 << 16) | w12
    cat = _bits(w6, 6, 1)
    o = {
        "offset": "0x%X" % offset,
        "raw": b.hex(),
        "type_id": "0x%03X" % type_id,
        "type_name": PROP_NAMES.get(type_id) if cat == 6 else None,
        "category": cat,
        "category_name": CATEGORY_NAMES.get(cat, "marker_%d" % cat),
        "position": {"x": x, "y": y, "z": z},
        "radius": _bits(w6, 15, 7),                 # 0x06 bits 15-7
        "enabled": _bits(w6, 0, 0),                 # 0x06 bit 0 (unk6_0)
        # 0x0C bits 31-23 (FlagOrRotation): yaw in degrees for most actors; for collectible
        # spawners (Jiggy, Jinjo, Cheato page, ...) it is the collectible's number instead.
        "rotation_or_id": _bits(wC, 31, 23),
        "scale_percent": _bits(wC, 22, 0),          # 0x0C bits 22-0; 0 means 100
        "node_id": _bits(w10_32, 31, 21),           # 0x10 bits 31-21
        "next_node_id": _bits(w10_32, 20, 10),      # 0x10 bits 20-10 (path/spline link)
        "unknown": {                                # kept raw: meaning not settled yet
            "0x0A_hi": _bits(wA, 15, 8),            # unkA_8: marker / flag selector
            "0x0A_lo": _bits(wA, 7, 0),             # unkA_0
            "0x10_bits_9_5": _bits(w10_32, 9, 5),
            "0x10_bit_4": _bits(w10_32, 4, 4),
            "0x10_bits_3_2": _bits(w10_32, 3, 2),
            "0x10_bits_1_0": _bits(w10_32, 1, 0),
        },
        "flags_0x12": {
            "bit9_respawn_like": _bits(w12, 9, 9),  # unk12_9_1, passed to bound volumes
            "bit8": _bits(w12, 8, 8),               # unk12_8, set by the game when not enabled
            "bit7": _bits(w12, 7, 7),
            "bit6": _bits(w12, 6, 6),               # unk12_6, bound volume pass selector
            "bit5_radius_x5": _bits(w12, 5, 5),     # unk12_5, bound radius is multiplied by 5
            "bit4": _bits(w12, 4, 4),
            "bits3_2": _bits(w12, 3, 2),
            "bits1_0": _bits(w12, 1, 0),            # unk12_0_2, bound volume kind
        },
    }
    o["scale"] = (o["scale_percent"] / 100.0) if o["scale_percent"] else 1.0
    if cat in BOUND_CATEGORIES:
        r = o["radius"] * (5 if o["flags_0x12"]["bit5_radius_x5"] else 1)
        o["bound"] = {"group_key": type_id, "radius": r, "height": (o["rotation_or_id"] * 5) or 300}
    return o


def decode_static_prop(b, offset):
    """One 0x0C-byte static prop record (PropPropRecord): a sprite or a small model."""
    w0, x, y, z, wA = struct.unpack(">IhhhH", b)
    is_model = _bits(wA, 1, 1)
    o = {
        "offset": "0x%X" % offset,
        "raw": b.hex(),
        "kind": "model" if is_model else "sprite",
        "lookup_index": _bits(w0, 31, 20),          # index into the game's prop model/sprite list
        "position": {"x": x, "y": y, "z": z},
        "flags_0x0A": {"bit1_is_model": is_model, "bit0": _bits(wA, 0, 0), "bits5_2": _bits(wA, 5, 2)},
    }
    if is_model:
        o["rotation"] = {"x": 0, "y": _bits(w0, 15, 8) * 2, "z": _bits(w0, 7, 0) * 2}
        o["scale_percent"] = _bits(wA, 15, 8)
        o["unknown"] = {"0x00_bits_19_16": _bits(w0, 19, 16)}
    else:
        o["scale_percent"] = _bits(w0, 9, 2)
        o["sprite"] = {"bits19_19": _bits(w0, 19, 19), "bits18_16": _bits(w0, 18, 16),
                       "bits15_13": _bits(w0, 15, 13), "bits12_10": _bits(w0, 12, 10),
                       "bit1": _bits(w0, 1, 1), "bit0": _bits(w0, 0, 0),
                       "frame": _bits(wA, 15, 11), "phase": _bits(wA, 10, 6)}
    return o


# ---------------------------------------------------------------- parser
_CAMERA_FIELDS = {   # tag: (kind, count, name)   ca/dbio.c
    0x01: ("i", 1, "camera_id"), 0x02: ("i", 1, "camera_type"), 0x03: ("f", 3, "position"),
    0x04: ("f", 3, "vec3_0x04"), 0x05: ("f", 3, "vec3_0x05"), 0x06: ("f", 2, "vec2_0x06"),
    0x07: ("f", 2, "vec2_0x07"), 0x08: ("f", 1, "float_0x08"), 0x09: ("f", 1, "float_0x09"),
    0x11: ("f", 1, "float_0x11"), 0x0A: ("h", 1, "short_0x0A"), 0x0B: ("f", 1, "float_0x0B"),
    0x0C: ("f", 1, "float_0x0C"), 0x0D: ("i", 1, "int_0x0D"), 0x0E: ("i", 1, "int_0x0E"),
    0x0F: ("i", 1, "int_0x0F"), 0x10: ("i", 1, "int_0x10"), 0x12: ("f", 1, "float_0x12"),
    0x13: ("i", 1, "int_0x13"),
}


def _read_object_block(r, cube, objects, statics, flat=False):
    """Tag 3 block in a cube (u8 counts), or the flat list of tag 7 (s32 counts)."""
    blk = {"objects": None, "statics": None}
    if flat:
        if r.tag(0x0A):
            n = r.words(1)[0]
            blk["objects"] = {"count": n, "data_tag": False}
            base = r.p
            data = r.raw(n * 0x14)
            for i in range(n):
                objects.append(dict(decode_object(data[i * 0x14:(i + 1) * 0x14], base + i * 0x14), cube=cube))
        if r.tag(0x08):
            n = r.words(1)[0]
            blk["statics"] = {"count": n, "data_tag": False}
            base = r.p
            data = r.raw(n * 0xC)
            for i in range(n):
                statics.append(dict(decode_static_prop(data[i * 0xC:(i + 1) * 0xC], base + i * 0xC), cube=cube))
        return blk
    if r.tag(0x0A):
        n = r.byte()
        has = r.tag(0x0B)
        blk["objects"] = {"count": n, "data_tag": has}
        if has:
            base = r.p
            data = r.raw(n * 0x14)
            for i in range(n):
                objects.append(dict(decode_object(data[i * 0x14:(i + 1) * 0x14], base + i * 0x14), cube=cube))
    if r.tag(0x08):
        n = r.byte()
        has = r.tag(0x09)
        blk["statics"] = {"count": n, "data_tag": has}
        if has:
            base = r.p
            data = r.raw(n * 0xC)
            for i in range(n):
                statics.append(dict(decode_static_prop(data[i * 0xC:(i + 1) * 0xC], base + i * 0xC), cube=cube))
    return blk


def parse_setup(data):
    """Decompressed setup bytes -> dict. Raises SetupFormatError on anything unexpected."""
    r = _Reader(data)
    sections, objects, statics, cameras, lights = [], [], [], [], []
    while not r.tag(0x00):
        start = r.p - (0 if r.pending == -1 else 1)
        if r.tag(0x02):
            sections.append({"tag": 2, "offset": "0x%X" % start, "kind": "empty_marker"})
        elif r.tag(0x05):
            sections.append({"tag": 5, "offset": "0x%X" % start, "kind": "empty_marker"})
        elif r.tag(0x03):
            r.need(0x00, "section 3")
            sections.append({"tag": 3, "offset": "0x%X" % start, "kind": "empty_legacy_section"})
        elif r.tag(0x01):
            r.need(0x01, "cube grid header")
            mn, mx = r.words(3), r.words(3)
            cubes = []
            for cx in range(mn[0], mx[0] + 1):
                for cy in range(mn[1], mx[1] + 1):
                    for cz in range(mn[2], mx[2] + 1):
                        cube = [cx, cy, cz]
                        items = []
                        while not r.tag(0x01):
                            if r.tag(0x00):
                                items.append({"tag": 0, "words": r.words(3) + r.words(3)})
                            elif r.tag(0x02):
                                items.append({"tag": 2, "words": r.words(3)})
                            elif r.tag(0x03):
                                blk = _read_object_block(r, cube, objects, statics)
                                items.append(dict(tag=3, **blk))
                            else:
                                raise r.unknown("cube %s" % cube)
                        cubes.append(items)
            r.need(0x00, "end of cube grid")
            sections.append({"tag": 1, "offset": "0x%X" % start, "kind": "cube_grid",
                             "min": mn, "max": mx, "cubes": cubes})
        elif r.tag(0x07):
            blk = _read_object_block(r, None, objects, statics, flat=True)
            r.need(0x01, "end of flat object list")
            sections.append(dict(tag=7, offset="0x%X" % start, kind="flat_object_list", **blk))
        elif r.tag(0x04):
            n0 = len(lights)
            while not r.tag(0x00):
                off = "0x%X" % r.p
                if r.tag(0x01):
                    r.need(0x02, "light")
                    pos = r.floats(3)
                    r.need(0x03, "light")
                    rng = r.floats(2)
                    r.need(0x04, "light")
                    col = r.words(3)
                    e = {"tag": 1, "kind": "point", "offset": off, "position": pos, "range": rng, "color": col}
                    if r.tag(0x07):
                        e["state"] = r.byte()
                    lights.append(e)
                elif r.tag(0x05):
                    r.need(0x04, "ambient light")
                    lights.append({"tag": 5, "kind": "ambient", "offset": off, "color": r.words(3)})
                elif r.tag(0x06):
                    r.need(0x04, "light")
                    lights.append({"tag": 6, "kind": "color_0x06", "offset": off, "color": r.words(3)})
                elif r.tag(0x08):
                    lights.append({"tag": 8, "kind": "placeholder", "offset": off})
                elif r.tag(0x09):
                    r.need(0x02, "directional light")
                    d = r.floats(3)
                    r.need(0x04, "directional light")
                    lights.append({"tag": 9, "kind": "directional", "offset": off, "direction": d, "color": r.words(3)})
                elif r.tag(0x0A):
                    r.need(0x04, "light")
                    lights.append({"tag": 10, "kind": "color_0x0A", "offset": off, "color": r.words(3)})
                else:
                    raise r.unknown("lights")
            sections.append({"tag": 4, "offset": "0x%X" % start, "kind": "lights", "first": n0, "count": len(lights) - n0})
        elif r.tag(0x06):
            n0 = len(cameras)
            count_hint = r.words(1)[0] if r.tag(0x14) else None
            while not r.tag(0x00):
                cam = {"offset": "0x%X" % (r.p - (0 if r.pending == -1 else 1)), "fields": []}
                while not r.tag(0x00):
                    for t, (k, n, name) in _CAMERA_FIELDS.items():
                        if r.tag(t):
                            fmt = {"i": ">%di", "f": ">%df", "h": ">%dh"}[k] % n
                            v = list(struct.unpack(fmt, r.raw(struct.calcsize(fmt))))
                            cam["fields"].append({"tag": t, "name": name, "value": v[0] if n == 1 else v})
                            break
                    else:
                        raise r.unknown("camera node")
                cameras.append(cam)
            sections.append({"tag": 6, "offset": "0x%X" % start, "kind": "camera_nodes",
                             "count_tag_0x14": count_hint, "first": n0, "count": len(cameras) - n0})
        else:
            raise r.unknown("top level")
    trailing = data[r.p:]
    return {"sections": sections, "objects": objects, "static_props": statics,
            "cameras": cameras, "lights": lights, "trailing_bytes": trailing.hex()}


# ---------------------------------------------------------------- rebuild (proves nothing is lost)
def _w(fmt, *v):
    return struct.pack(fmt, *v)


def build_setup(p):
    """Inverse of parse_setup: setup dict (as parsed, or as loaded back from the JSON) -> bytes.

    Object, static-prop, camera and light records are taken from their lists in order, so a
    randomizer can edit an object's position, type_id, rotation_or_id, scale_percent, radius,
    category or node ids in the JSON and rebuild. Other object bits, and static props, come from
    their "raw" hex.
    """
    out = bytearray()
    objs = iter(p["objects"])
    stats = iter(p["static_props"])
    cams, lights = p["cameras"], p["lights"]

    def block(blk, flat):
        if blk["objects"] is not None:
            n = blk["objects"]["count"]
            out.extend(b"\x0A" + (_w(">i", n) if flat else bytes([n])))
            if flat or blk["objects"]["data_tag"]:
                if not flat:
                    out.append(0x0B)
                for _ in range(n):
                    out.extend(encode_object(next(objs)))
        if blk["statics"] is not None:
            n = blk["statics"]["count"]
            out.extend(b"\x08" + (_w(">i", n) if flat else bytes([n])))
            if flat or blk["statics"]["data_tag"]:
                if not flat:
                    out.append(0x09)
                for _ in range(n):
                    out.extend(bytes.fromhex(next(stats)["raw"]))

    for s in p["sections"]:
        t = s["tag"]
        out.append(t)
        if t == 3:
            out.append(0)
        elif t == 1:
            out.append(1)
            out.extend(_w(">3i", *s["min"]) + _w(">3i", *s["max"]))
            for items in s["cubes"]:
                for it in items:
                    out.append(it["tag"])
                    if it["tag"] in (0, 2):
                        out.extend(_w(">%di" % len(it["words"]), *it["words"]))
                    else:
                        block(it, False)
                out.append(1)
            out.append(0)
        elif t == 7:
            block(s, True)
            out.append(1)
        elif t == 4:
            for e in lights[s["first"]:s["first"] + s["count"]]:
                k = e["tag"]
                out.append(k)
                if k == 1:
                    out.extend(b"\x02" + _w(">3f", *e["position"]) + b"\x03" + _w(">2f", *e["range"]) +
                               b"\x04" + _w(">3i", *e["color"]))
                    if "state" in e:
                        out.extend(bytes([7, e["state"]]))
                elif k == 9:
                    out.extend(b"\x02" + _w(">3f", *e["direction"]) + b"\x04" + _w(">3i", *e["color"]))
                elif k in (5, 6, 10):
                    out.extend(b"\x04" + _w(">3i", *e["color"]))
            out.append(0)
        elif t == 6:
            if s["count_tag_0x14"] is not None:
                out.extend(b"\x14" + _w(">i", s["count_tag_0x14"]))
            for cam in cams[s["first"]:s["first"] + s["count"]]:
                for f in cam["fields"]:
                    k, n, _ = _CAMERA_FIELDS[f["tag"]]
                    v = f["value"] if n > 1 else [f["value"]]
                    out.append(f["tag"])
                    out.extend(_w({"i": ">%di", "f": ">%df", "h": ">%dh"}[k] % n, *v))
                out.append(0)
            out.append(0)
    out.append(0)
    out.extend(bytes.fromhex(p["trailing_bytes"]))
    return bytes(out)


def encode_object(o):
    """Object dict -> 0x14 bytes, from its decoded fields (raw bits are kept where not decoded)."""
    b = bytearray(bytes.fromhex(o["raw"]))
    x, y, z, w6, _, wA, wC, w10, w12 = struct.unpack(">hhhHHHIHH", b)
    w6 = (o["radius"] << 7) | (o["category"] << 1) | o["enabled"]
    wC = (o["rotation_or_id"] << 23) | o["scale_percent"]
    w10_32 = (((w10 << 16) | w12) & ((1 << 10) - 1)) | (o["node_id"] << 21) | (o["next_node_id"] << 10)
    p = o["position"]
    struct.pack_into(">hhhHHHIHH", b, 0, p["x"], p["y"], p["z"], w6, int(o["type_id"], 16), wA, wC,
                     w10_32 >> 16, w10_32 & 0xFFFF)
    return bytes(b)


# ---------------------------------------------------------------- export
def map_label(map_id):
    return "%03X_%s" % (map_id, MAP_NAMES.get(map_id, "UNKNOWN"))


def export_setups(assets, out, problems):
    """Write setups/bin/<map>.bin (decrypted, decompressed) and setups/json/<map>.json.

    `assets` maps asset slot -> (type, stored-or-inflated bytes), as bt_extract builds it.
    Returns counts for the report.
    """
    bdir = os.path.join(out, "setups", "bin")
    jdir = os.path.join(out, "setups", "json")
    os.makedirs(bdir, exist_ok=True)
    os.makedirs(jdir, exist_ok=True)
    index, n_obj, n_static, n_maps = [], 0, 0, 0
    for map_id in range(FIRST_MAP, LAST_MAP + 1):
        slot = SETUP_ASSET_BASE + map_id
        if slot not in assets or assets[slot][0] != 0x1A:
            continue
        label = map_label(map_id)
        try:
            data, size_field = decrypt_setup(assets[slot][1], map_id)
        except zlib.error as ex:
            problems.append("setup %s: could not decrypt/inflate (%s)" % (label, ex))
            continue
        open(os.path.join(bdir, label + ".bin"), "wb").write(data)
        try:
            p = parse_setup(data)
        except SetupFormatError as ex:
            problems.append("setup %s: %s; binary kept" % (label, ex))
            continue
        if build_setup(p) != data:
            problems.append("setup %s: rebuilt bytes differ from the original" % label)
        cube_size = CUBE_SIZES.get(map_id, DEFAULT_CUBE_SIZE)
        doc = {
            "map_id": "0x%03X" % map_id,
            "map_name": MAP_NAMES.get(map_id),
            "asset_slot": "0x%04X" % slot,
            "binary": "../bin/%s.bin" % label,
            "binary_size": len(data),
            "zip_size_field": size_field,
            "cube_size": cube_size,
            "counts": {"objects": len(p["objects"]), "static_props": len(p["static_props"]),
                       "cameras": len(p["cameras"]), "lights": len(p["lights"])},
        }
        doc.update(p)
        json.dump(doc, open(os.path.join(jdir, label + ".json"), "w"), indent=1)
        n_maps += 1
        n_obj += len(p["objects"])
        n_static += len(p["static_props"])
        index.append({"map_id": doc["map_id"], "map_name": doc["map_name"], "file": "json/%s.json" % label,
                      **doc["counts"]})
    json.dump(index, open(os.path.join(out, "setups", "index.json"), "w"), indent=1)
    return {"maps": n_maps, "objects": n_obj, "static_props": n_static}
