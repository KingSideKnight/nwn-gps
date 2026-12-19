r"""Measure how far away the game loads placeables: log each one appearing and disappearing.

Usage (in game; walk toward and away from things, indoors and outdoors):
    python recon\load_range.py [seconds]      (default 600)

Read-only, like the GPS. Twice a second it looks up every placeable of the area you're in in
the client's object table. A placeable the game has dropped (out of range) isn't in the table;
its position is remembered from when it was. Each appear / disappear is logged with your
distance to it at that moment, to Documents\NWN GPS\logs\load-range-<time>.txt, and a summary
per area is printed at the end: the farthest anything appeared and the nearest anything vanished.
"""
import math
import struct
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from nwngps import layout as L, objects  # noqa: E402
from nwngps.config import LOG_DIR  # noqa: E402
from nwngps.session import IN_GAME, Session  # noqa: E402

POLL = 0.5


def main():
    seconds = float(sys.argv[1]) if len(sys.argv) > 1 else 600
    s = Session(log=lambda m: None)
    s.read_party = False
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = LOG_DIR / time.strftime("load-range-%Y-%m-%d_%H%M%S.txt")
    out = open(path, "w", encoding="utf-8", newline="\n")

    def log(line):
        line = time.strftime("%H:%M:%S ") + line
        print(line, flush=True)
        out.write(line + "\n")
        out.flush()

    known = {}          # oid -> (x, y, name) last seen loaded
    loaded = set()
    area = None
    stats = {}          # area name -> {"appear": [d], "vanish": [d]}
    end = time.time() + seconds
    log(f"logging for {seconds:.0f} s to {path}")
    while time.time() < end:
        snap = s.poll()
        if snap.state != IN_GAME or not s.table or not snap.pos:
            time.sleep(POLL)
            continue
        m, vt = s.mem, s.vt["CNWCPlaceable"]
        if snap.area != area:             # resref: the client reuses one area object for every area
            area, known, loaded = snap.area, {}, set()
            log(f"area: {snap.area_name}  (you at {snap.pos[0]:.1f}, {snap.pos[1]:.1f})")
            first = True
        else:
            first = False
        st = stats.setdefault(snap.area_name, {"appear": [], "vanish": []})
        here = snap.pos[:2]
        now = set()
        ptr = snap.area_ptr
        for oid in objects.area_ids(m, ptr):
            o = s.table.lookup(oid)
            if not o or m.u64(o) != vt or m.u64(o + L.OBJ_AREA) != ptr:
                continue
            b = m.read(o + L.OBJ_POS, 8)
            if not b:
                continue
            x, y = struct.unpack("<ff", b)
            name = m.exostring(o + L.PLC_NAME) or ""
            known[oid] = (x, y, name)
            now.add(oid)
        if not first:
            for oid in now - loaded:
                x, y, name = known[oid]
                d = math.dist(here, (x, y))
                st["appear"].append(d)
                log(f"appear {d:6.1f} m  {name!r} at ({x:.1f}, {y:.1f})")
            for oid in loaded - now:
                if oid not in known:
                    continue
                x, y, name = known[oid]
                d = math.dist(here, (x, y))
                st["vanish"].append(d)
                log(f"vanish {d:6.1f} m  {name!r} at ({x:.1f}, {y:.1f})")
        else:
            far = max((math.dist(here, known[o][:2]) for o in now), default=0)
            log(f"  {len(now)} placeables loaded on arrival, farthest {far:.1f} m")
        # a fixed range R would put every loaded one within R and every dropped one beyond it
        far_in = max((math.dist(here, known[o][:2]) for o in now), default=0)
        near_out = min((math.dist(here, known[o][:2]) for o in set(known) - now), default=None)
        if near_out is not None:
            log(f"bounds farthest loaded {far_in:6.1f} m, nearest dropped {near_out:6.1f} m")
        loaded = now
        time.sleep(POLL)
    log("== summary ==")
    for name, st in stats.items():
        a, v = st["appear"], st["vanish"]
        log(f"{name}: {len(a)} appeared, farthest {max(a):.1f} m; " if a else f"{name}: none appeared; ")
        log(f"    {len(v)} vanished, nearest {min(v):.1f} m" if v else "    none vanished")
    out.close()
    if s.mem:
        s.mem.close()


if __name__ == "__main__":
    main()
