#!/usr/bin/env python3
"""Seeded item, move and character randomizer for Banjo-Tooie (USA).

    python3 bt_randomize.py path/to/banjo_tooie_us.z64 randomized.z64 --seed 1234

Writes a randomized ROM (with bt_untamper's patches, so items work in any world) and a spoiler log of
what went where (randomized.spoiler.txt and .json next to the ROM, or --spoiler PATH).

What is shuffled
- Key items that the map setups place directly: Jiggies, Jinjos, empty honeycombs, Glowbos, Cheato pages,
  note nests, treble clefs and doubloons. Every such item location gets one of the items; each item keeps
  its own number (the id stored in the setup object), so its collection flag, the pause menu totals and
  the HUD work as before. Notes and clefs stay inside their own world (the game numbers notes per world:
  each world has exactly 16 nest slots and 1 clef slot, so a nest moved to another world would clash with
  that world's own). Everything else can go to any world.
- Jamjars' move silos ("moves", 24 of them): each silo spot gets another silo's Jamjars, who teaches his
  own move at the new spot.
- Characters: Cheato and Honey B swap places.

What is left alone, and why
- Items that only appear after an event (most Jiggies: rewards from characters, bosses, mini-games and
  puzzles; tickets; one Jinjo; some Cheato pages). The game spawns them where the event happens, from code,
  using a per-world table of positions, so moving the setup object does not move them.
- Items in mini-game, race, boss and cutscene maps, and items that exist in two maps at once (a world map
  and its race copy).
- Maps of Cauldron Keep and cutscene maps never receive items: the game does not run the collectible
  spawner there.
- Other characters: their code is tied to their own map (Mumbo and Humba Wumba check which map they are
  in and look for props there; Jolly Roger, Klungo, Chuffy, the Jinjo families, Boggy and others likewise)
  or to quest scripts and nearby objects. See README.

Logic: optional and light. By default the shuffle is redrawn (from the same seed) until every world can
be opened with the Jiggies that exist in Isle o' Hags, Spiral Mountain and the worlds before it, so the
Jiggywiggy costs can always be paid. It does not check which moves are needed to reach a spot.
"""
import argparse
import copy
import hashlib
import json
import os
import random
import shutil
import struct
import tempfile
import zlib

import bt_extract as bx
import bt_rebuild
import bt_setup

# ---------------------------------------------------------------- game constants (no game data)
LEVEL_NAMES = {0x0F: "Glitter Gulch Mine", 0x10: "Mayahem Temple", 0x12: "Witchyworld", 0x13: "Spiral Mountain",
               0x14: "Jolly Roger's Lagoon", 0x15: "Terrydactyland", 0x16: "Grunty Industries",
               0x17: "Hailfire Peaks", 0x18: "Cloud Cuckooland", 0x19: "Cauldron Keep", 0x1A: "Isle o' Hags"}
# Worlds in the order the Jiggywiggy temple opens them (MT ... CCL, CK).
WORLD_ORDER = [0x10, 0x0F, 0x12, 0x14, 0x15, 0x16, 0x17, 0x18, 0x19]
ITEM_LEVELS = set(LEVEL_NAMES) - {0x19}          # gccollectDll returns -1 (spawns nothing) in CK
# gcsectionDll map flags that mark mini-games, races, bosses, lobbies of first-person games, cutscenes
EXCLUDED_MAP_FLAGS = 0x0008 | 0x0010 | 0x0800 | 0x1000 | 0x2000 | 0x8000
# Maps whose items stay put whatever their flags say. Pawno's Emporium sells what stands on its shelves, and the map
# hangs while loading once other items are put there.
EXCLUDED_MAPS = {0x0EE: "Pawno's shop: the items on his shelves are his wares"}

# setup type name -> (item kind, CollectableId used by the game's tables)
ITEM_TYPES = {"JIGGY_SPAWN": ("jiggy", 1), "JINJO_SPAWN": ("jinjo", 0), "EMPTY_HONEYCOMB_SPAWN": ("honeycomb", 2),
              "GLOWBO_SPAWN": ("glowbo", 3), "CHEATO_PAGE_SPAWN": ("cheato", 4), "DOUBLOON_SPAWN": ("doubloon", 7),
              "BIG_TOP_TICKET_SPAWN": ("ticket", 8), "NOTE": ("note", 6), "TREBLE_CLEF": ("clef", 6)}
ITEM_KINDS = ("jiggy", "jinjo", "honeycomb", "glowbo", "cheato", "note", "clef", "doubloon")
ITEM_COUNTS = {0: 45, 1: 90, 2: 25, 3: 17, 4: 25, 7: 30, 8: 4}
MOVE_TYPES = ("MT_JAMJARS", "GGM_JAMJARS", "WW_JAMJARS", "JRL_JAMJARS", "TDL_JAMJARS", "GI_JAMJARS",
              "HFP_JAMJARS", "CCL_JAMJARS", "IOH_JAMJARS")
CHARACTER_TYPES = ("CHEATO", "HONEY_B")
LABELS = {"jiggy": "Jiggy", "jinjo": "Jinjo", "honeycomb": "Empty honeycomb", "glowbo": "Glowbo",
          "cheato": "Cheato page", "note": "Note nest", "clef": "Treble clef", "doubloon": "Doubloon", "ticket": "Big Top ticket",
          "move": "Jamjars silo", "character": "Character"}


# ---------------------------------------------------------------- reading the ROM
def find(b, pat, what):
    i = b.find(pat)
    if i < 0 or b.find(pat, i + 1) >= 0:
        raise SystemExit("Could not find the %s in this ROM; is it Banjo-Tooie (USA)?" % what)
    return i


class GameTables:
    """The collectible tables (core2 .data), map -> world/flags (gcsectionDll) and world costs (sujiggy),
    read from the ROM being randomized."""

    def __init__(self, rom, overlays):
        _, data, _ = bx.split_core(rom, bx.CORE2_START, bx.CORE2_END)
        # sJinjoData starts with five MT Jinjos then five GGM ones: {level, color, spawn flag}
        b = find(data, bytes([0x10, 9, 0] * 5 + [0x0F, 9, 0] * 5), "collectible tables")

        def tab(off, n, w):
            return [tuple(data[b + off + w * i:b + off + w * i + w]) for i in range(n)]
        self.jinjo = tab(0x000, 45, 3)        # D_8011AB40
        self.jiggy = tab(0x088, 90, 2)        # D_8011ABC8 {level, spawn flag}
        self.honeycomb = tab(0x13C, 25, 2)
        self.glowbo = tab(0x170, 17, 2)
        self.cheato = tab(0x194, 25, 2)
        self.note = tab(0x1C8, 154, 2)        # {level, is clef}
        self.doubloon_slots = list(data[b + 0x2FC:b + 0x2FC + 30])
        self.ticket_slots = list(data[b + 0x31C:b + 0x31C + 4])
        for lv, *_ in self.jiggy + self.jinjo + self.cheato:
            if lv not in LEVEL_NAMES:
                raise SystemExit("The collectible tables don't look right (world %#x)" % lv)
        sec = overlays["gcsectionDll"]
        self.map_level, self.map_flags = {}, {}
        for i in range(229):                  # D_80800210: {s16 map, s16 flags, u8 level, pad}
            m, fl, lv, _ = struct.unpack(">hhBB", sec[0x210 + 6 * i:0x216 + 6 * i])
            if m:
                self.map_level[m], self.map_flags[m] = lv, fl & 0xFFFF
        if self.map_level.get(0xAF) != 0x13 or self.map_level.get(0xB8) != 0x10:
            raise SystemExit("The map/world table doesn't look right")
        col = overlays["gccollectDll"]       # D_80800BE0: items spawned only by code, (index, type) pairs
        self.virtual = {struct.unpack(">hh", col[0xBE0 + 4 * i:0xBE4 + 4 * i]) for i in range(11)}
        jig = overlays["sujiggy"]             # D_808008E0: Jiggywiggy challenges, 0x18 bytes, cost first
        self.world_cost = dict(zip(WORLD_ORDER, (jig[0x8E0 + 0x18 * i] for i in range(9))))
        if self.world_cost[0x10] != 1 or sorted(self.world_cost.values()) != list(self.world_cost.values()):
            raise SystemExit("The Jiggywiggy cost table doesn't look right")

    def spawn_flag(self, kind_id, num):
        """0 if the item is there whenever its map loads; else the game spawns it after an event."""
        if kind_id == 1:
            return self.jiggy[num - 1][1]
        if kind_id == 0:
            return self.jinjo[num - 1][2]
        if kind_id == 2:
            return self.honeycomb[num - 1][1]
        if kind_id == 3:
            return self.glowbo[num - 1][1]
        if kind_id == 4:
            return self.cheato[num - 1][1]
        if kind_id == 7:
            return self.doubloon_slots[num - 1]
        if kind_id == 8:
            return self.ticket_slots[num - 1]
        return 0


def load_setups(rom):
    _, _, slots = bt_rebuild.read_asset_table(rom)
    setups = {}
    for mid in range(bt_setup.FIRST_MAP, bt_setup.LAST_MAP + 1):
        s = slots[bt_setup.SETUP_ASSET_BASE + mid]
        if s["type"] != 0x1A or not s["stored"]:
            continue
        setups[mid] = bt_setup.parse_setup(bt_setup.decrypt_setup(s["stored"], mid)[0])
    return setups


# ---------------------------------------------------------------- catalog
def catalog(setups, gt, kinds):
    """Returns (items, moves, characters, skipped): lists of slot dicts {map, index, obj, ...}."""
    found, seen = [], {}
    moves, chars = [], []
    for mid, p in sorted(setups.items()):
        for i, o in enumerate(p["objects"]):
            if o["category"] != 6:
                continue
            t = o["type_name"]
            slot = {"map": mid, "index": i, "obj": o, "level": gt.map_level.get(mid), "flags": gt.map_flags.get(mid)}
            if t in ITEM_TYPES:
                kind, cid = ITEM_TYPES[t]
                num = o["radius"] - 0x32 if cid == 6 else o["rotation_or_id"]
                slot.update(kind=kind, cid=cid, num=num)
                key = (cid, slot["level"], num) if cid == 6 else (cid, num)
                seen.setdefault(key, []).append(slot)
                found.append(slot)
            elif t in MOVE_TYPES:
                moves.append(slot)
            elif t in CHARACTER_TYPES:
                chars.append(slot)
    items, skipped = [], []
    for s in found:
        why = None
        if s["kind"] not in kinds and s["kind"] in ITEM_KINDS:
            why = "kind not selected"
        elif s["cid"] == 3:
            # A Glowbo given another number hangs the map while it loads (Mayahem Temple, Mumbo's Skull, Pawno's
            # Emporium, Witchyworld), even on another Glowbo's spot in the same world, so they stay put for now.
            why = "a moved Glowbo hangs the map's load"
        elif s["level"] not in ITEM_LEVELS:
            why = "map is not in a world that spawns collectibles"
        elif s["map"] in EXCLUDED_MAPS:
            why = EXCLUDED_MAPS[s["map"]]
        elif s["flags"] & EXCLUDED_MAP_FLAGS:
            why = "mini-game, race, boss or cutscene map"
        elif s["cid"] != 6 and not 1 <= s["num"] <= ITEM_COUNTS[s["cid"]]:
            why = "number out of range"
        elif s["cid"] == 6 and not 1 <= s["num"] <= 17:
            why = "note number out of range"
        elif len(seen[(s["cid"], s["level"], s["num"]) if s["cid"] == 6 else (s["cid"], s["num"])]) > 1:
            why = "the same item is placed in more than one map"
        elif (s["num"], s["cid"]) in gt.virtual:
            why = "spawned by code"
        elif gt.spawn_flag(s["cid"], s["num"]):
            why = "appears only after an event"
        elif s["kind"] not in kinds:
            why = "kind not selected"
        if why:
            skipped.append(dict(s, why=why))
        else:
            items.append(s)
    return items, moves, chars, skipped


# ---------------------------------------------------------------- shuffling
def assign_items(items, rng, within_world):
    """Returns {location slot id: item slot}. Notes and clefs stay in their world."""
    locs = list(range(len(items)))
    by_world = {}
    for i in locs:
        by_world.setdefault(items[i]["level"], []).append(i)
    free = set(locs)
    out = {}
    groups = sorted({s["level"] for s in items})
    for lv in groups:                          # notes first, into their own world's locations
        notes = [i for i in by_world[lv] if items[i]["cid"] == 6]
        spots = rng.sample(sorted(by_world[lv]), len(notes))
        for it, sp in zip(notes, spots):
            out[sp] = it
            free.discard(sp)
    rest = [i for i in locs if items[i]["cid"] != 6]
    if within_world:
        for lv in groups:
            its = [i for i in rest if items[i]["level"] == lv]
            sps = sorted(s for s in free if items[s]["level"] == lv)
            rng.shuffle(its)
            out.update(zip(sps, its))
    else:
        sps = sorted(free)
        rng.shuffle(rest)
        out.update(zip(sps, rest))
    assert len(out) == len(items)
    return out


def jiggy_gates_ok(items, assignment, gt):
    """Every world's Jiggywiggy cost can be paid from Jiggies in IoH, SM and the worlds opened before it."""
    per_level = {}
    moved = {s["num"] for s in items if s["cid"] == 1}
    for n, (lv, _) in enumerate(gt.jiggy, 1):
        if n not in moved:
            per_level[lv] = per_level.get(lv, 0) + 1
    for loc, it in assignment.items():
        if items[it]["cid"] == 1:
            lv = items[loc]["level"]
            per_level[lv] = per_level.get(lv, 0) + 1
    have = per_level.get(0x1A, 0) + per_level.get(0x13, 0)
    for lv in WORLD_ORDER:
        if have < gt.world_cost[lv]:
            return False
        have += per_level.get(lv, 0)
    return True


def derangement(n, rng):
    if n < 2:
        return list(range(n))
    while True:
        p = list(range(n))
        rng.shuffle(p)
        if all(i != v for i, v in enumerate(p)):
            return p


def place(setups, loc, src, keep_rotation):
    """Put the object `src` (an identity) at slot `loc`'s place."""
    new = copy.deepcopy(src["obj"])
    lo = loc["obj"]
    new["position"] = dict(lo["position"])
    new["offset"], new["cube"] = lo["offset"], lo.get("cube")
    # node ids are unique within a map (things in the map find each other by them): keep the spot's own
    new["node_id"], new["next_node_id"] = lo["node_id"], lo["next_node_id"]
    if keep_rotation:                         # rotation_or_id is a yaw for characters: face the way the spot faces
        new["rotation_or_id"] = lo["rotation_or_id"]
    setups[loc["map"]]["objects"][loc["index"]] = new


# ---------------------------------------------------------------- writing
def code_inputs(rom):
    """The overlays this script reads, and the code files bt_untamper patches, from the base ROM."""
    import bt_untamper
    need = {bt_untamper.rel_name(f) for f in bt_untamper.code_files_needed()}
    overlays, files, meta, names = {}, {}, [], {}
    for ov in bx.extract_overlays(rom):
        names[ov["name"]] = names.get(ov["name"], 0) + 1
        fn = ov["name"] if names[ov["name"]] == 1 else "%s_%d" % (ov["name"], names[ov["name"]])
        overlays.setdefault(fn, ov["code"])
        rel = "overlays/%s.bin" % fn
        if rel in need:
            files[rel] = ov["code"]
        meta.append({**{k: v for k, v in ov.items() if k not in ("code", "header", "contents", "relocs")},
                     "file": "bin/" + rel, "relocs": ["0x%04X" % r for r in ov["relocs"]]})
    for nm, s, e in (("core1", bx.CORE1_START, bx.CORE1_END), ("core2", bx.CORE2_START, bx.CORE2_END)):
        text, data, _ = bx.split_core(rom, s, e)
        for part, b in (("text", text), ("data", data)):
            if "%s_%s.bin" % (nm, part) in need:
                files["%s_%s.bin" % (nm, part)] = b
    return overlays, files, meta


FORCE_ZOPFLI = False      # testing aid: pack every changed map with zopfli


def zopfli_rarezip(data):
    """A Rare zip whose deflate stream comes from zopfli (about 3% smaller than zlib's)."""
    try:
        import zopfli.zopfli
    except ImportError:
        raise SystemExit("A changed map needs a few bytes more than its original space with zlib. Install zopfli "
                         "(python3 -m pip install zopfli) so it can be packed tighter, or try another seed.")
    raw = zopfli.zopfli.compress(bytes(data), numiterations=15)[2:-4]   # strip the zlib header and Adler-32
    if zlib.decompress(raw, -15) != bytes(data):
        raise AssertionError("zopfli stream does not inflate back")
    return struct.pack(">H", (len(data) + 15) // 16) + raw


def write_setups_in_place(rom, setups, changed_maps, report):
    """Write each changed map setup into the exact ROM space its original took, so no asset moves, the asset
    table stays as it is and the header checksum (over the first megabyte, which holds the table) doesn't change.
    Emulators look the game up by that checksum to pick its 16 Kbit EEPROM; with an unknown checksum they offer
    a smaller one and the game shows "No controller"."""
    _, base, slots = bt_rebuild.read_asset_table(rom)
    offs = struct.unpack_from(">%dI" % len(slots), rom, bx.ASSET_TABLE + 8)
    st = report.setdefault("setups", {"written": 0, "zopfli": [], "bytes_spare": 0})
    for mid in changed_maps:
        slot = bt_setup.SETUP_ASSET_BASE + mid
        room = len(slots[slot]["stored"])
        data = bt_setup.build_setup(setups[mid])
        z = None if FORCE_ZOPFLI else bt_rebuild.rarezip_fit(data, room)
        if z is None or len(z) > room:
            z = zopfli_rarezip(data)
            st["zopfli"].append(bt_setup.map_label(mid))
        if len(z) > room:
            raise SystemExit("%s needs %d bytes but its space holds %d; try another seed"
                             % (bt_setup.map_label(mid), len(z), room))
        at = base + (offs[slot] >> 8) * 4
        rom[at:at + room] = bt_setup.xor_setup(z, mid) + bt_rebuild.ASSET_PAD * (room - len(z))
        st["written"] += 1
        st["bytes_spare"] += room - len(z)


def build_rom(base, setups, changed_maps, code_files, meta, untamper=True):
    tmp = tempfile.mkdtemp(prefix="bt_randomize_")
    try:
        bd = os.path.join(tmp, "code", "bin", "overlays")
        os.makedirs(bd)
        for rel, b in code_files.items():
            open(os.path.join(tmp, "code", "bin", rel), "wb").write(b)
        json.dump(meta, open(os.path.join(tmp, "code", "overlays.json"), "w"))
        rom = bytearray(base)
        report = {}
        write_setups_in_place(rom, setups, changed_maps, report)
        bt_rebuild.rebuild_code(rom, base, tmp, report, untamper=untamper)
        crc = bt_rebuild.fix_header_crc(rom)
        if bytes(rom[0x10:0x18]) != bytes(base[0x10:0x18]):
            raise AssertionError("the header checksum changed (%08X %08X)" % crc)
        return rom, report
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def describe(slot):
    o = slot["obj"]
    p = o["position"]
    return "%s (%d, %d, %d)" % (bt_setup.map_label(slot["map"]), p["x"], p["y"], p["z"])


def item_name(s):
    if s["cid"] == 6:
        return "%s %d of %s" % (LABELS[s["kind"]], s["num"], LEVEL_NAMES[s["level"]])
    return "%s %d" % (LABELS[s["kind"]], s["num"])


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("rom", help="the Banjo-Tooie (USA) ROM")
    ap.add_argument("out", help="randomized z64 to write")
    ap.add_argument("--seed", help="any text or number; the same seed and options give the same ROM "
                                   "(default: a random seed, printed)")
    ap.add_argument("--spoiler", help="spoiler log path without extension (default: next to the output ROM)")
    ap.add_argument("--items", default=",".join(ITEM_KINDS),
                    help="item kinds to shuffle, comma separated (default: %(default)s)")
    ap.add_argument("--within-world", action="store_true", help="keep every item inside its own world")
    ap.add_argument("--no-moves", action="store_true", help="leave Jamjars' silos where they are")
    ap.add_argument("--no-characters", action="store_true", help="leave Cheato and Honey B where they are")
    ap.add_argument("--no-logic", action="store_true",
                    help="skip the check that every world's Jiggy cost can be paid in order")
    a = ap.parse_args()

    kinds = [k.strip() for k in a.items.split(",") if k.strip()]
    bad = [k for k in kinds if k not in ITEM_KINDS]
    if bad:
        ap.error("unknown item kinds %s (choose from %s)" % (bad, ", ".join(ITEM_KINDS)))
    seed = a.seed if a.seed is not None else str(random.SystemRandom().randrange(10 ** 9))
    base = bx.load_rom(a.rom)
    sha1 = hashlib.sha1(base).hexdigest()
    if sha1 != bx.USA_SHA1:
        print("WARNING: this is not the Banjo-Tooie USA ROM these offsets are for (sha1 %s)." % sha1)

    print("Reading the ROM ...")
    overlays, code_files, meta = code_inputs(base)
    gt = GameTables(base, overlays)
    setups = load_setups(base)
    items, moves, chars, skipped = catalog(setups, gt, set(kinds))
    options = {"items": kinds, "within_world": a.within_world, "moves": not a.no_moves,
               "characters": not a.no_characters, "logic": not a.no_logic}
    rng = random.Random("bt_randomize v1|%s|%s" % (seed, json.dumps(options, sort_keys=True)))

    tries = 0
    while True:
        tries += 1
        assignment = assign_items(items, rng, a.within_world)
        if a.no_logic or jiggy_gates_ok(items, assignment, gt):
            break
        if tries >= 5000:
            raise SystemExit("Could not find a shuffle where every world can be opened; try --no-logic")
    move_perm = derangement(len(moves), rng) if not a.no_moves else list(range(len(moves)))
    char_perm = derangement(len(chars), rng) if not a.no_characters else list(range(len(chars)))

    changed = set()
    spoiler = {"seed": seed, "options": options, "base_sha1": sha1, "items": [], "moves": [], "characters": [],
               "left_in_place": []}
    for loc, it in sorted(assignment.items()):
        L, I = items[loc], items[it]
        if loc != it:
            place(setups, L, I, keep_rotation=False)
            changed.add(L["map"])
        spoiler["items"].append({"item": item_name(I), "kind": I["kind"], "number": I["num"],
                                 "from": describe(I), "to": describe(L), "to_world": LEVEL_NAMES[L["level"]]})
    for group, perm, key in ((moves, move_perm, "moves"), (chars, char_perm, "characters")):
        srcs = [copy.deepcopy(s) for s in group]
        for i, j in enumerate(perm):
            if i != j:
                place(setups, group[i], srcs[j], keep_rotation=True)
                changed.add(group[i]["map"])
            S = srcs[j]
            nm = S["obj"]["type_name"]
            if key == "moves":
                nm = "%s silo %d" % (nm, S["obj"]["radius"] - 49)
            spoiler[key].append({"who": nm, "from": describe(S), "to": describe(group[i])})
    for s in skipped:
        if s["why"] != "kind not selected":
            spoiler["left_in_place"].append({"item": item_name(s), "at": describe(s), "why": s["why"]})

    print("Shuffled %d items, %d silos, %d characters (%d draw%s); %d maps changed"
          % (len(items), len(moves) if not a.no_moves else 0, len(chars) if not a.no_characters else 0,
             tries, "" if tries == 1 else "s", len(changed)))
    print("Building the ROM ...")
    rom, report = build_rom(base, setups, sorted(changed), code_files, meta)
    open(a.out, "wb").write(rom)
    spoiler["out_sha1"] = hashlib.sha1(rom).hexdigest()
    st = report["setups"]
    print("Wrote %d maps into their original space (%d with zopfli); header checksum unchanged, so emulators "
          "still recognise the game" % (st["written"], len(st["zopfli"])))

    sp = a.spoiler or os.path.splitext(a.out)[0] + ".spoiler"
    json.dump(spoiler, open(sp + ".json", "w"), indent=1)
    with open(sp + ".txt", "w") as f:
        f.write("Banjo-Tooie randomizer spoiler log\nSeed: %s\nOptions: %s\nROM sha1: %s\n\n"
                % (seed, json.dumps(options), spoiler["out_sha1"]))
        f.write("== Items (%d) ==\n" % len(spoiler["items"]))
        for e in sorted(spoiler["items"], key=lambda e: e["to"]):
            f.write("%-40s <- %s   (was at %s)\n" % (e["to"], e["item"], e["from"]))
        for key, title in (("moves", "Jamjars silos"), ("characters", "Characters")):
            f.write("\n== %s (%d) ==\n" % (title, len(spoiler[key])))
            for e in spoiler[key]:
                f.write("%-40s <- %s   (was at %s)\n" % (e["to"], e["who"], e["from"]))
        f.write("\n== Left in place (%d) ==\n" % len(spoiler["left_in_place"]))
        for e in spoiler["left_in_place"]:
            f.write("%-28s %-40s %s\n" % (e["item"], e["at"], e["why"]))
    print("Seed %s\nWrote %s (sha1 %s)\nSpoiler log: %s.txt and %s.json" % (seed, a.out, spoiler["out_sha1"], sp, sp))


if __name__ == "__main__":
    main()
