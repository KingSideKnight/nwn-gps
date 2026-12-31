"""Shortest route between areas over recorded transitions.

Nodes are (area, x, y) points where you are standing; from a point you can walk
to any recorded exit in the same area (cost = the distance on foot where it's known,
else the straight line) and take it (cost = LOAD_COST, arriving at the recorded entry
point of the next area).
"""
import heapq
import math

from .edges import EDGE_NEAR, NEVER_ROUTED, REVERSIBLE, edge_distance, natural_arrival

LOAD_COST = 15.0      # metres-equivalent penalty per loading screen
REVERSE_COST = 30.0   # extra penalty for an assumed (never walked) reverse edge
REVERSE_NEAR = 8.0    # a recorded edge this close to the arrival point already covers the way back
AMBIGUOUS_COST = 400.0   # metres-equivalent: an exit that has led to different areas is a last resort
SAME_SPOT = 2.0       # metres: exits without a known object this close count as the same exit
NO_WAY_COST = 300.0   # metres-equivalent: no way on foot inside the area (the tiles may be wrong: last resort)
MAX_ROUTES = 5        # routes to choose from for one destination, the best one included
FAR_TIMES, FAR_EXTRA = 3.0, 500.0   # other routes cost at most this many times the best one, plus this
DIFFERENT = 0.25      # share of another route's areas a route must miss to be worth offering beside it
REUSE_COST = 250.0    # metres-equivalent, per area change already offered, when looking for a really different way


def kind_of(t):
    return t.get("kind") or "walk"


def routable(transitions):
    """Plain-dict copies of the edges directions may use (never death links). Exits that have taken
    you to different areas are marked "ambiguous": where they lead depends on something we can't
    see (a portal that returns you where you came from, a conversation choice), so routes use
    them only when there's no other way."""
    edges = [e for e in (dict(t) for t in transitions) if kind_of(e) not in NEVER_ROUTED]
    mark_ambiguous(edges)
    return edges


def mark_ambiguous(edges):
    """Set e["ambiguous"] on every edge whose exit (same object, else the same spot) has recorded
    more than one destination area."""
    by_exit = {}
    loose = {}
    for e in edges:
        if e.get("via_poi") is not None:
            by_exit.setdefault((e["from_area"], e["via_poi"]), []).append(e)
        else:
            loose.setdefault(e["from_area"], []).append(e)
    groups = list(by_exit.values())
    for area_edges in loose.values():        # no object: group exits standing on the same spot
        left = list(area_edges)
        while left:
            first = left.pop()
            group = [first] + [e for e in left if math.hypot(e["from_x"] - first["from_x"],
                                                              e["from_y"] - first["from_y"]) <= SAME_SPOT]
            left = [e for e in left if e not in group]
            groups.append(group)
    for group in groups:
        if len({e["to_area"] for e in group}) > 1:
            for e in group:
                e["ambiguous"] = True
    return edges


def arrived_at_exit(t, places):
    """Did edge t drop you next to a door, pin or map edge of the area it leads to? True if
    `places` is None or doesn't know (then the old assumption stands)."""
    if places is None:
        return True
    spots = places["pois"].get(t["to_area"], ())
    near = min((math.hypot(x - t["to_x"], y - t["to_y"]) for x, y in spots), default=None)
    ok = natural_arrival(t["to_x"], t["to_y"], places["sizes"].get(t["to_area"]), near)
    return ok is not False


def is_magic(t, places=None):
    """Is edge t a portal or teleport, rather than walking on? A teleport spot, an exit that takes
    you different places, or one onto another server that drops you in the middle of an area. (Not
    one off the edge of an area: that's a border between servers, however far in you come out.)"""
    kind = kind_of(t)
    if kind == "jump" or t.get("ambiguous"):
        return True
    if kind != "portal" or arrived_at_exit(t, places):
        return False
    e = edge_distance(t["from_x"], t["from_y"], places["sizes"].get(t["from_area"]))
    return e is None or e > EDGE_NEAR


def with_reverse_edges(transitions, places=None):
    """Recorded edges plus an assumed reverse for each one nobody has walked back yet.
    NWN transitions are almost always two-way and you arrive next to the way back. Not so for
    jumps (spells, scripts), deaths or respawns, for exits that have led to different places, or
    when you came out in the middle of an area (a portal back from a plane, a scripted drop):
    those get no assumed way back. `places` (Store.exit_places()) enables that last check."""
    edges = routable(transitions)
    ships = (places or {}).get("ships", ())
    for e in edges:
        if ships and e.get("id") in ships:
            e["ship"] = True             # several places, but you choose: see cost below
        elif is_magic(e, places):
            e["magic"] = True
    by_pair = {}                         # (from, to) -> edges: keeps this linear in the edge count
    for e in edges:
        by_pair.setdefault((e["from_area"], e["to_area"]), []).append(e)
    for t in list(edges):
        if kind_of(t) not in REVERSIBLE or t.get("ambiguous") or not arrived_at_exit(t, places):
            continue                     # (an exit that goes different places says nothing about a way back)
        covered = any(math.hypot(e["from_x"] - t["to_x"], e["from_y"] - t["to_y"]) < REVERSE_NEAR
                      for e in by_pair.get((t["to_area"], t["from_area"]), ()))
        if not covered:
            r = dict(t)
            r.update(from_area=t["to_area"], from_x=t["to_x"], from_y=t["to_y"],
                     to_area=t["from_area"], to_x=t["from_x"], to_y=t["from_y"],
                     from_server=t.get("to_server"), to_server=t.get("from_server"),
                     via_poi=None, assumed=True)
            edges.append(r)
    return edges


def edge_index(transitions, assume_reverse=True, places=None):
    """Prepared graph for plan(): {from_area: [edge, ...]}. Build once, reuse until the data changes."""
    edges = (with_reverse_edges(transitions, places) if assume_reverse else
             routable(transitions))
    by_area = {}
    for t in edges:
        by_area.setdefault(t["from_area"], []).append(t)
    return by_area


def areas_away(index, start):
    """{area: how many area changes it is from `start`, at the fewest} for every area with a known way there."""
    away, now = {start: 0}, [start]
    while now:
        nxt = []
        for area in now:
            for t in index.get(area, ()):
                if t["to_area"] not in away:
                    away[t["to_area"]] = away[area] + 1
                    nxt.append(t["to_area"])
        now = nxt
    return away


def leg(walk, area, frm, to, first):
    """Metres from frm to to inside `area`: on foot if `walk` knows (walk(area, frm, to, first)
    -> metres, math.inf for no way, or None), else the straight line."""
    straight = math.hypot(to[0] - frm[0], to[1] - frm[1])
    d = walk(area, frm, to, first) if walk else None
    if d is None:
        return straight
    if d == math.inf:
        return straight + NO_WAY_COST
    return max(d, straight)


def step_cost(t):
    """The cost of taking exit t itself (a loading screen, plus doubts about it)."""
    return LOAD_COST + (REVERSE_COST if t.get("assumed") else 0.0) + (
        AMBIGUOUS_COST if t.get("ambiguous") and not t.get("ship") else 0.0)


def route_cost(steps, start_area, start_xy, goal_xy=None, walk=None):
    """What plan() would count for following `steps` from start: legs on foot, exits, and the
    last leg to goal_xy."""
    area, here, first, total = start_area, (start_xy[0], start_xy[1]), True, 0.0
    for t in steps:
        if t["from_area"] != area:
            return None                       # not a route from here
        total += leg(walk, area, here, (t["from_x"], t["from_y"]), first) + step_cost(t)
        area, here, first = t["to_area"], (round(t["to_x"], 1), round(t["to_y"], 1)), False
    if goal_xy:
        total += leg(walk, area, here, goal_xy, first)
    return total


def route_metres(steps, start_area, start_xy, goal_xy=None, walk=None):
    """Metres to cover on foot along `steps` (route_cost without the loading screens and doubts)."""
    area, here, first, total = start_area, (start_xy[0], start_xy[1]), True, 0.0
    ends = [((t["from_x"], t["from_y"]), t) for t in steps] + ([(goal_xy, None)] if goal_xy else [])
    for to, t in ends:
        d = walk(area, here, to, first) if walk else None
        straight = math.hypot(to[0] - here[0], to[1] - here[1])
        total += straight if d is None or d == math.inf else max(d, straight)
        if t:
            area, here, first = t["to_area"], (round(t["to_x"], 1), round(t["to_y"], 1)), False
    return total


def plan(transitions, start_area, start_xy, goal_area, goal_xy=None, assume_reverse=True, index=None, places=None,
         walk=None, need=None, extra=None):
    """Return list of transition rows (dicts) to follow, or None if unreachable.
    Pass `index` (from edge_index) to skip rebuilding the graph, and `walk` (see leg()) for
    distances on foot. need: "ship" or "magic" for the best route that uses one.
    extra: {(from area, to area): added cost}, to steer away from routes you have."""
    by_area = index if index is not None else edge_index(transitions, assume_reverse, places)

    start = (start_area, round(start_xy[0], 1), round(start_xy[1], 1), need is None)
    best = {start: 0.0}
    prev = {}
    heap = [(0.0, start)]
    final = None
    while heap:
        cost, node = heapq.heappop(heap)
        if cost > best.get(node, math.inf):
            continue
        area, x, y, used = node          # used: has what `need` asks for
        first = node == start
        if area == goal_area:
            if not used:
                continue
            last = leg(walk, area, (x, y), goal_xy, first) if goal_xy else 0.0
            if final is None or cost + last < final[0]:
                final = (cost + last, node)
            continue
        if final and cost >= final[0]:
            break
        for t in by_area.get(area, []):
            nxt = (t["to_area"], round(t["to_x"], 1), round(t["to_y"], 1), used or bool(t.get(need)))
            c = cost + leg(walk, area, (x, y), (t["from_x"], t["from_y"]), first) + step_cost(t)
            if extra:
                c += extra.get((area, t["to_area"]), 0.0)
            if c < best.get(nxt, math.inf):
                best[nxt] = c
                prev[nxt] = (node, t)
                heapq.heappush(heap, (c, nxt))
    if not final:
        return None
    steps, node = [], final[1]
    while node in prev:
        node, t = prev[node]
        steps.append(t)
    return list(reversed(steps))


def overland(index):
    """The graph without ships, portals and teleports."""
    return {a: [t for t in edges if not (t.get("ship") or t.get("magic"))] for a, edges in index.items()}


def way(steps):
    """The areas a route goes through: two routes with the same ones count as the same route."""
    return tuple(t["to_area"] for t in steps)


def how(steps):
    """How a route travels: "on foot", "by ship", "by portal" or "by ship and portal"."""
    by = [name for key, name in (("ship", "ship"), ("magic", "portal")) if any(t.get(key) for t in steps)]
    return "by " + " and ".join(by) if by else "on foot"


def alternatives(index, start_area, start_xy, goal_area, goal_xy=None, walk=None, best=None):
    """The routes to choose from: [(style, steps), ...], the best one first (`best` if you have it),
    then the others from short to long. Styles: "best"; "land" (no ships, portals or teleports);
    "ship" and "magic" (uses one); "other" (the next shortest: the best route with one of its area
    changes ruled out). Only routes that differ in the areas they visit. [] if there's no way."""
    def go(idx, **kw):
        return plan(None, start_area, start_xy, goal_area, goal_xy, index=idx, walk=walk, **kw)

    def cost(steps):
        return route_cost(steps, start_area, start_xy, goal_xy, walk)

    best = go(index) if best is None else best
    if best is None:
        return []
    limit = FAR_TIMES * cost(best) + FAR_EXTRA
    seen, out = {way(best)}, []

    def add(style, steps, once=True):
        """once: refuse a route that comes back to an area it has been in (a trip on the ship and
        straight back isn't another way there)."""
        if steps is None or way(steps) in seen:
            return
        areas = (start_area,) + way(steps)
        c = cost(steps)
        if c > limit or (once and len(set(areas)) < len(areas)):
            return
        seen.add(way(steps))
        out.append((c, len(out), style, steps))

    land = overland(index)
    add("land", go(land), once=False)
    add("ship", go(index, need="ship"))
    add("magic", go(index, need="magic"))
    # the next shortest: rule out each area change of the best route in turn, then look for really
    # different ones by making what's been found so far dearer. (An exit whose destination nobody can
    # promise is no use as a mere variation.)
    sure = {a: [t for t in edges if t.get("ship") or not t.get("ambiguous")] for a, edges in index.items()}
    others, dear = [], {}

    def found(steps):
        if steps is not None:
            others.append((cost(steps), len(others), steps))
            for t in steps:
                pair = (t["from_area"], t["to_area"])
                dear[pair] = dear.get(pair, 0.0) + REUSE_COST

    for t in best:
        a, b = t["from_area"], t["to_area"]
        found(go({**sure, a: [e for e in sure.get(a, ()) if e["to_area"] != b]}))
    for _ in range(MAX_ROUTES):
        found(go(sure, extra=dict(dear)))

    def different(steps):
        """Does it leave out a fair share of the areas of every route already offered? (One that
        only cuts through a building on the way doesn't.)"""
        areas = set(way(steps))
        for kept in [best] + [o[3] for o in out]:
            between = set(way(kept)[:-1])
            if between and len(between - areas) < max(1, DIFFERENT * len(between)):
                return False
        return True

    for _, _, steps in sorted(others, key=lambda o: o[:2]):
        if len(out) >= MAX_ROUTES - 1:
            break
        if different(steps):
            add("other", steps)
    return [("best", best)] + [(style, steps) for _, _, style, steps in sorted(out, key=lambda o: o[:2])]
