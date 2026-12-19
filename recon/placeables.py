r"""List the placeables of the area you're standing in, with every bit of text found on them.

Usage (game running, you in game, standing near some gathering nodes):
    python recon\placeables.py

Read-only, like the GPS: it opens nwmain.exe with a read handle, finds the placeable objects
of the current area by their class, and for each one reads the text its fields point to. It
saves nothing but its report (Documents\\NWN GPS\\logs\\placeables-<time>.txt), which shows:
  - per field offset, how many placeables have text there and some sample values, so the
    name (and maybe the tag or resref) offsets stand out;
  - per placeable, its position, distance from you and its texts.
Only placeable objects are read: nothing about your account, character sheet or inventory.
"""
import math
import string
import struct
import sys
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from nwngps import layout as L  # noqa: E402
from nwngps.config import LOG_DIR  # noqa: E402
from nwngps.memory import GameMemory  # noqa: E402

OBJ_SPAN = 0x400          # bytes of each placeable looked at for text pointers / inline text
MAX_TEXT = 96             # longest text kept
PRINTABLE = set(string.printable.encode()) - set(b"\t\n\r\x0b\x0c")


def text_at(mem, p):
    """A short printable C string at p, else None."""
    if not p or p < 0x10000 or p > 0x7FFFFFFFFFFF:
        return None
    b = mem.read(p, MAX_TEXT + 1)
    if not b:
        return None
    s = b.split(b"\0", 1)[0]
    if len(s) < 2 or len(s) > MAX_TEXT or not all(c in PRINTABLE for c in s):
        return None
    return s.decode("latin-1")


def inline_texts(raw):
    """(offset, text) for runs of 3+ printable bytes inside the object itself (resrefs, tags)."""
    out, start = [], None
    for i, c in enumerate(raw + b"\0"):
        if c in PRINTABLE and c != 0:
            start = i if start is None else start
        else:
            if start is not None and i - start >= 3 and (i < len(raw) and raw[i] == 0):
                out.append((start, raw[start:i].decode("latin-1")))
            start = None
    return out


def texts(mem, obj):
    """{('ptr'|'ptr2'|'inline', offset): text} for one object."""
    raw = mem.read(obj, OBJ_SPAN) or b""
    found = {}
    for off in range(0x50, len(raw) - 7, 8):
        q = struct.unpack_from("<Q", raw, off)[0]
        t = text_at(mem, q)
        if t:
            found[("ptr", off)] = t
            continue
        # a pointer to a CExoString / small struct whose first word points at the text
        q2 = mem.u64(q) if 0x10000 < q < 0x7FFFFFFFFFFF else None
        t = text_at(mem, q2)
        if t:
            found[("ptr2", off)] = t
    for off, t in inline_texts(raw[0x50:]):
        found[("inline", off + 0x50)] = t
    return found


def current_area(mem):
    p = mem.u64(mem.base + L.G_APP_MANAGER)
    for off in L.CHAIN_CLIENT_INTERNAL:
        p = mem.u64(p + off) if p else None
    mod = mem.u64(p + L.INTERNAL_MODULE) if p else None
    area = mem.u64(mod + L.MODULE_CURRENT_AREA) if mod else None
    if not area or mem.u64(area) != mem.base + L.VTABLES["CNWCArea"]:
        return None, None
    return area, mem.exostring(area + L.AREA_NAME)


def main():
    mem = GameMemory()
    try:
        area, name = current_area(mem)
        if not area:
            print("Not in an area (log in first).")
            return
        print(f"Area: {name}. Looking for its placeables (reads the game's memory once, ~10-30 s)...")
        vt_pl, vt_cr = mem.base + L.VTABLES["CNWCPlaceable"], mem.base + L.VTABLES["CNWCCreature"]
        placeables, creatures = [], []
        for obj, vt in mem.scan_ptrs([vt_pl, vt_cr]):
            if mem.u64(obj + L.OBJ_AREA) != area:
                continue
            (placeables if vt == vt_pl else creatures).append(obj)
        pid = None
        p = mem.u64(mem.base + L.G_APP_MANAGER)
        for off in L.CHAIN_CLIENT_INTERNAL:
            p = mem.u64(p + off) if p else None
        if p:
            pid = mem.u32(p + L.INTERNAL_PLAYER_ID)
        me = next((c for c in creatures if mem.u32(c + L.OBJ_ID) == pid), None)
        here = struct.unpack("<fff", mem.read(me + L.OBJ_POS, 12)) if me else None

        rows = []
        by_off = defaultdict(list)
        for obj in sorted(set(placeables)):
            pos = struct.unpack("<fff", mem.read(obj + L.OBJ_POS, 12) or b"\0" * 12)
            t = texts(mem, obj)
            d = math.dist(pos[:2], here[:2]) if here else None
            rows.append((d if d is not None else 1e9, obj, pos, t))
            for k, v in t.items():
                by_off[k].append(v)
        rows.sort()
    finally:
        mem.close()

    out = [f"Placeables in {name}: {len(rows)}"
           + (f"   (you at {here[0]:.1f}, {here[1]:.1f})" if here else "   (your position not found)"), ""]
    out.append("== Fields with text, by how many placeables have them ==")
    for (kind, off), vals in sorted(by_off.items(), key=lambda kv: -len(kv[1])):
        samples = list(dict.fromkeys(vals))[:8]
        out.append(f"{kind:6} +0x{off:03X}  {len(vals):4}  " + " | ".join(repr(s) for s in samples))
    out += ["", "== Each placeable, nearest you first =="]
    for d, obj, pos, t in rows:
        dist = f"{d:6.1f} m" if d < 1e8 else "   ? m"
        out.append(f"{dist}  at ({pos[0]:6.1f}, {pos[1]:6.1f})  "
                   + "  ".join(f"{k[0]}+0x{k[1]:03X}={v!r}" for k, v in sorted(t.items(), key=lambda kv: kv[0][1])))
    report = "\n".join(out)
    print(report)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    f = LOG_DIR / time.strftime("placeables-%Y-%m-%d_%H%M%S.txt")
    f.write_text(report + "\n", encoding="utf-8", newline="\n")
    print(f"\nSaved to {f}")


if __name__ == "__main__":
    main()
