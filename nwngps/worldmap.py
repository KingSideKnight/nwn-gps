"""World map: recorded areas stitched together by their edge transitions.

Two areas are placed side by side when a transition leaves one near an edge and
arrives near the opposite edge of the other (north->south, east->west, ...); the
areas are made to abut exactly and are offset along the shared edge by the
transition points. Areas reached through doors (interiors) can't be placed
geographically; they are attached as markers at their door in the parent area.

World coordinates: metres, x east, y north. Each area has an origin (its SW corner).
"""
import bisect
import functools
import math
from collections import deque
from dataclasses import dataclass, field

from PIL import Image, ImageDraw, ImageFont

try:
    import numpy as np
except ImportError:                    # running from source without numpy: the slow way
    np = None

CONFLICT = 15.0      # metres: a link that would put an already-placed area this far off disagrees
from .route import arrived_at_exit

EXIT_EDGE = 20.0     # metres: an exit this close to an edge counts as an edge exit
ENTRY_EDGE = 25.0    # entry waypoints are often placed further in
LINE_PAD = 6         # pixels: room kept between an area's name and a dashed line (see _place_names)
LABEL_GAP = 6       # pixels kept clear between two area names on one line
SAME_DEPTH = 5.0    # metres: an exit this close to as far from two opposite edges is off neither
OPPOSITE = {"N": "S", "S": "N", "E": "W", "W": "E"}
OVERLAP_TOL = 2.0    # metres: areas overlapping less than this (rounding, waypoints) are fine
LINE_GAP = 12.0     # metres: joined areas this close still look side by side, so no line
MIN_SHARED = 10.0    # metres of common edge two joined areas keep when one is slid along it
DOOR_NEAR = 3.0      # metres: a link leaving this close to a door goes through that door
DOOR_EDGE = 10.0     # metres: a door further in from every edge than this (one tile) isn't a gate
LINE_COST = 40.0     # metres: an extra join drawn as a line counts as this much more line
TIGHTEN_WORK = 1.5e6  # see _tighten: 1.5 million is about half a second
LONG_LINE = 1000.0   # metres: a line this long counts double when tightening (see _long)
CROSS_COST = 300.0   # metres: a line drawn across some other area counts as this much more line
RING_PART, RING_REACH, RING_STEP = 12, 400.0, 20.0   # see _best_place: blocks searched all round
RING_WORK = 6e4      # see _tighten: areas looked at searching all round; 60,000 is about 0.15 s
MAX_PART = 400       # areas: bigger pieces aren't tried as one block when clearing an overlap


def edge_of(x, y, w_m, h_m, limit):
    d = {"W": x, "E": w_m - x, "S": y, "N": h_m - y}
    k = min(d, key=d.get)
    return k if d[k] <= limit else None


def edges_near(x, y, w_m, h_m, limit, any_depth=False):
    """Every edge within `limit` metres, nearest first: two near a corner. In a narrow area
    near both opposite edges the clearly nearer one counts; about as near to both (the middle
    of a small hall), neither says which way the exit leads."""
    d = {"W": x, "E": w_m - x, "S": y, "N": h_m - y}
    near = [k for k in d if d[k] <= limit]
    if not any_depth:
        near = [k for k in near if OPPOSITE[k] not in near or d[k] < d[OPPOSITE[k]] - SAME_DEPTH]
    return sorted(near, key=d.get)


def crossing_edges(t, size_a, size_b):
    """(exit edge, entry edge) of a link, either None if not at an edge. An exit near a corner
    could be off either edge: the one facing the entry edge wins (Arelith's Quagmire -> Bitter
    Coast leaves 15 m from the west edge and 16.5 m from the north, onto a south edge)."""
    ea = edges_near(t["from_x"], t["from_y"], *size_a, EXIT_EDGE)
    eb = edges_near(t["to_x"], t["to_y"], *size_b, ENTRY_EDGE)
    for x in ea:
        for y in eb:
            if y == OPPOSITE[x]:
                return x, y
    # one end in a narrow area, about as near two opposite edges: the other end's edge says
    # which of the two it is
    for x in ea:
        if OPPOSITE[x] in edges_near(t["to_x"], t["to_y"], *size_b, ENTRY_EDGE, any_depth=True):
            return x, OPPOSITE[x]
    for y in eb:
        if OPPOSITE[y] in edges_near(t["from_x"], t["from_y"], *size_a, EXIT_EDGE, any_depth=True):
            return OPPOSITE[y], y
    return (ea[0] if ea else None), (eb[0] if eb else None)


@dataclass
class World:
    origin: dict = field(default_factory=dict)        # area -> (x, y) of its SW corner
    size: dict = field(default_factory=dict)          # area -> (w_m, h_m)
    cluster: dict = field(default_factory=dict)       # area -> cluster id
    interiors: list = field(default_factory=list)     # (parent area, x, y, interior area)
    conflicts: list = field(default_factory=list)     # (area, neighbour, metres off): links that disagree
    slid: dict = field(default_factory=dict)          # area -> metres moved along its edge to clear an overlap
    links: dict = field(default_factory=dict)         # (a, b) sorted -> (a, (x, y), b, (x, y)): where a join crosses
    moved: dict = field(default_factory=dict)         # area -> (dx, dy) its branch was moved to clear an overlap
    stretched: list = field(default_factory=list)     # (a, b) joins no longer side by side: drawn as a line
    overlaps: list = field(default_factory=list)      # (a, b) overlaps nothing could clear (shouldn't happen)

    def to_world(self, area, x, y):
        o = self.origin.get(area)
        return (o[0] + x, o[1] + y) if o else None

    def bounds(self, cid):
        xs, ys = [], []
        for a, c in self.cluster.items():
            if c == cid:
                (ox, oy), (w, h) = self.origin[a], self.size[a]
                xs += [ox, ox + w]
                ys += [oy, oy + h]
        return min(xs), min(ys), max(xs), max(ys)


def land_links(store):
    """The recorded links as the map should see them, as dicts: a ship (see Store.choice_links) or a
    magic portal by the edge of an area counts as a jump, however it was recorded. It's a way there,
    but it doesn't make the two places neighbours: no line, and it never places anything."""
    choice, spots = store.choice_links(), store.exit_places()
    size = {a: (w * 10, h * 10) for a, (w, h) in spots["sizes"].items()}
    out = []
    for t in map(dict, store.transitions(include_unconfirmed=True)):
        kind, a, b = t["kind"] or "walk", t["from_area"], t["to_area"]
        ship = kind in ("walk", "portal") and t["id"] in choice
        if kind == "portal" and a in size and b in size and not arrived_at_exit(t, spots):
            # off one edge, out in the middle somewhere that doesn't even face it. (Facing edges
            # are a server border whose way in is set well back.)
            ea, eb = crossing_edges(t, size[a], size[b])
            ship = ship or bool(ea and eb and eb != OPPOSITE[ea])
        if ship:
            t["kind"], t["confirmed"] = "jump", 1
        out.append(t)
    return out


def build(store, maps=None):
    """`maps` (a maps.Maps) lets us tell interiors from exteriors by their tileset; only
    exterior<->exterior edge crossings are placed geographically (stairs in a building can
    sit on its edges too)."""
    areas = {r["resref"]: r for r in store.db.execute("SELECT * FROM areas")}
    size = {a: (r["width"] * 10, r["height"] * 10) for a, r in areas.items()
            if isinstance(r["width"], int) and isinstance(r["height"], int)
            and 1 <= r["width"] <= 64 and 1 <= r["height"] <= 64}
    interior = {a: (maps.is_interior(r["tileset"]) if maps else None) for a, r in areas.items()}
    geo = {}          # area -> [(neighbour, own_origin -> neighbour_origin offset, axis it may slide on)]
    door_links = []
    joins = {}
    # Only walk/portal links say where areas are. Untrusted jumps and anything to do with dying
    # are left out entirely (a spell cast at a map edge must not glue two areas together).
    # Most-used links first, so one odd link can't outvote a well-trodden one.
    links = sorted(land_links(store), key=lambda t: -(t["count"] or 1))
    through_door = _door_pairs(store, links, interior)
    deep = _deep_doors(store, links)
    weak = {}         # like geo, for joins through a door well in from the edge (see _deep_doors)
    weak_links = []
    edgewise = set()
    for t in links:
        a, b = t["from_area"], t["to_area"]
        kind = t["kind"] or "walk"
        if a not in size or b not in size or a == b or kind in ("death", "respawn"):
            continue
        if kind == "jump":
            if t["confirmed"]:
                door_links.append(t)       # a trusted portal-like jump: a marker, never geography
            continue
        (wa, ha), (wb, hb) = size[a], size[b]
        ea, eb = crossing_edges(t, size[a], size[b])
        if ea and eb and kind == "portal":
            edgewise.add(t["id"])          # a server portal at the edge: walking on, not a ship
        # Off one edge onto a side edge that doesn't face it (Arelith's Graveyard west edge ->
        # Lowland Swamps (South), arriving on its south edge): land next door, but the two maps
        # don't agree which way round. Placed off the side walked out of, as a weak join.
        if (ea and eb and not interior.get(a) and not interior.get(b)
                and tuple(sorted((a, b))) not in through_door):
            key = tuple(sorted((a, b)))
            if ea == "N":
                off = (t["from_x"] - t["to_x"], ha)
            elif ea == "S":
                off = (t["from_x"] - t["to_x"], -hb)
            elif ea == "E":
                off = (wa, t["from_y"] - t["to_y"])
            else:
                off = (-wb, t["from_y"] - t["to_y"])
            axis = "x" if ea in "NS" else "y"        # areas joined N/S can slide east-west, and vice versa
            crossing = (a, (t["from_x"], t["from_y"]), b, (t["to_x"], t["to_y"]))
            if key in deep or eb != OPPOSITE[ea]:
                weak.setdefault(a, []).append((b, off, axis, crossing))
                weak.setdefault(b, []).append((a, (-off[0], -off[1]), axis, crossing))
                weak_links.append(t)
                continue
            geo.setdefault(a, []).append((b, off, axis))
            geo.setdefault(b, []).append((a, (-off[0], -off[1]), axis))
            joins.setdefault(key, crossing)
        else:
            door_links.append(t)
    w = World(size=size, links=joins)
    overland = land_walked_into(links, size, interior)
    cid = 0

    def starts():
        # place biggest components first so cluster 0 is the main map
        yield from sorted(geo, key=lambda a: -len(geo[a]))
        # then outdoor land walked into that nothing put on the map (a cave mouth onto land
        # already there): a piece of its own, laid beside where it's reached from below
        yield from sorted(a for a in overland if a not in w.origin)
    for start in starts():
        if start in w.origin:
            continue
        w.origin[start], w.cluster[start] = (0.0, 0.0), cid
        placed = [start]
        q = deque([start])
        while True:
            while q:
                a = q.popleft()
                for b, (dx, dy), _axis in geo.get(a, []):
                    want = (w.origin[a][0] + dx, w.origin[a][1] + dy)
                    if b not in w.origin:
                        w.origin[b] = want
                        w.cluster[b] = cid
                        placed.append(b)
                        q.append(b)
                    else:
                        off = math.hypot(w.origin[b][0] - want[0], w.origin[b][1] - want[1])
                        if off > CONFLICT and a < b:      # each pair once
                            w.conflicts.append((a, b, round(off, 1)))
            # Only once ordinary crossings are used up (and the land they place has settled): one
            # weak join, to a place nothing else has put on the map, and only if it lands on open
            # ground. A cave mouth "beside" its door lands on the land already there (the Quagmire
            # on Lizardfolk Village): it is left out, and hangs off its door instead.
            _settle(w, geo, cid)
            def fits(a, b, off):
                x, y = w.origin[a][0] + off[0], w.origin[a][1] + off[1]
                box = (x, y, x + size[b][0], y + size[b][1])
                return not any(_boxes_hit(box, _box(w, o)) for o in placed)
            step = next(((a, b, off, axis, crossing) for a in placed
                         for b, off, axis, crossing in weak.get(a, ())
                         if b not in w.origin and fits(a, b, off)), None)
            if not step:
                break
            a, b, off, axis, crossing = step
            w.origin[b], w.cluster[b] = (w.origin[a][0] + off[0], w.origin[a][1] + off[1]), cid
            geo.setdefault(a, []).append((b, off, axis))
            geo.setdefault(b, []).append((a, (-off[0], -off[1]), axis))
            w.links.setdefault(tuple(sorted((a, b))), crossing)
            placed.append(b)
            q.append(b)
        # weak joins between places put on the map some other way are still ways across:
        # drawn as a line if the two don't end up side by side
        for a in placed:
            for b, _off, _axis, crossing in weak.get(a, ()):
                key = tuple(sorted((a, b)))
                if w.cluster.get(b) == cid and key not in w.links:
                    w.links[key] = crossing
                    if _needs_line(w, a, b):
                        w.stretched.append(key)
        cid += 1
    door_links += [t for t in weak_links if tuple(sorted((t["from_area"], t["to_area"]))) not in w.links]
    _attach_pieces(w, door_links, edgewise)
    # a walk between two places now on the same map that isn't a join yet (one placed some other
    # way, a piece joined on above): a join, drawn as a line unless the two sit side by side
    for t in door_links:
        a, b = t["from_area"], t["to_area"]
        key = tuple(sorted((a, b)))
        if ((t["kind"] or "walk") == "walk" or t["id"] in edgewise) and a != b and key not in w.links \
                and a in w.origin and b in w.origin and w.cluster[a] == w.cluster[b]:
            w.links[key] = (a, (t["from_x"], t["from_y"]), b, (t["to_x"], t["to_y"]))
            if _needs_line(w, a, b):
                w.stretched.append(key)
    for c in set(w.cluster.values()):
        _tighten(w, c)
    # interiors: attach each unplaced area to the first placed area that leads into it
    for t in door_links:
        a, b = t["from_area"], t["to_area"]
        if a in w.origin and b not in w.origin and not any(i[3] == b for i in w.interiors):
            w.interiors.append((a, t["from_x"], t["from_y"], b))
    # second level: interiors of interiors attach at their parent's door position
    changed = True
    while changed:
        changed = False
        placed_int = {i[3]: i for i in w.interiors}
        for t in door_links:
            a, b = t["from_area"], t["to_area"]
            if a in placed_int and b not in w.origin and b not in placed_int:
                p = placed_int[a]
                w.interiors.append((p[0], p[1], p[2], b))
                changed = True
    return w


def land_walked_into(links, size, interior):
    """Outdoor areas that belong on the world map because you walked into them from other
    outdoor land: across the edge of both, or through caves and buildings in between (Arelith's
    Brogendenstein Gates -> Golden Hall -> Brogendenstein). Somewhere entered by a door in the
    middle of an area (a colosseum), a teleport or a ship can hang off where you arrive from."""
    out = set()
    group = {}                                  # indoor area -> its group (union-find)

    def root(x):
        group.setdefault(x, x)
        while group[x] != x:
            group[x] = group[group[x]]
            x = group[x]
        return x
    touching = []                               # (indoor area, outdoor area)
    for t in links:
        a, b, kind = t["from_area"], t["to_area"], t["kind"] or "walk"
        if a == b or a not in size or b not in size or kind not in ("walk", "portal"):
            continue
        edges = all(crossing_edges(t, size[a], size[b]))
        if kind == "portal" and not edges:
            continue                            # a ship or a magic portal
        ia, ib = interior.get(a), interior.get(b)
        if ia is False and ib is False:
            if edges:
                out.update((a, b))
        elif ia and ib:
            group[root(a)] = root(b)
        elif ia and ib is False:
            touching.append((a, b))
        elif ib and ia is False:
            touching.append((b, a))
    reach = {}
    for i, o in touching:
        reach.setdefault(root(i), set()).add(o)
    for outs in reach.values():
        if len(outs) > 1:
            out |= outs
    return out


def check(world, store, maps=None):
    """What a player would report as "it didn't link", as text, one line per problem: outdoor
    land walked into (see land_walked_into) that isn't on the map, a walk between two places on the map that leaves
    them on separate maps, or neither side by side (the right way round) nor joined by a line,
    and areas drawn on top of each other. The GPS logs these whenever it builds the map."""
    areas = {r["resref"]: r for r in store.db.execute("SELECT resref, name, tileset FROM areas")}

    def name(a):
        return areas[a]["name"] if a in areas else a

    links = land_links(store)
    interior = {a: (maps.is_interior(r["tileset"]) if maps else None) for a, r in areas.items()}
    out = [f"off the map: {name(a)} (outdoor land walked into)"
           for a in land_walked_into(links, world.size, interior) if a not in world.origin]
    for t in links:
        a, b, kind = t["from_area"], t["to_area"], t["kind"] or "walk"
        if kind not in ("walk", "portal") or a == b or a not in world.size or b not in world.size:
            continue
        if kind == "portal" and not all(crossing_edges(t, world.size[a], world.size[b])):
            continue                                  # a ship or a magic portal, not a walk
        if a not in world.origin or b not in world.origin:
            continue
        key = tuple(sorted((a, b)))
        if world.cluster[a] != world.cluster[b]:
            out.append(f"on separate maps: {name(a)} -> {name(b)}")
        elif key in world.stretched:
            continue
        elif key not in world.links:
            out.append(f"no line: {name(a)} -> {name(b)} (not on record as a join)")
        elif _needs_line(world, a, b):
            out.append(f"no line: {name(a)} -> {name(b)} (apart, or the wrong way round)")
    for cid in set(world.cluster.values()):
        for a, b in _overlapping(world, [x for x, c in world.cluster.items() if c == cid]):
            out.append(f"on top of each other: {name(a)} / {name(b)}")
    return sorted(set(out))


def _attach_pieces(w, door_links, edgewise=()):
    """Lay each separate piece of land beside the piece it's walked to from. A piece is only
    reached by stairs, a cave or a door (Arelith's Thousand Stair -> Quarry), so the map could only
    show it on its own; now the smaller piece is moved next to the other, its end of the link as
    close to the other end as it fits without covering anything, and the two ends are joined by
    a dashed line. Walked links only, most used first: teleports and server portals (a ship from
    Cordor to the Southern Peninsula) don't make two places neighbours.

    A walk through buildings, caves or tunnels counts too (Brogendenstein Gates -> Golden Hall ->
    Brogendenstein): areas that aren't on the map join the two doors they're entered by, after
    every direct link has had its turn."""
    members = {}
    for a, c in w.cluster.items():
        members.setdefault(c, []).append(a)
    walked = sorted((t for t in door_links if (t["kind"] or "walk") == "walk" or t["id"] in edgewise),
                    key=lambda t: -(t["count"] or 1))
    ways = [(t["from_area"], (t["from_x"], t["from_y"]), t["to_area"], (t["to_x"], t["to_y"])) for t in walked
            if t["from_area"] in w.origin and t["to_area"] in w.origin]
    ways += _ways_through(w, walked)
    while True:
        for a, pa, b, pb in ways:
            ca, cb = w.cluster[a], w.cluster[b]
            if ca != cb:
                break
        else:
            return
        small, big = sorted((ca, cb), key=lambda c: (len(members[c]), -c))
        # every way between the two pieces: try lining the small piece up on each, pushed clear
        # along either axis, and keep the spot whose lines are shortest in all (Arelith's Bramble
        # Woods and Deep Thicket lead into Cordor Frontier and the Western Outskirts both)
        between = []
        for x, px, y, py in ways:
            if {w.cluster[x], w.cluster[y]} == {small, big}:
                between.append(((x, px), (y, py)) if w.cluster[x] == small else ((y, py), (x, px)))
        best = _best_spot(w, members[small], members[big], between)
        if best is None:                          # nothing fits cleanly: the old way
            (sa, sp), (ba, bp) = between[0]
            here, there = w.to_world(sa, *sp), w.to_world(ba, *bp)
            move = (there[0] - here[0], there[1] - here[1])
            _shift(w, members[small], move)
            clear = _free_shift(w, members[small], members[big], prefer=None)
            if clear:
                _shift(w, members[small], clear)
        else:
            _shift(w, members[small], best)
        keep, gone = min(ca, cb), max(ca, cb)
        for x in members[gone]:
            w.cluster[x] = keep
        members[keep] += members.pop(gone)
        key = tuple(sorted((a, b)))
        if key not in w.links:
            w.links[key] = (a, pa, b, pb)
            w.stretched.append(key)


def _blocks(w, members):
    """Areas of a cluster grouped by the joins drawn without a line (side by side): each block
    can be moved as one without pulling any two of its areas apart."""
    up = {a: a for a in members}

    def root(x):
        while up[x] != x:
            up[x] = up[up[x]]
            x = up[x]
        return x
    for a, _, b, _ in w.links.values():
        if a in up and b in up and not _needs_line(w, a, b):
            up[root(a)] = root(b)
    out = {}
    for a in members:
        out.setdefault(root(a), []).append(a)
    return list(out.values())


def _tighten(w, cid, rounds=4):
    """Shorten the lines. Areas are laid out one join at a time, and a piece joined on late (a cave
    mouth, a region reached two ways) goes wherever there was room then, so crowded parts of the
    map end up with long lines (Arelith's Bendir Dale: 768 m). Each block of areas sitting side by
    side (see _blocks), smallest first, is tried at clear spots near where its lines lead (see
    _best_place) and moved where they cost least in all (see _long; LINE_COST per line, so landing
    side by side beats any line; CROSS_COST per line run across some other area). Repeated while it helps: a block moved can make room for
    another, or join one, and then they move as one. The biggest block stays put. A huge map
    stops after TIGHTEN_WORK (and searching all round after RING_WORK), at the same point every
    time, so the map doesn't change by itself."""
    members = [a for a, c in w.cluster.items() if c == cid]
    if len(members) < 2:
        return
    work = 0                                # areas compared, roughly: a huge map stops early
    tried = []                              # areas looked at searching all round (see _best_place)
    for round_ in range(rounds):
        better = False
        blocks = _blocks(w, members)
        if len(blocks) < 2:
            break
        largest = max(map(len, blocks))
        for part in sorted(blocks, key=len):
            if len(part) == largest or len(part) > MAX_PART:
                continue                    # the rest of the map stays put; everything else moves to it
            inside = set(part)
            ways = [(a, b) for a, _, b, _ in w.links.values()
                    if (a in inside) != (b in inside) and w.cluster.get(a) == cid and w.cluster.get(b) == cid]
            if not ways:
                continue
            work += len(part) * len(members) * min(len(ways), 8) ** 2
            if work > TIGHTEN_WORK:
                break
            spot = _best_place(w, part, [m for m in members if m not in inside], ways,
                               ring=not round_ and sum(tried) < RING_WORK, tried=tried)
            if spot:
                _shift(w, part, spot)
                better = True
        if not better:
            break
    w.stretched[:] = [k for k in w.stretched if w.cluster.get(k[0]) != cid]
    for key, (a, _, b, _) in w.links.items():
        if w.cluster.get(a) == cid and w.cluster.get(b) == cid and _needs_line(w, a, b):
            w.stretched.append(key)


def _best_place(w, part, rest, ways, nudge=40.0, ring=True, tried=None):
    """Shift for block `part` that leaves its joins `ways` (to areas in `rest`) costing the least
    line (see _line_len), clear of every area of `rest`; None if none does better than where it is.
    Tried: each join lined up end to end (side by side, for a crossing at an edge), and a little
    to either side, each pushed the shortest way clear along x or y; if a line still runs across
    some other area and `ring`, every clear spot out to RING_REACH all round. `tried`: a list the
    number of areas looked at searching all round is added to."""
    grid = _Grid({k: _box(w, k) for k in rest})
    boxes = [_box(w, a) for a in part]
    inside = set(part)
    others = [_join_line(w, k) for k in w.links if k[0] not in inside and k[1] not in inside
              and k[0] in grid.boxes and k[1] in grid.boxes and _needs_line(w, *k)]
    others = [(p, q, (min(p[0], q[0]), min(p[1], q[1]), max(p[0], q[0]), max(p[1], q[1]))) for p, q in others]
    outer = (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))
    spent = [0]                     # boxes looked at, for _tighten's count of work done

    def score(sx, sy, limit=math.inf):
        """(line cost, lines run across another area) with the block moved by (sx, sy); stops
        counting once it all costs `limit` or more."""
        _shift(w, part, (sx, sy))
        lengths = [_line_len(w, a, b) for a, b in ways]
        c, n = sum(map(_long, lengths)), 0
        if c >= limit:
            _shift(w, part, (-sx, -sy))
            return c, 0
        for (a, b), length in zip(ways, lengths):
            if length:                      # a line: does it run across some other area?
                p, q = _join_line(w, tuple(sorted((a, b))))
                n += len(_crossed(grid, p, q, (a, b), spent))
                n += sum(_seg_hits(p, q, _box(w, x)) for x in part if x not in (a, b))
                if c + CROSS_COST * n >= limit:
                    break                   # costs too much already
        _shift(w, part, (-sx, -sy))
        if c + CROSS_COST * n >= limit:
            return c, n
        o = (outer[0] + sx, outer[1] + sy, outer[2] + sx, outer[3] + sy)
        spent[0] += len(others) // 8 + len(part)
        near = [(p, q) for p, q, s in others if s[0] < o[2] and s[2] > o[0] and s[1] < o[3] and s[3] > o[1]]
        if near:                            # other lines the block would now sit on
            moved = [(b[0] + sx, b[1] + sy, b[2] + sx, b[3] + sy) for b in boxes]
            n += sum(_seg_hits(p, q, b) for p, q in near for b in moved)
        return c, n

    def cost(sx, sy, limit=math.inf):
        c, n = score(sx, sy, limit)
        return c + CROSS_COST * n
    now = cost(0.0, 0.0)
    best = None
    seen = set()
    lined = []                      # the shift that lines each way up end to end
    for a, b in ways[:8]:
        x, px, y, py = w.links[tuple(sorted((a, b)))]
        p, q = w.to_world(x, *px), w.to_world(y, *py)
        lined.append((q[0] - p[0], q[1] - p[1]) if x in part else (p[0] - q[0], p[1] - q[1]))
    # pulled two ways (Arelith's Cordor Frontier, between Bendir Dale and Cordor): halfway, and
    # the middle of them all
    bases = [(bx + ox, by + oy) for bx, by in lined
             for ox, oy in ((0, 0), (nudge, 0), (-nudge, 0), (0, nudge), (0, -nudge))]
    bases += [((u[0] + v[0]) / 2, (u[1] + v[1]) / 2) for i, u in enumerate(lined) for v in lined[i + 1:]]
    if len(lined) > 2:
        bases.append((sum(u[0] for u in lined) / len(lined), sum(u[1] for u in lined) / len(lined)))

    def free(sx, sy):
        spent[0] += len(boxes)
        return not any(grid.hits((b[0] + sx, b[1] + sy, b[2] + sx, b[3] + sy)) for b in boxes)
    push = _Pusher(boxes, [_box(w, k) for k in rest])
    for base in bases:
        spots = [base] if free(*base) else push.clear(*base)
        for spot in spots:
            if (round(spot[0], 1), round(spot[1], 1)) in seen:
                continue
            seen.add((round(spot[0], 1), round(spot[1], 1)))
            c = cost(*spot, limit=min(now, best[0]) if best else now)
            if c < now - 1.0 and (best is None or c < best[0] - 0.01) and free(*spot):
                best = (c, spot)
    if ring and len(part) <= RING_PART and score(*(best[1] if best else (0.0, 0.0)))[1]:
        # still a line across some other area, which reads as a join to that area (Arelith's Lake
        # Benwick landed past the Lower Mountains, its line from the Southern Crossroads drawn
        # right over them): look all round each lined-up spot for one where the line runs clear.
        # (Not there, nothing better: the Crossroads is boxed in, so the line stays, drawn on a
        # dark track that shows over any ground; see _joins.)
        spent[0] = 0
        for bx, by in lined[:2]:
            for r in range(1, int(RING_REACH / RING_STEP) + 1):
                if best and (r - 1) * RING_STEP > best[0]:
                    break                   # every spot further out costs more line than that
                for i in range(-r, r + 1):
                    for dx, dy in ((i, -r), (i, r), (-r, i), (r, i)):
                        spot = (bx + dx * RING_STEP, by + dy * RING_STEP)
                        if not free(*spot):
                            continue
                        c = cost(*spot, limit=min(now, best[0]) if best else now)
                        if c < now - 1.0 and (best is None or c < best[0] - 0.01):
                            best = (c, spot)
        if tried is not None:
            tried.append(spent[0])
    return best[1] if best else None


def _join_line(w, key):
    """The line for join `key`, exit to entry, in world metres."""
    a, pa, b, pb = w.links[key]
    return w.to_world(a, *pa), w.to_world(b, *pb)


def _seg_hits(p, q, box):
    """Does the segment p-q run through `box` (not just along or onto its edge)?"""
    t0, t1 = 0.0, 1.0
    for d, lo, hi, s in ((q[0] - p[0], box[0], box[2], p[0]), (q[1] - p[1], box[1], box[3], p[1])):
        lo, hi = lo + OVERLAP_TOL, hi - OVERLAP_TOL
        if lo >= hi:
            return False
        if abs(d) < 1e-9:
            if not lo < s < hi:
                return False
            continue
        u, v = (lo - s) / d, (hi - s) / d
        t0, t1 = max(t0, min(u, v)), min(t1, max(u, v))
        if t0 >= t1:
            return False
    return True


def _crossed(grid, p, q, ends=(), spent=None):
    """Areas in `grid` (other than `ends`) that the line p-q runs across. `spent`: a one-item
    list the number of areas looked at is added to."""
    span = (min(p[0], q[0]), min(p[1], q[1]), max(p[0], q[0]), max(p[1], q[1]))
    keys = {k for c in grid._cells(span) for k in grid.cells.get(c, ())}
    if spent is not None:
        spent[0] += len(keys)
    return [k for k in keys if k not in ends and _seg_hits(p, q, grid.boxes[k])]


def crossings(world, cid):
    """Lines of cluster `cid` drawn across some other area: (join, area crossed). Some can't be
    helped (the land doesn't fit on a flat map), but each reads as a join to the wrong area."""
    grid = _Grid({a: _box(world, a) for a, c in world.cluster.items() if c == cid})
    return [(k, x) for k in world.stretched if world.cluster.get(k[0]) == cid
            for x in sorted(_crossed(grid, *_join_line(world, k), ends=k))]


class _Pusher:
    """Where a block of boxes moved by (sx, sy) would be pushed clear of other boxes: the nearest
    spots each way along x and along y (see _clear_moves), with numpy when it's there."""

    def __init__(self, boxes, rest):
        self.boxes, self.rest = boxes, rest
        self.space = _Space.of(rest)
        if np is not None and rest:
            self.P, self.R = np.array(boxes, float), np.array(rest, float)

    def clear(self, sx, sy):
        out = []
        for i in (0, 1):
            spans = self._spans_np(i, sx, sy) if np is not None and self.rest else self._spans(i, sx, sy)
            out += [(sx + d, sy) if i == 0 else (sx, sy + d) for d in _past_runs(spans)]
        return out

    def _spans(self, i, sx, sy):
        spans = []
        for b in self.boxes:
            sb = (b[0] + sx, b[1] + sy, b[2] + sx, b[3] + sy)
            for k in self.space.across(i, sb):
                rb = self.space.boxes[k]
                lo, hi = rb[i] - sb[i + 2], rb[i + 2] - sb[i]     # touching it from below / above
                if hi - lo > 2 * OVERLAP_TOL:
                    spans.append((lo + OVERLAP_TOL, hi - OVERLAP_TOL))
        return spans

    def _spans_np(self, i, sx, sy):
        Q, R, j = self.P + (sx, sy, sx, sy), self.R, 1 - i          # j: across the way it moves
        meet = (np.minimum(Q[:, j + 2, None], R[None, :, j + 2]) - np.maximum(Q[:, j, None], R[None, :, j])) > OVERLAP_TOL
        lo, hi = R[None, :, i] - Q[:, i + 2, None], R[None, :, i + 2] - Q[:, i, None]
        meet &= (hi - lo) > 2 * OVERLAP_TOL
        a, b = lo[meet] + OVERLAP_TOL, hi[meet] - OVERLAP_TOL
        if not a.size:
            return []
        # merged into runs: a new run starts wherever nothing before it reaches that far
        order = np.argsort(a, kind="stable")
        a, b = a[order], b[order]
        reach = np.maximum.accumulate(b)
        start = np.ones(a.size, bool)
        start[1:] = a[1:] >= reach[:-1]
        ends = np.append(np.flatnonzero(start)[1:] - 1, a.size - 1)
        return list(zip(a[start].tolist(), reach[ends].tolist()))


def _long(length):
    """A line's cost when tightening: a very long line counts for more than two half as long (one
    line right across the map reads worse than a few short ones)."""
    return length + length * length / LONG_LINE


def _best_spot(w, part, rest, between, reach=600.0, step=20.0):
    """Shift for piece `part` that clears `rest` with the least line between them in all
    (`between`: ((area in part, point), (area in rest, point)) per way across), searched in
    rings out to `reach` metres around each way lined up end to end. None if nothing's clear."""
    grid = _Grid({k: _box(w, k) for k in rest})
    boxes = [_box(w, a) for a in part]
    ends = [(w.to_world(u, *pu), w.to_world(v, *pv)) for (u, pu), (v, pv) in between]

    def cost(dx, dy):
        return sum(math.hypot(p[0] + dx - q[0], p[1] + dy - q[1]) for p, q in ends)
    best = None
    for p, q in ends[:8]:
        bx, by = q[0] - p[0], q[1] - p[1]
        rings = int(reach / step)
        for r in range(rings + 1):
            if best and r * step - 2 * step > best[0] / max(1, len(ends)):
                break                       # nothing further out can do better
            for i in range(-r, r + 1):
                for dx, dy in ((i, -r), (i, r), (-r, i), (r, i)) if r else ((0, 0),):
                    sx, sy = bx + dx * step, by + dy * step
                    if any(grid.hits((b[0] + sx, b[1] + sy, b[2] + sx, b[3] + sy)) for b in boxes):
                        continue
                    c = cost(sx, sy)
                    if best is None or c < best[0] - 0.01:
                        best = (c, (sx, sy))
    return best[1] if best else None


def _overlapping_between(w, part, rest):
    grid = _Grid({k: _box(w, k) for k in rest})
    return any(grid.hits(_box(w, s)) for s in part)


def _ways_through(w, walked):
    """(area, point, area, point) for each pair of doors on the map that a walk through areas
    off the map (buildings, caves, tunnels) joins: the off-map areas walked between are grouped,
    and every door into a group from the map is joined to every other one."""
    off = {}                                   # off-map area -> the group it's in (union-find)

    def root(x):
        while off[x] != x:
            off[x] = off[off[x]]
            x = off[x]
        return x
    doors = []                                 # (off-map area, map area, point in the map area)
    for t in walked:
        a, b = t["from_area"], t["to_area"]
        ia, ib = a not in w.origin, b not in w.origin
        if ia and ib:
            off.setdefault(a, a)
            off.setdefault(b, b)
            off[root(a)] = root(b)
        elif ib:
            doors.append((b, a, (t["from_x"], t["from_y"])))
        elif ia:
            doors.append((a, b, (t["to_x"], t["to_y"])))
    groups = {}
    for i, area, p in doors:
        off.setdefault(i, i)
    for i, area, p in doors:
        g = groups.setdefault(root(i), [])
        if (area, p) not in g:
            g.append((area, p))
    return [(a, pa, b, pb) for g in groups.values() for k, (a, pa) in enumerate(g) for b, pb in g[k + 1:]
            if a != b]


def _door_pairs(store, links, interior):
    """Pairs of areas (sorted) that a link joins through a door, where at least one of the two
    has a tileset we can't read (custom server tilesets often aren't on disk, so their Interior
    flag is unknown). A shop entered by a door on a street's edge (Arelith's Emma Lane) passes the
    edge test, but it isn't the next stretch of land: it hangs off its door instead. Between two
    areas known to be outdoors a door is a city gate, and those stay on the map."""
    doors = {r[0]: (r[1], r[2]) for r in store.db.execute(
        "SELECT id, x, y FROM pois WHERE kind='door' AND id IN (SELECT via_poi FROM transitions)")}
    out = {tuple(sorted((t["from_area"], t["to_area"]))) for t in links
           if t["via_poi"] in doors
           and math.hypot(doors[t["via_poi"]][0] - t["from_x"], doors[t["via_poi"]][1] - t["from_y"]) <= DOOR_NEAR
           and (interior.get(t["from_area"]) is None or interior.get(t["to_area"]) is None)}
    return out


def _deep_doors(store, links):
    """Pairs of areas (sorted) joined through a door more than DOOR_EDGE metres in from the
    edge, at either end. That may be a cave mouth or a tunnel even when both areas are outdoors
    (Arelith's Jungle Gulch -> Lowland Swamps: 14 m in, and the swamp really lies north of
    Lizardfolk Village), but plenty of real gates sit as far in (Cordor's city gates, the
    Graveyard Gates: 15-19 m). So these joins are weak: `build` uses one only to place an area
    nothing else places, never against an ordinary crossing."""
    deep = {}
    sizes = {r[0]: (r[1] * 10, r[2] * 10) for r in store.db.execute("SELECT resref, width, height FROM areas")
             if isinstance(r[1], int) and isinstance(r[2], int)}
    for pid, area, x, y in store.db.execute("SELECT id, area, x, y FROM pois WHERE kind='door' AND retired IS NULL"):
        if area in sizes:
            w, h = sizes[area]
            if min(x, w - x, y, h - y) > DOOR_EDGE:
                deep.setdefault(area, []).append((x, y))

    def at_deep_door(area, x, y):
        return x is not None and any(math.hypot(dx - x, dy - y) <= DOOR_NEAR for dx, dy in deep.get(area, ()))

    return {tuple(sorted((t["from_area"], t["to_area"]))) for t in links
            if at_deep_door(t["from_area"], t["from_x"], t["from_y"])
            or at_deep_door(t["to_area"], t["to_x"], t["to_y"])}


def overlap(world, a, b):
    """(x, y) metres by which two placed areas' rectangles overlap (<= 0: they don't)."""
    (ax, ay), (aw, ah) = world.origin[a], world.size[a]
    (bx, by), (bw, bh) = world.origin[b], world.size[b]
    return min(ax + aw, bx + bw) - max(ax, bx), min(ay + ah, by + bh) - max(ay, by)


def _settle(w, geo, cid):
    """Arrival waypoints are often well along the edge from the exit (Cordor Frontier -> Bramble
    Woods: 35 m), so lining links up exactly can stack areas on top of each other. An area whose
    joins all run along one axis (e.g. only an east edge) can slide along it without breaking
    any join: slide it the least distance that clears the overlap, keeping MIN_SHARED metres of
    every shared edge.

    The world isn't flat, though: Ansrivarr Pond -> Burial Grounds runs south off a pond west of
    Southern Entrance, whose south neighbour Earthkin Village is wide enough to sit under both.
    No slide clears that, so whatever still overlaps is pulled apart by `_separate`, and every
    join whose areas no longer sit side by side is listed in `stretched` (drawn as a line)."""
    members = [a for a, c in w.cluster.items() if c == cid]
    for _ in range(len(members)):
        moved = False
        for a, b in _overlapping(w, members):
            if not _hit(w, a, b):
                continue                  # an earlier slide in this pass cleared it
            # move the less-connected one (a dead end before a crossroads), then the smaller
            for mover, other in _movers(w, geo, a, b):
                if _slide(w, geo, members, mover, other):
                    moved = True
                    break
        if not moved:
            break
    _separate(w, geo, members)
    w.stretched[:] = [k for k in w.stretched if w.cluster.get(k[0]) != cid or w.cluster.get(k[1]) != cid]
    for key, (a, _, b, _) in w.links.items():
        if w.cluster.get(a) == cid and w.cluster.get(b) == cid and _needs_line(w, a, b):
            w.stretched.append(key)


def _hit(w, a, b):
    return all(v > OVERLAP_TOL for v in overlap(w, a, b))


def _box(w, a, dx=0.0, dy=0.0):
    (x, y), (bw, bh) = w.origin[a], w.size[a]
    return x + dx, y + dy, x + dx + bw, y + dy + bh


def _boxes_hit(p, q):
    return min(p[2], q[2]) - max(p[0], q[0]) > OVERLAP_TOL and min(p[3], q[3]) - max(p[1], q[1]) > OVERLAP_TOL


class _Grid:
    """Boxes bucketed by 160 m cells, so finding what overlaps what doesn't compare every pair
    (3,888 areas: 7.5 million pairs)."""
    CELL = 160.0

    def __init__(self, boxes):
        self.boxes, self.cells = boxes, {}
        for k, b in boxes.items():
            for c in self._cells(b):
                self.cells.setdefault(c, []).append(k)

    def _cells(self, b):
        f = lambda v: int(math.floor(v / self.CELL))
        return [(i, j) for i in range(f(b[0]), f(b[2]) + 1) for j in range(f(b[1]), f(b[3]) + 1)]

    def hits(self, box):
        """Keys whose boxes overlap `box` by more than OVERLAP_TOL both ways."""
        return {k for c in self._cells(box) for k in self.cells.get(c, ()) if _boxes_hit(box, self.boxes[k])}


def _overlapping(w, members):
    """Overlapping pairs of `members`, in members order."""
    rank = {a: i for i, a in enumerate(members)}
    g = _Grid({a: _box(w, a) for a in members})
    pairs = {(a, b) if rank[a] < rank[b] else (b, a) for ks in g.cells.values() for i, a in enumerate(ks)
             for b in ks[i + 1:] if _hit(w, a, b)}
    return sorted(pairs, key=lambda p: (rank[p[0]], rank[p[1]]))


def _movers(w, geo, a, b):
    return sorted(((a, b), (b, a)), key=lambda p: (len({n for n, _, _ in geo.get(p[0], ())}),
                                                   w.size[p[0]][0] * w.size[p[0]][1]))


def _side_by_side(w, a, b):
    """Do two joined areas still touch along MIN_SHARED metres of edge, on the side the exit
    is on? (Pulled about, Arelith's Bramble Woods once touched the Deep Thicket with its east
    edge, though its west edge is the one that leads there.)"""
    ox, oy = overlap(w, a, b)
    return min(ox, oy) >= -OVERLAP_TOL and max(ox, oy) >= MIN_SHARED and _exit_faces(w, a, b)


def _needs_line(w, a, b):
    """Should join a-b be drawn as a line? Not while the two look side by side: the right way
    round, touching or nearly (settling can leave a few metres between them)."""
    ox, oy = overlap(w, a, b)
    return not (min(ox, oy) >= -LINE_GAP and max(ox, oy) >= MIN_SHARED and _exit_faces(w, a, b))


def _exit_faces(w, a, b):
    link = w.links.get(tuple(sorted((a, b))))
    if not link or link[0] not in w.size or link[2] not in w.size:
        return True
    x, (px, py), y, _ = link
    sides = edges_near(px, py, *w.size[x], ENTRY_EDGE)
    if not sides:
        return False                # stairs or a door mid-area: never "next door", always a line
    (x0, y0, x1, y1), (u0, v0, u1, v1) = _box(w, x), _box(w, y)
    faces = {"W": u1 <= x0 + OVERLAP_TOL, "E": u0 >= x1 - OVERLAP_TOL,
             "S": v1 <= y0 + OVERLAP_TOL, "N": v0 >= y1 - OVERLAP_TOL}
    return any(faces[k] for k in sides)        # near a corner, either of its edges


def _tree(geo, members):
    """Parent of each area in the tree the cluster was laid out along (breadth first from its first
    area over its most-used joins, as `build` placed it); roots map to None."""
    inside, parent = set(members), {}
    for root in members:
        if root in parent:
            continue
        parent[root] = None
        q = deque([root])
        while q:
            a = q.popleft()
            for n, _, _ in geo.get(a, ()):
                if n in inside and n not in parent:
                    parent[n] = a
                    q.append(n)
    return parent


def _cuts(parent, a, b, limit=8):
    """Roots of the subtrees that hold one of a, b but not the other: the pieces whose moving
    pulls the two apart. Nearest first, at most `limit` on each side."""
    up_b, n = set(), b
    while n is not None:
        up_b.add(n)
        n = parent[n]
    up_a, n = set(), a
    while n is not None:
        up_a.add(n)
        n = parent[n]
    out = []
    for start, other_up in ((a, up_b), (b, up_a)):
        n, k = start, 0
        while n is not None and n not in other_up and k < limit:
            out.append(n)
            n, k = parent[n], k + 1
    return out


def _subtree(children, root, cap):
    seen, q = {root}, deque([root])
    while q:
        for c in children.get(q.popleft(), ()):
            seen.add(c)
            if len(seen) > cap:
                return None
            q.append(c)
    return seen


def _line_len(w, a, b):
    """How much line join a-b costs as placed now: 0 while the two sit side by side, else the
    exit-to-entry line plus LINE_COST for having a line at all."""
    if _side_by_side(w, a, b):
        return 0.0
    link = w.links.get(tuple(sorted((a, b))))
    if link and link[0] in w.origin and link[2] in w.origin:
        (px, py), (qx, qy) = w.to_world(link[0], *link[1]), w.to_world(link[2], *link[3])
        return LINE_COST + math.hypot(px - qx, py - qy)
    ox, oy = overlap(w, a, b)                       # no recorded crossing: the gap between them
    return LINE_COST + math.hypot(max(0.0, -ox), max(0.0, -oy))


def _move_cost(w, geo, inside, part, shift):
    """Line added (metres, LINE_COST per new line) by moving `part` by `shift`: only joins from
    the part to the rest change."""
    cross = {(x, n) for x in part for n, _, _ in geo.get(x, ()) if n in inside and n not in part}
    before = sum(_line_len(w, x, n) for x, n in cross)
    _shift(w, part, shift)
    after = sum(_line_len(w, x, n) for x, n in cross)
    _shift(w, part, (-shift[0], -shift[1]))
    return after - before


def _shift(w, part, shift):
    for p in part:
        w.origin[p] = (w.origin[p][0] + shift[0], w.origin[p][1] + shift[1])


def _separate(w, geo, members):
    """Clear overlaps no slide could. Each piece that would pull the two areas apart is tried:
    every subtree of the layout tree on either side of them (a dead end, a chain, or a whole region
    hanging off one join) and each area by itself. Each is moved the shortest way clear along
    either axis, and the move that leaves the least line on the map wins (moving a branch along
    its join's edge often keeps every join intact). Then fewer areas moved.

    Inside a loop of joins (areas reachable two ways, common where the world isn't flat) there's
    no dead end: moving one area by itself used to tear every join it had, and the nearest free
    spot in a crowded map could be far off. Now the side of the loop that costs the least line
    moves as one piece."""
    inside, given_up = set(members), set()
    parent = _tree(geo, members)
    children = {}
    for n, p in parent.items():
        if p is not None:
            children.setdefault(p, []).append(n)
    parts = {}
    for _ in range(len(members)):
        pairs = [p for p in _overlapping(w, members) if p not in given_up]
        if not pairs:
            return
        a, b = pairs[0]
        options = [(a, {a}), (b, {b})]
        for root in _cuts(parent, a, b):
            if root not in parts:
                parts[root] = _subtree(children, root, MAX_PART)
            if parts[root] and len(parts[root]) > 1:
                options.append((root, parts[root]))
        best, space = None, _Space(w, members)
        for root, part in options:
            for axis in (0, 1):
                shift = _free_shift(w, part, (), axis, only=axis, space=space)
                if not shift:
                    continue
                score = (round(_move_cost(w, geo, inside, part, shift), 1), len(part), abs(shift[0]) + abs(shift[1]))
                if best is None or score < best[0]:
                    best = (score, root, part, shift)
        if best is None:
            given_up.add((a, b))
            w.overlaps.append((a, b))
            continue
        _, root, part, (dx, dy) = best
        _shift(w, part, (dx, dy))
        old = w.moved.get(root, (0.0, 0.0))
        w.moved[root] = (old[0] + dx, old[1] + dy)


class _Space:
    """Where every area of a cluster sits, indexed by bands: what could this box run into, moving
    along x, or along y? Built once per move."""

    def __init__(self, w, members, boxes=None):
        self.boxes = boxes if boxes is not None else {m: _box(w, m) for m in members}
        self.paths = {}
        self.bands = ({}, {})          # [0]: by y cell, for moves along x; [1]: by x cell, for moves along y
        f = self._cell
        for k, b in self.boxes.items():
            for j in range(f(b[1]), f(b[3]) + 1):
                self.bands[0].setdefault(j, []).append(k)
            for j in range(f(b[0]), f(b[2]) + 1):
                self.bands[1].setdefault(j, []).append(k)

    @classmethod
    def of(cls, boxes):
        """An index of plain boxes (no areas)."""
        return cls(None, None, dict(enumerate(boxes)))

    @staticmethod
    def _cell(v):
        return int(math.floor(v / _Grid.CELL))

    def across(self, axis, box):
        """Areas that `box` would run into somewhere if moved far enough along `axis`."""
        lo, hi = (box[1], box[3]) if axis == 0 else (box[0], box[2])
        j = 1 if axis == 0 else 0
        ks = {k for c in range(self._cell(lo), self._cell(hi) + 1) for k in self.bands[axis].get(c, ())}
        return [k for k in ks if min(hi, self.boxes[k][j + 2]) - max(lo, self.boxes[k][j]) > OVERLAP_TOL]

    def in_path(self, axis, key):
        """Areas that area `key` would run into somewhere if moved far enough along `axis`."""
        hit = self.paths.get((axis, key))
        if hit is None:
            box = self.boxes[key]
            lo, hi = (box[1], box[3]) if axis == 0 else (box[0], box[2])
            j = 1 if axis == 0 else 0
            ks = {k for c in range(self._cell(lo), self._cell(hi) + 1) for k in self.bands[axis].get(c, ())}
            hit = self.paths[(axis, key)] = [k for k in ks if k != key and
                                             min(hi, self.boxes[k][j + 2]) - max(lo, self.boxes[k][j]) > OVERLAP_TOL]
        return hit


def _free_shift(w, part, rest, prefer, only=None, space=None):
    """Smallest (dx, dy) along one axis that leaves every area of `part` clear of every one of
    `rest` (just clear: touching it, as if pushed up against it); moves along axis `prefer` count
    a third less, and `only` (0: x, 1: y) allows that axis alone. None if there is none. `space`
    (a _Space of part and rest, as placed now) saves rebuilding the index when many pieces are
    tried against the same map."""
    best = None
    for i, d in _clear_moves(w, part, rest, only, space, axes=True):
        score = abs(d) * (1.0 if i == prefer else 1.5)
        if best is None or score < best[0]:
            best = (score, (d, 0.0) if i == 0 else (0.0, d))
    return best[1] if best else None


def _clear_moves(w, part, rest, only=None, space=None, axes=False):
    """The nearest spots each way along x and along y where `part` is clear of `rest` (pushed up
    against whatever it runs into): up to four (dx, dy), or (axis, distance) with axes=True.
    (0, 0) if it's clear already."""
    if space is None:
        space = _Space(w, list(part) + list(rest))
    part = set(part)
    out = []
    for i in (0, 1) if only is None else (only,):
        # every move along this axis that would overlap something in the way by more than
        # OVERLAP_TOL, merged into runs
        spans = []
        for s in part:
            sb = space.boxes[s]
            for k in space.in_path(i, s):
                if k not in part:
                    rb = space.boxes[k]
                    lo, hi = rb[i] - sb[i + 2], rb[i + 2] - sb[i]     # touching it from below / above
                    if hi - lo > 2 * OVERLAP_TOL:
                        spans.append((lo + OVERLAP_TOL, hi - OVERLAP_TOL))
        out += [(i, d) for d in _past_runs(spans)]
    if not axes:
        out = [(d, 0.0) if i == 0 else (0.0, d) for i, d in out]
    return out


def _past_runs(spans):
    """Given the moves along one axis that would run into something (spans, open intervals), the
    nearest moves each way that don't: up to two distances."""
    merged = []
    for lo, hi in sorted(spans):
        if merged and lo < merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    # nearest clear spot each way: just past the run we're in (pushed up against whatever
    # ends it), unless the next run starts right there, then past that one, and so on
    j = bisect.bisect_left([m[0] for m in merged], 0.0)       # runs from j on start at or after 0
    k = j - 1 if j > 0 and merged[j - 1][1] > 0.0 else j
    while k < len(merged):
        d = merged[k][1] + OVERLAP_TOL
        if d > OVERLAP_TOL and not (k + 1 < len(merged) and merged[k + 1][0] < d):
            break
        k += 1
    ups = [merged[k][1] + OVERLAP_TOL] if k < len(merged) else []
    k = j - 1
    while k >= 0:
        d = merged[k][0] - OVERLAP_TOL
        if d < -OVERLAP_TOL and not (k > 0 and merged[k - 1][1] > d):
            break
        k -= 1
    downs = [merged[k][0] - OVERLAP_TOL] if k >= 0 else []
    return ups + downs


def _slide(w, geo, members, mover, other):
    axes = {axis for _, _, axis in geo[mover]}
    if len(axes) != 1:
        return False
    i = 0 if axes.pop() == "x" else 1
    lo, size = w.origin[mover][i], w.size[mover][i]
    olo, osize = w.origin[other][i], w.size[other][i]
    for shift in sorted((olo + osize - lo, olo - (lo + size)), key=abs):
        old = w.origin[mover]
        w.origin[mover] = (old[0] + shift, old[1]) if i == 0 else (old[0], old[1] + shift)
        clear = all(not all(v > OVERLAP_TOL for v in overlap(w, mover, m)) for m in members if m != mover)
        joined = all(overlap(w, mover, n)[i] >= MIN_SHARED for n, _, _ in geo[mover])
        if clear and joined:
            w.slid[mover] = w.slid.get(mover, 0.0) + shift
            return True
        w.origin[mover] = old
    return False


def draw_order(world, cid):
    """Areas of a cluster in drawing order: what's drawn later covers what's under it."""
    return [a for a, c in world.cluster.items() if c == cid]


def covered(world, order, area, wx, wy):
    """Is world point (wx, wy) of `area` under an area drawn after it?"""
    later = order[order.index(area) + 1:] if area in order else []
    for b in later:
        (bx, by), (bw, bh) = world.origin[b], world.size[b]
        if bx + 1 < wx < bx + bw - 1 and by + 1 < wy < by + bh - 1:
            return True
    return False


MARKER_MARGIN = 20        # pixels: markers this far outside the frame still draw (their edges show)
PIN_SLACK = 10.0          # metres: how far outside its own area a pin may sit and still be looked at
_COVER_CELL = 160.0       # metres: bucket size for the "is this point under a later area" index


def _in_view(world, cid, P, out_w, out_h):
    """For drawing markers into an out_w x out_h frame with world->pixel function P:
    (areas of cluster `cid` that can have a marker on screen, in draw order;
     on_top(area, wx, wy) -> same answer as covered() for any on-screen point).
    Only areas overlapping the frame (plus MARKER_MARGIN) are looked at, so a frame costs what
    is visible, not the size of the world (3,888 areas: covered() per pin took 7 s a frame)."""
    (px0, py0), (px1, _) = P(0, 0), P(1, 1)
    ppm = px1 - px0                              # P is x -> px0 + x * ppm, y -> py0 - y * ppm
    m = MARKER_MARGIN
    x0, x1 = (-m - px0) / ppm - PIN_SLACK, (out_w + m - px0) / ppm + PIN_SLACK
    y0, y1 = (py0 - out_h - m) / ppm - PIN_SLACK, (py0 + m) / ppm + PIN_SLACK
    order = draw_order(world, cid)
    rank = {a: i for i, a in enumerate(order)}
    shown, cells = [], {}
    cell = lambda v: int(math.floor(v / _COVER_CELL))      # noqa: E731
    for a in order:
        (ax, ay), (w, h) = world.origin[a], world.size[a]
        if ax > x1 or ax + w < x0 or ay > y1 or ay + h < y0:
            continue
        shown.append(a)
        # an on-screen point under area a lies inside a's box, so a is found in the point's cell
        for i in range(cell(ax), cell(ax + w) + 1):
            for j in range(cell(ay), cell(ay + h) + 1):
                cells.setdefault((i, j), []).append((rank[a], ax, ay, w, h))

    def on_top(area, wx, wy):
        r = rank.get(area)
        if r is None:
            return False
        return any(rb > r and bx + 1 < wx < bx + bw - 1 and by + 1 < wy < by + bh - 1
                   for rb, bx, by, bw, bh in cells.get((cell(wx), cell(wy)), ()))
    return shown, on_top


def area_at(world, cid, wx, wy):
    """The area of cluster `cid` drawn at world point (wx, wy) (the one on top), or None."""
    for a in reversed(draw_order(world, cid)):
        (ax, ay), (w, h) = world.origin[a], world.size[a]
        if ax <= wx <= ax + w and ay <= wy <= ay + h:
            return a
    return None


def home_of(world, area):
    """(placed area, x, y) to show for `area`: itself if placed, else its door in the parent."""
    if area in world.origin:
        return area, None, None
    for parent, x, y, inner in world.interiors:
        if inner == area:
            return parent, x, y
    return None, None, None


def short_name(name):
    """'Cordor (The Walled City) Cultural District' -> 'Cultural District'. A number telling
    namesakes apart stays: 'Lowland Swamps (Quagmire) #2' -> 'Lowland Swamps (Quagmire) #2'."""
    base, sep, num = name.rpartition(" #")
    if sep and num.isdigit():
        return short_name(base) + sep + num
    return name.split(") ")[-1] if ") " in name else name


@functools.lru_cache(maxsize=None)
def _font(size, bold=False):
    """Loaded once per (size, bold): loading a TrueType file costs about a millisecond."""
    for name in (("segoeuib.ttf" if bold else "segoeui.ttf"), "arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


_art_cache = {}            # (area, layout saved at, w_px, h_px) -> scaled tile art (bounded LRU)
ART_CACHE_MAX = 96


def _area_art(store, maps, area, wpx, hpx):
    saved = store.db.execute("SELECT seen FROM area_tiles WHERE resref=?", (area,)).fetchone()
    key = (area, saved[0] if saved else None, wpx, hpx)       # a replaced layout gets new art
    if key in _art_cache:
        _art_cache[key] = _art_cache.pop(key)        # most recently used last
        return _art_cache[key]
    rec = store.tiles(area)
    art = None
    if rec and maps:
        tileset, tw, th, tiles = rec
        art = maps.image(tileset, tw, th, tiles).resize((wpx, hpx), Image.LANCZOS)
    if art is None:
        return None          # tiles not recorded yet (the recorder saves them shortly after you arrive)
    _art_cache[key] = art
    while len(_art_cache) > ART_CACHE_MAX:
        _art_cache.pop(next(iter(_art_cache)))
    return art


def render_view(world, store, maps, cid, view, out_w, out_h, pin_labels=True, hits=None):
    """Draw only the part of cluster `cid` inside `view` = (x0, y0, x1, y1) world metres, at
    out_w x out_h pixels. Cost depends on what's visible, not on how big the world is.
    hits: a list that gets (px, py, destination) for every marker drawn, for clicking.
    Returns (image, world->pixel function)."""
    vx0, vy0, vx1, vy1 = view
    ppm = min(out_w / (vx1 - vx0), out_h / (vy1 - vy0))
    ox = (out_w - (vx1 - vx0) * ppm) / 2
    oy = (out_h - (vy1 - vy0) * ppm) / 2
    img = Image.new("RGBA", (out_w, out_h), (14, 18, 22, 255))
    d = ImageDraw.Draw(img)

    def P(wx, wy):
        return (ox + (wx - vx0) * ppm, oy + (vy1 - wy) * ppm)

    names = []
    for a, c in world.cluster.items():
        if c != cid:
            continue
        (ax, ay), (w_m, h_m) = world.origin[a], world.size[a]
        if ax > vx1 or ax + w_m < vx0 or ay > vy1 or ay + h_m < vy0:
            continue                                  # not visible
        left, top = P(ax, ay + h_m)
        right, bottom = P(ax + w_m, ay)
        wpx, hpx = max(1, round(right - left)), max(1, round(bottom - top))
        art = _area_art(store, maps, a, wpx, hpx) if wpx * hpx < 16_000_000 else None
        if art is not None:
            img.alpha_composite(art, (round(left), round(top))) if left >= 0 and top >= 0 else \
                img.paste(art, (round(left), round(top)), art)
        else:
            d.rectangle((left, top, right, bottom), fill=(30, 38, 46, 255))
            d.text(((left + right) / 2, (top + bottom) / 2 + 16), "map appears after your next visit",
                   font=_font(11), fill=(110, 122, 132, 255), anchor="mm")
        d.rectangle((left, top, right, bottom), outline=(90, 110, 125, 255), width=2)
        names.append(((left + right) / 2, max(top + 14, 14), short_name(store.area_name(a)), (left, top, right, bottom)))
    _joins(d, world, cid, P)
    names = _place_names(d, names, [(P(*a), P(*b)) for a, b in join_lines(world, cid)])
    _markers(d, world, store, cid, P, out_w, out_h, names, pin_labels, hits)
    _names(d, names)
    return img, P


GOLD = (242, 201, 76, 255)
INDOOR = (80, 170, 255, 255)   # markers for places off the world map (buildings, caves, dungeons)


def off_map(store, maps, areas, world=None):
    """Which of `areas` aren't part of the world map (buildings, caves, dungeons): the ones its
    pins lead into are drawn blue. Exact with a built `world`; without one (the in-game panel
    doesn't build it) the ones whose tileset is an interior one."""
    areas = {a for a in areas if a}
    if world is not None:
        return {a for a in areas if a not in world.origin}
    if maps is None:
        return set()
    out = set()
    for a in areas:
        row = store.db.execute("SELECT tileset FROM areas WHERE resref=?", (a,)).fetchone()
        if row and row[0] and maps.is_interior(row[0]):
            out.add(a)
    return out


def mark_indoor(pois, off):
    """Set p["indoor"] on the pins that lead into one of the areas in `off` (see off_map)."""
    for p in pois:
        if p.get("leads_to") in off:
            p["indoor"] = True
    return pois
PIN_NEAR_DOOR = 8.0      # metres: a pin this close to a building marker is that marker's label


class _Taken(list):
    """Label boxes already drawn (a list), also bucketed by CELL pixel squares so a new label is
    checked only against the boxes that share a square with it, not every label on the map."""
    CELL = 64

    def __init__(self, boxes=()):
        super().__init__()
        self.cells = {}
        for b in boxes:
            self.append(b)

    def _span(self, b):
        c = self.CELL
        return [(i, j) for i in range(int(b[0] // c), int(b[2] // c) + 1)
                for j in range(int(b[1] // c), int(b[3] // c) + 1)]

    def append(self, b):
        super().append(b)
        for c in self._span(b):
            self.cells.setdefault(c, []).append(b)

    def near(self, box):
        """Boxes that could overlap `box` (two overlapping boxes always share a square)."""
        return (b for c in self._span(box) for b in self.cells.get(c, ()))


def _label(d, x, y, text, taken, size=11, fill=GOLD):
    """Outlined label (gold unless `fill`) to the right of (x, y), unless it would overlap one already drawn.
    If it would sit on a dashed line (taken.lines, pixel ends: the pin at an exit with a line
    leading off to the right), to the left instead where that's clear.
    `taken`: the boxes drawn so far, a plain list or a _Taken (faster with many labels)."""
    f = _font(size)
    lines = getattr(taken, "lines", ())
    fits = []
    for xy, anchor in (((x + 7, y), "lm"), ((x - 7, y), "rm")):
        box = d.textbbox(xy, text, font=f, anchor=anchor)
        box = (box[0] - 2, box[1] - 1, box[2] + 2, box[3] + 1)
        near = taken.near(box) if isinstance(taken, _Taken) else taken
        if any(box[0] < b[2] and b[0] < box[2] and box[1] < b[3] and b[1] < box[3] for b in near):
            if anchor == "lm":
                return                      # no room on its own side: left out, as ever
            continue
        fits.append((xy, anchor, box))
        if not any(_seg_hits(p, q, box) for p, q in lines):
            fits = fits[-1:]
            break
        if not lines:
            break
    if not fits:
        return
    xy, anchor, box = fits[0]
    taken.append(box)
    _outlined(d, xy, text, f, anchor, ((-1, 0), (1, 0), (0, -1), (0, 1)), fill)


def _outlined(d, xy, text, f, anchor, outline, fill):
    """d.text in black at every `outline` offset, then in `fill` on top, with the glyphs
    rasterised once instead of once per pass (most of a busy frame's time). The mask is drawn
    shifted by whole pixels, so it is the same mask d.text would make, and pasting a colour
    through it is what d.text does; near the top / left edge, where shifting could change the
    sub-pixel phase, it just calls d.text."""
    x, y = xy
    img = getattr(d, "_image", None)
    passes = [(dx, dy, (0, 0, 0, 255)) for dx, dy in outline] + [(0, 0, fill)]
    if img is None or img.mode != "RGBA" or x - 2 < 0 or y - 2 < 0:
        for dx, dy, color in passes:
            d.text((x + dx, y + dy), text, font=f, fill=color, anchor=anchor)
        return
    b = d.textbbox(xy, text, font=f, anchor=anchor)
    ix, iy = int(math.floor(b[0])) - 2, int(math.floor(b[1])) - 2
    mask = Image.new("L", (int(math.ceil(b[2])) + 3 - ix, int(math.ceil(b[3])) + 3 - iy), 0)
    ImageDraw.Draw(mask).text((x - ix, y - iy), text, font=f, fill=255, anchor=anchor)
    for dx, dy, color in passes:
        img.paste(color, (ix + dx, iy + dy), mask)


def _markers(d, world, store, cid, P, out_w, out_h, names, pin_labels=True, hits=None):
    """Building markers (blue squares, at the door), the areas' map pins (dots: blue where they're
    known to lead off the world map, else gold) and your saved places (stars) of cluster `cid`.
    Labels never overlap each other or the area names; dots are always drawn. pin_labels=False
    leaves out the pins' names (building names stay)."""
    from .panel import STAR, display_pois, star
    taken = _Taken(d.textbbox((cx, ty), name, font=_font(14, True), anchor="mt") for cx, ty, name in names)
    taken.lines = [(P(*a), P(*b)) for a, b in join_lines(world, cid)]
    visible = lambda px, py: -20 <= px < out_w + 20 and -20 <= py < out_h + 20
    shown, on_top = _in_view(world, cid, P, out_w, out_h)
    stars = []                # your saved places: their names claim space before any other label
    for a in shown:
        for p in store.area_pois(a):
            if p["kind"] != "user":
                continue
            wx, wy = world.to_world(a, p["x"], p["y"])
            px, py = P(wx, wy)
            if visible(px, py) and not on_top(a, wx, wy):
                stars.append((px, py, a, p))
                _label(d, px + 6, py, p["name"] or "", taken, size=12)
    doors, labelled = {}, set()
    for parent, x, y, inner in world.interiors:
        if world.cluster.get(parent) != cid or (parent, round(x), round(y)) in labelled:
            continue          # one label per door (deeper floors share their building's door)
        labelled.add((parent, round(x), round(y)))
        doors.setdefault(parent, []).append((x, y))
        px, py = P(*world.to_world(parent, x, y))
        if not visible(px, py):
            continue
        if on_top(parent, *world.to_world(parent, x, y)):
            continue          # under an area drawn on top: its markers would bleed through
        d.rectangle((px - 4, py - 4, px + 4, py + 4), fill=INDOOR, outline=(0, 0, 0, 255))
        _label(d, px, py, short_name(store.area_name(inner)), taken, fill=INDOOR)
        if hits is not None:
            hits.append((px, py, {"kind": "area", "area": inner, "name": store.area_name(inner),
                                  "x": None, "y": None}))
    for a in shown:           # draw order, so labels claim their space in the same order as before
        for p in display_pois(store.area_pois(a)):
            if p["kind"] != "pin" or not p["name"]:
                continue
            if p.get("gps") and world.cluster.get(p["to_area"]) == cid:
                continue      # the GPS's own exit pin: the map already shows where that leads
            if any(math.hypot(p["x"] - x, p["y"] - y) <= PIN_NEAR_DOOR for x, y in doors.get(a, ())):
                continue      # the building marker there already says where it goes
            wx, wy = world.to_world(a, p["x"], p["y"])
            px, py = P(wx, wy)
            if not visible(px, py):
                continue
            if on_top(a, wx, wy):
                continue
            # a pin seen to lead somewhere that isn't on the world map (a building, cave or
            # dungeon) is drawn like the building markers, so it doesn't pass for an outdoor area
            # (Arelith's second Crystal Caves entrance looked like any other exit)
            to = p.get("leads_to")
            indoor = to is not None and to not in world.origin
            d.ellipse((px - 4, py - 4, px + 4, py + 4), fill=INDOOR if indoor else GOLD, outline=(0, 0, 0, 255))
            if pin_labels:
                _label(d, px, py, p["name"], taken, fill=INDOOR if indoor else GOLD)
            if hits is not None:
                hits.append((px, py, {"kind": "pin", "area": a, "name": p["name"], "x": p["x"], "y": p["y"]}))
    for px, py, a, p in stars:  # drawn last so they sit on top of pins and building markers
        star(d, px, py, 11, STAR, scale=1, outline=(0, 0, 0, 255))
        if hits is not None:
            hits.append((px, py, {"kind": "user", "area": a, "name": p["name"], "x": p["x"], "y": p["y"]}))


def join_lines(world, cid):
    """World-coordinate segments (exit, entry) for the joins of cluster `cid` whose areas were
    pulled apart, so the map still shows where one leads into the other."""
    out = []
    for key in world.stretched:
        a, pa, b, pb = world.links[key]
        if world.cluster.get(a) == cid:
            out.append((world.to_world(a, *pa), world.to_world(b, *pb)))
    return out


def _joins(d, world, cid, P, dash=6.0):
    for (ax, ay), (bx, by) in join_lines(world, cid):
        (x0, y0), (x1, y1) = P(ax, ay), P(bx, by)
        n = max(1, int(math.hypot(x1 - x0, y1 - y0) / dash))
        # one unbroken dark track under the dashes: a line run across another area's map stays
        # plain to see over pale ground (Arelith's Lake Benwick line over the Lower Mountains
        # vanished with only the dashes edged in black)
        d.line((x0, y0, x1, y1), fill=(0, 0, 0, 255), width=7)
        for i in range(0, n, 2):
            seg = (x0 + (x1 - x0) * i / n, y0 + (y1 - y0) * i / n,
                   x0 + (x1 - x0) * min(i + 1, n) / n, y0 + (y1 - y0) * min(i + 1, n) / n)
            d.line(seg, fill=(232, 238, 242, 255), width=3)
        for x, y in ((x0, y0), (x1, y1)):
            d.ellipse((x - 4, y - 4, x + 4, y + 4), fill=(232, 238, 242, 255), outline=(0, 0, 0, 255))


def _place_names(d, names, lines=()):
    """Where to write each area's name: at the top of its box, or if that runs into a name
    already placed (areas side by side with long names), further down its box or to one side.
    A name with no clear spot anywhere in its box is left out at this zoom: written over another
    it couldn't be read anyway. Names keep off the dashed `lines` (pixel ends) too where there's
    a spot that does (Arelith's Lower Mountains had its name written right over the line from
    the Southern Crossroads to Lake Benwick, hiding it). names: (centre x, top y, name, area box)."""
    f, cells, out, cell = _font(14, True), {}, [], 128
    W = d.im.size[0]
    span = lambda b: [(i, j) for i in range(int(b[0] // cell), int(b[2] // cell) + 1)
                      for j in range(int(b[1] // cell), int(b[3] // cell) + 1)]
    for cx, ty, name, area in names:
        left, top, right, bottom = area
        w = right - left
        spots = [(cx, ty), (cx, ty + 18), (cx, ty + 36)]
        spots += [(cx + dx, y) for y in range(int(ty), int(max(ty, bottom - 16)) + 1, 18)
                  for dx in (0, -w / 4, w / 4)]
        first = None                        # the first spot clear of other names
        for x, y in spots:
            box = d.textbbox((x, y), name, font=f, anchor="mt")
            # kept inside the picture: an area at its edge would have its name cut off
            shift = max(0, 2 - box[0]) - max(0, box[2] - (W - 2))
            if shift:
                x += shift
                box = (box[0] + shift, box[1], box[2] + shift, box[3])
            if any(box[0] < b[2] and b[0] < box[2] and box[1] < b[3] and b[1] < box[3]
                   for c in span(box) for b in cells.get(c, ())):
                continue
            first = first or (x, y, box)
            pad = (box[0] - LINE_PAD, box[1] - LINE_PAD, box[2] + LINE_PAD, box[3] + LINE_PAD)
            if not any(_seg_hits(p, q, pad) for p, q in lines):
                break
        else:
            if first is None:
                continue
            x, y, box = first
        box = (box[0] - LABEL_GAP, box[1], box[2] + LABEL_GAP, box[3])     # a little room between names
        for c in span(box):
            cells.setdefault(c, []).append(box)
        out.append((x, y, name))
    return out


def _names(d, names):
    f = _font(14, True)
    for cx, ty, name in names:
        _outlined(d, (cx, ty), name, f, "mt", ((-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (1, 1)),
                  (232, 238, 242, 255))


def render(world, store, maps, cid, ppm=1.6, margin=40):
    """Whole cluster as one image (for `cli worldmap` export)."""
    """Image of one cluster at `ppm` pixels per metre. Returns (image, world->pixel function)."""
    x0, y0, x1, y1 = world.bounds(cid)
    W = int((x1 - x0) * ppm) + 2 * margin
    H = int((y1 - y0) * ppm) + 2 * margin
    img = Image.new("RGBA", (W, H), (14, 18, 22, 255))
    d = ImageDraw.Draw(img)

    def P(wx, wy):
        return (margin + (wx - x0) * ppm, margin + (y1 - wy) * ppm)

    names = []
    for a, c in world.cluster.items():
        if c != cid:
            continue
        (ox, oy), (w_m, h_m) = world.origin[a], world.size[a]
        left, top = P(ox, oy + h_m)
        right, bottom = P(ox + w_m, oy)
        rec = store.tiles(a)
        if rec and maps:
            tileset, tw, th, tiles = rec
            art = maps.image(tileset, tw, th, tiles).resize((max(1, round(right - left)), max(1, round(bottom - top))),
                                                           Image.LANCZOS)
            img.alpha_composite(art, (round(left), round(top)))
        else:
            d.rectangle((left, top, right, bottom), fill=(30, 38, 46, 255))
            d.text(((left + right) / 2, (top + bottom) / 2 + 16), "map appears after your next visit",
                   font=_font(11), fill=(110, 122, 132, 255), anchor="mm")
        d.rectangle((left, top, right, bottom), outline=(90, 110, 125, 255), width=2)
        names.append(((left + right) / 2, top + 14, short_name(store.area_name(a)), (left, top, right, bottom)))
    _joins(d, world, cid, P)
    names = _place_names(d, names, [(P(*a), P(*b)) for a, b in join_lines(world, cid)])
    _markers(d, world, store, cid, P, W, H, names)
    _names(d, names)
    return img, P
