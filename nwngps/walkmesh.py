"""Walking paths inside an area, from its tiles' walkmeshes.

Every tile model has a walkmesh (.wok, ASCII): triangles tagged with a surface material, and the
game's surfacemat.2da says which materials you can walk on. Laid out like the tile art (centre of
tile i at ((i % w) * 10 + 5, (i // w) * 10 + 5), turned 90 degrees x orientation counter-clockwise),
they give a 0.5 m walkable grid of the area. A* on that grid, then straightened into a few turns,
is the way on foot to the next exit.

Between two neighbouring cells the ground must be walkable all the way with no sudden change of
height: the foot and top of a cliff are often next to each other on the map, with nothing but an
upright face, or an unwalkable strip narrower than a cell, between them. Grids are uint8: 0 not
walkable, else CELL_FREE plus WALL_E / WALL_N where the step east / north is closed (a plain bool
grid is one without such walls).

Props: placed objects (rocks, trees, crates, rubble in a tunnel) have a collision shape of their
own (.pwk). The ones the game has loaded in the area you're in (set_props) are walked around, unless
that leaves no way at all: a gate may well open.

Roads: a tileset names what crosses each edge of each tile ("Road", "Bridge", ...), so the tiles a
road runs through, and which way, are known. Where an area's tileset keeps dirt for its roads, the
dirt under those tiles is the road itself; elsewhere a band from the tile's centre to each road edge
stands in for it. With "prefer roads" on, a step on a road costs ROAD_COST of a step elsewhere: the
path keeps to the road unless that's a long way round. Distances are still real metres.

Paths(log).route(area, pos, target) -> Walk (the rest of the path from where you are) or None
(no walkmesh / no path / still searching: show a straight line as before). The search runs on its
own thread; grids are cached next to the area map pictures.

Server content is untrusted: walkmeshes and tables are size- and count-capped, and anything odd
makes that tile (or the whole area) fall back to straight lines, never an error.
"""
import heapq
import math
import os
import re
import threading
import time

try:
    import numpy as np
except ImportError:                    # running from source without numpy: straight lines only
    np = None

from .maps import MAP_DIR, MAX_AREA_TILES, MAX_SET_BYTES, Maps

CELL = 0.5                             # metres per grid cell
TILE_CELLS = int(10 / CELL)
WOK, SURFACEMAT = 2016, 2017           # resource types
PWK, TWODA = 2053, 2017                # ... a placed object's collision shape, and tables (.2da)
CELL_FREE, WALL_E, WALL_N = 1, 2, 4    # grid cell bits (see above)
LINE_STEP = 8                          # ground samples per cell between cell centres
MAX_RISE = 0.35                        # metres up or down between two samples (6 cm apart): more is a ledge
MAX_TILE_RISE = 100.0                  # metres per tile height step in a .set file (untrusted; real: 1-7)
MAX_PLACEABLES_2DA = 16 * 1024 * 1024  # placeables.2da runs to thousands of rows on big servers
MAX_PROPS = 5000                       # placed objects looked at in one area
PROP_REACH = 60.0                      # metres: a collision shape can't be bigger than this either way
PROP_GOAL = 3.0                        # metres: near enough to a spot that has a prop on it
PROP_CLEAR = 0.3                       # metres you need beside a prop (about half a person)
BLOCKED_DETOUR = 50.0                  # metres added to an exit you can only reach through props (often an open gate)
MAX_WOK_BYTES = 4 * 1024 * 1024
MAX_WOK_ITEMS = 50000                  # vertices / faces in one tile walkmesh (real ones: a few hundred)
MAX_2DA_BYTES = 256 * 1024
MAX_EXPANSIONS = 600000                # A* gives up after this many cells (a huge area with no way through)
SNAP_START = 3.0                       # metres: you're always on the walkmesh, give or take a cell
SNAP_GOAL = 10.0                       # exits are recorded where you stood, often past the walkable edge
FAR_PENALTY = 1000.0                   # per cell short of an unreachable goal: get as close as you can
STRAY = 5.0                            # metres off the path before searching again
LOST = 15.0                            # this far off, the old path is no help: straight line until the new one
RETRY_AFTER = 10.0                     # seconds before trying again after "no path"
GRID_VERSION = 3                       # bump when the grid format or rules change (new cache files)
ROAD_VERSION = 2                       # ... and the road grids
ROAD_COST = 0.6                        # a step on a road costs this much of a step elsewhere
ROAD_NAMES = {"road", "path", "trail"}  # edge crossers that are roads ("tracks" are mine rails: no)
BRIDGE = "bridge"                      # a road over water, in tilesets that have roads at all
ROAD_HALF = 2.0                        # metres either side of the tile's road line, without dirt to go by
DIRT_REACH = 4.0                       # ... and how far from it dirt still counts as the road
DIRT_SHARE = 0.10                      # dirt marks the roads if it's this much of the road tiles' ground
DIRT_RATIO = 3.0                       # ... and this many times its share everywhere else
DIRT_FILL = 0.3                        # a road tile with less dirt than this much of its band: use the band
DIST_VERSION = 3                       # ... and the walking-distance tables
GRID_STRETCH = 1.04                    # 8-direction grid steps vs a straight line: about 4% longer on average
DOOR_GAP = 20.0                        # metres: two doors this close with no way between are a way through
HERE_MOVED = 10.0                      # metres you move before the distances from you are worked out again
# A background search hands the interpreter back every 512 cells: otherwise each database call the game
# loop makes can wait a whole Windows timer tick (15.6 ms) to get it back.
YIELD_EVERY = 511
FILL_PAUSE = 0.02                      # seconds between background distance searches (leave the CPU to the game)


def available():
    return np is not None


# ---- parsing (untrusted) --------------------------------------------------------------------------
def walk_materials(data):
    """Set of walkable surface material ids from surfacemat.2da, or None if it can't be read."""
    if not data or len(data) > MAX_2DA_BYTES:
        return None
    lines = [ln.split() for ln in data.decode("latin-1").splitlines()]
    lines = [p for p in lines if p]
    if not lines or lines[0][0] != "2DA":
        return None
    header = next((p for p in lines[1:] if not p[0].isdigit()), None)
    if not header or "Walk" not in header:
        return None
    col = header.index("Walk") + 1                     # rows start with their index
    out = set()
    for p in lines:
        if p[0].isdigit() and len(p) > col and p[col] == "1":
            out.add(int(p[0]))
    return out


def parse_wok(data, reach=6.0):
    """Triangles of a tile walkmesh: (x0, y0, x1, y1, x2, y2, material, z0, z1, z2) in tile-local
    metres; ones past `reach` metres from the middle are left out.
    Raises ValueError for anything that isn't a sane walkmesh."""
    if len(data) > MAX_WOK_BYTES:
        raise ValueError("walkmesh too large")
    lines = data.decode("latin-1").splitlines()
    verts, out, i = None, [], 0
    pos, turn = (0.0, 0.0, 0.0), 0.0                   # the node's offset and turn about z
    while i < len(lines):
        p = lines[i].split()
        key = p[0].lower() if p else ""
        if key == "node":
            pos, turn = (0.0, 0.0, 0.0), 0.0
        elif key == "position" and len(p) >= 3:
            pos = (float(p[1]), float(p[2]), float(p[3]) if len(p) > 3 else 0.0)
        elif key == "orientation" and len(p) >= 5:
            ax, ay, az, angle = map(float, p[1:5])
            if angle and abs(ax) < 1e-3 and abs(ay) < 1e-3 and abs(az) > 1e-3:
                turn = angle if az > 0 else -angle     # anything but a turn about z: ignored
        elif key in ("verts", "faces") and len(p) > 1:
            n = int(p[1])
            if not 0 <= n <= MAX_WOK_ITEMS or i + n >= len(lines) or len(out) + n > MAX_WOK_ITEMS:
                raise ValueError("bad walkmesh count")
            block = [lines[i + 1 + k].split() for k in range(n)]
            if key == "verts":
                c, s = math.cos(turn), math.sin(turn)
                verts = [(pos[0] + c * x - s * y, pos[1] + s * x + c * y, pos[2] + z)
                         for x, y, z in ((float(v[0]), float(v[1]), float(v[2]) if len(v) > 2 else 0.0)
                                         for v in block)]
            else:
                if verts is None:
                    raise ValueError("walkmesh faces before vertices")
                for f in block:
                    a, b, c_, mat = int(f[0]), int(f[1]), int(f[2]), int(f[7])
                    if not all(0 <= k < len(verts) for k in (a, b, c_)):
                        raise ValueError("walkmesh face points past its vertices")
                    pts = (*verts[a][:2], *verts[b][:2], *verts[c_][:2])
                    zs = (verts[a][2], verts[b][2], verts[c_][2])
                    if (all(math.isfinite(v) and abs(v) <= reach for v in pts)     # a tile is 10 m: +-5 plus slack
                            and all(math.isfinite(z) for z in zs)):
                        out.append((*pts, mat, *zs))
            i += n
        i += 1
    if verts is None:
        raise ValueError("walkmesh without vertices")
    return out


def material_ids(data):
    """{label in lower case: id} from surfacemat.2da ({} if it can't be read)."""
    if not data or len(data) > MAX_2DA_BYTES:
        return {}
    out = {}
    for p in (ln.split() for ln in data.decode("latin-1").splitlines()):
        if len(p) > 1 and p[0].isdigit():
            out.setdefault(p[1].lower(), int(p[0]))
    return out


EDGES = ("top", "left", "bottom", "right")       # counter-clockwise from north, as tile orientations turn


def tile_info(set_data):
    """{tile_id: (model resref, (north, west, south, east) edge crossers in lower case)} from a
    tileset .set file, for the tile as drawn (orientation 0)."""
    if not set_data or len(set_data) > MAX_SET_BYTES:
        return {}
    out = {}
    for m in re.finditer(r"^\[TILE(\d+)\]\s*$(.*?)(?=^\[)", set_data.decode("latin-1"), re.S | re.M):
        kv = {k.lower(): v.lower() for k, v in re.findall(r"^(\w+)=(\S*)", m.group(2), re.M)}
        if kv.get("model"):
            out[int(m.group(1))] = (kv["model"], tuple(kv.get(e, "")[:32] for e in EDGES))
    return out


def tile_models(set_data):
    """{tile_id: model resref} from a tileset .set file."""
    return {tid: model for tid, (model, _edges) in tile_info(set_data).items()}


def road_kinds(info):
    """The edge crossers that count as roads in this tileset: its roads, and its bridges if it has roads."""
    names = {e for _model, edges in info.values() for e in edges}
    roads = names & ROAD_NAMES
    return roads | ({BRIDGE} & names) if roads else set()


def turned_edges(edges, orient):
    """A tile's (north, west, south, east) edges once it's turned `orient` quarter turns counter-clockwise."""
    return tuple(edges[(k - orient) % 4] for k in range(4))


def road_band(sides, half_m):
    """TILE_CELLS square bool mask (row 0 = south): a band half_m wide either side of the lines from
    the tile's centre to the middle of each road edge in `sides` (north, west, south, east)."""
    n, c = TILE_CELLS, TILE_CELLS // 2
    hw = max(1, int(round(half_m / CELL)))
    lo, hi = max(0, c - hw), min(n, c + hw)
    band = np.zeros((n, n), dtype=bool)
    if not any(sides):
        return band
    band[lo:hi, lo:hi] = True
    north, west, south, east = sides
    if north:
        band[lo:, lo:hi] = True
    if south:
        band[:hi, lo:hi] = True
    if west:
        band[lo:hi, :hi] = True
    if east:
        band[lo:hi, lo:] = True
    return band


def _tri_area(t):
    x0, y0, x1, y1, x2, y2 = t[:6]
    return abs((x1 - x0) * (y2 - y0) - (x2 - x0) * (y1 - y0)) / 2


# ---- the grid --------------------------------------------------------------------------------------
def tile_mask(tris, walkable, orient, only=None):
    """TILE_CELLS x TILE_CELLS bool mask (row 0 = south) of one tile turned by `orient`: cells
    whose centre lies on a walkable triangle with no unwalkable one level with it or above (what's
    under a bridge doesn't close it: see ground_lines). only: just the triangles of that (walkable)
    material."""
    n = TILE_CELLS
    want = walkable if only is None else ({only} & walkable)
    walk = np.full((n, n), -np.inf)                # the highest of each at every cell centre
    block = np.full((n, n), -np.inf)
    a = math.radians(90 * orient)
    ca, sa = math.cos(a), math.sin(a)
    for t in tris:
        x0, y0, x1, y1, x2, y2, mat = t[:7]
        if mat not in want and mat in walkable:
            continue
        pts = [((5 + ca * x - sa * y) / CELL, (5 + sa * x + ca * y) / CELL) for x, y in ((x0, y0), (x1, y1), (x2, y2))]
        (ax, ay), (bx, by), (cx_, cy_) = pts
        gx0, gx1 = max(0, math.floor(min(ax, bx, cx_))), min(n - 1, math.ceil(max(ax, bx, cx_)))
        gy0, gy1 = max(0, math.floor(min(ay, by, cy_))), min(n - 1, math.ceil(max(ay, by, cy_)))
        if gx1 < gx0 or gy1 < gy0:
            continue
        px, py = np.meshgrid(np.arange(gx0, gx1 + 1) + 0.5, np.arange(gy0, gy1 + 1) + 0.5)

        def edge(ux, uy, vx, vy):
            return (vx - ux) * (py - uy) - (vy - uy) * (px - ux)
        e0, e1, e2 = edge(ax, ay, bx, by), edge(bx, by, cx_, cy_), edge(cx_, cy_, ax, ay)
        eps = 1e-9
        inside = ((e0 >= -eps) & (e1 >= -eps) & (e2 >= -eps)) | ((e0 <= eps) & (e1 <= eps) & (e2 <= eps))
        area = (bx - ax) * (cy_ - ay) - (by - ay) * (cx_ - ax)
        za, zb, zc = t[7:10] if len(t) > 7 else (0.0, 0.0, 0.0)
        z = (e1 * za + e2 * zb + e0 * zc) / area if abs(area) > 1e-9 else max(za, zb, zc)
        part = (walk if mat in want else block)[gy0:gy1 + 1, gx0:gx1 + 1]
        part[inside] = np.maximum(part, z)[inside]
    return (walk > -np.inf) & (walk - 0.01 > block)


def ground_lines(tris, walkable):
    """The height of the walkable ground along the lines through a tile's cell centres, as drawn:
    (rows, cols), TILE_CELLS lines of TILE_CELLS * LINE_STEP samples each, rows from the south
    running east and cols from the west running north. NaN where you can't walk: where two surfaces overlap the top
    one counts (a river bank carries on under the end of a bridge)."""
    n, m = TILE_CELLS, TILE_CELLS * LINE_STEP
    lines = (np.arange(n) + 0.5) * CELL - 5
    along = (np.arange(m) + 0.5) * CELL / LINE_STEP - 5
    out = []
    for flip in (False, True):
        z = np.full((n, m), np.nan)
        block = np.full((n, m), np.nan)
        for t in tris:
            (ax, ay, bx, by, cx, cy), mat = t[:6], t[6]
            za, zb, zc = t[7:10] if len(t) > 7 else (0.0, 0.0, 0.0)
            if flip:                               # along = y, across = x
                ax, ay, bx, by, cx, cy = ay, ax, by, bx, cy, cx
            det = (bx - ax) * (cy - ay) - (cx - ax) * (by - ay)
            if abs(det) < 1e-9:
                continue                           # upright: seen as a jump in height instead
            i0, i1 = np.searchsorted(along, (min(ax, bx, cx), max(ax, bx, cx) + 1e-9))
            j0, j1 = np.searchsorted(lines, (min(ay, by, cy), max(ay, by, cy) + 1e-9))
            if i0 >= i1 or j0 >= j1:
                continue
            px, py = along[None, i0:i1] - ax, lines[j0:j1, None] - ay
            u = (px * (cy - ay) - (cx - ax) * py) / det
            v = ((bx - ax) * py - px * (by - ay)) / det
            inside = (u >= -1e-9) & (v >= -1e-9) & (u + v <= 1 + 1e-9)
            part = (z if mat in walkable else block)[j0:j1, i0:i1]
            part[inside] = np.fmax(part, za + u * (zb - za) + v * (zc - za))[inside]
        z[block > z - 0.01] = np.nan
        out.append(z)
    return tuple(out)


def turned_lines(lines, orient):
    """ground_lines() of a tile once it's turned `orient` quarter turns counter-clockwise."""
    rows, cols = lines
    for _ in range(orient & 3):
        rows, cols = cols[:, ::-1], rows[::-1]
    return rows, cols


def closed_steps(z):
    """For lines of ground heights (N, cells * LINE_STEP): (N, cells) bool, is the step from each
    cell's centre to the next one's along the line closed? (The last cell of a line: False.)"""
    n, half = z.shape[1] // LINE_STEP, LINE_STEP // 2
    ok = np.abs(np.diff(z, axis=1)) <= MAX_RISE        # NaN (not walkable) compares False
    bad = np.zeros((z.shape[0], z.shape[1]), dtype=np.int32)
    bad[:, 1:] = np.cumsum(~ok, axis=1)
    first = np.arange(n - 1) * LINE_STEP + half - 1    # the samples just before one centre ...
    out = np.zeros((z.shape[0], n), dtype=bool)
    out[:, :-1] = bad[:, first + LINE_STEP + 1] > bad[:, first]          # ... to just past the next
    return out


def near_triangles(px, py, tris, clear):
    """Which points (px, py: arrays of one shape) are inside a triangle or within `clear` metres
    of one. tris: (T, 6) array of x0, y0, x1, y1, x2, y2; flat ones (upright faces) count too."""
    p = np.stack([px.ravel(), py.ravel()], axis=1)[:, None, :]
    t = tris.reshape(1, -1, 3, 2)
    inside_l = np.ones((p.shape[0], t.shape[1]), dtype=bool)
    inside_r = inside_l.copy()
    near = np.zeros_like(inside_l)
    for k in range(3):
        a, b = t[:, :, k], t[:, :, (k + 1) % 3]
        d, ap = b - a, p - a
        side = d[..., 0] * ap[..., 1] - d[..., 1] * ap[..., 0]
        inside_l &= side >= 0
        inside_r &= side <= 0
        L2 = (d * d).sum(-1)
        f = np.clip((ap * d).sum(-1) / np.where(L2 > 0, L2, 1.0), 0.0, 1.0)
        near |= ((ap - f[..., None] * d) ** 2).sum(-1) <= clear * clear
    area = np.abs((t[:, :, 1, 0] - t[:, :, 0, 0]) * (t[:, :, 2, 1] - t[:, :, 0, 1])
                  - (t[:, :, 2, 0] - t[:, :, 0, 0]) * (t[:, :, 1, 1] - t[:, :, 0, 1])) > 1e-9
    return (near | ((inside_l | inside_r) & area)).any(axis=1).reshape(px.shape)


def tile_rise(set_data):
    """Metres per tile height step, from a tileset's .set file (0 if it doesn't say)."""
    m = re.search(rb"^Transition=([\d.]{1,12})\s*$", (set_data or b"")[:MAX_SET_BYTES], re.M)
    try:
        v = float(m.group(1)) if m else 0.0
    except ValueError:
        return 0.0
    return v if v <= MAX_TILE_RISE else 0.0


def prop_models(data):
    """{appearance number: model resref} from placeables.2da ({} if it can't be read)."""
    if not data or len(data) > MAX_PLACEABLES_2DA:
        return {}
    split = re.compile(r'"[^"]*"|\S+').findall
    col, out = None, {}
    for ln in data.decode("latin-1").splitlines()[1:]:
        p = split(ln)
        if not p:
            continue
        if col is None:
            if "ModelName" not in p:
                return {}
            col = p.index("ModelName") + 1             # rows start with their index
        elif p[0].isdigit() and len(p) > col and p[col] != "****":
            out[int(p[0])] = p[col].lower()
    return out


class Grids:
    """Walkable grids by area layout, built from a Resources and cached on disk."""

    def __init__(self, resources):
        self.res = resources
        table = resources.get("surfacemat", SURFACEMAT)
        self.walkable = walk_materials(table)
        self.dirt = material_ids(table).get("dirt")
        self.infos, self.models, self.woks, self.masks = {}, {}, {}, {}
        self.rises, self.lines = {}, {}
        self.props, self.shapes = None, {}             # appearance -> model, model -> its triangles

    @staticmethod
    def path(tileset, w, h, tiles):
        return MAP_DIR / f"{Maps.key(tileset, w, h, tiles)}.walk{GRID_VERSION}"

    @staticmethod
    def road_path(tileset, w, h, tiles):
        return MAP_DIR / f"{Maps.key(tileset, w, h, tiles)}.road{ROAD_VERSION}"

    def info(self, tileset):
        if tileset not in self.infos:
            data = self.res.get(tileset, "set")
            self.infos[tileset] = tile_info(data)
            self.rises[tileset] = tile_rise(data)
            self.models[tileset] = {tid: model for tid, (model, _e) in self.infos[tileset].items()}
        return self.infos[tileset]

    def roads(self, tileset, w, h, tiles):
        """(H, W) bool array of road cells (row 0 = south; all False where there are none), or None
        when the area has no walkable grid. Only ever cells you can walk on."""
        grid = self.grid(tileset, w, h, tiles)
        if grid is None:
            return None
        path = self.road_path(tileset, w, h, tiles)
        cached = load_grid(path, grid.shape)
        if cached is not None:
            return cached & (grid > 0)
        info = self.info(tileset)
        kinds = road_kinds(info)
        roads = np.zeros(grid.shape, dtype=bool)
        if kinds:
            n = TILE_CELLS
            sides = []
            for tid, orient, _height in tiles:
                model, edges = info.get(tid, (None, ("",) * 4))
                sides.append((model, orient & 3, tuple(e in kinds for e in turned_edges(edges, orient & 3))))
            use_dirt = self.dirt_marks_roads(sides)
            for i, (model, orient, side) in enumerate(sides):
                time.sleep(0)                  # let the game loop in (see YIELD_EVERY)
                if not any(side):
                    continue
                band = road_band(side, ROAD_HALF)
                if use_dirt:
                    dirt = self.mask(model, orient, only=self.dirt)
                    if dirt is not None:
                        near = dirt & road_band(side, DIRT_REACH)
                        if near.sum() >= DIRT_FILL * band.sum():
                            band = near
                r, c = (i // w) * n, (i % w) * n
                roads[r:r + n, c:c + n] = band
            roads &= grid > 0
        save_grid(roads, path)
        return roads

    def dirt_marks_roads(self, sides):
        """Does this area's ground keep dirt for its roads? (Some tilesets have dirt everywhere.)"""
        if self.dirt is None or self.walkable is None:
            return False
        share = {True: [0.0, 0.0], False: [0.0, 0.0]}         # road tile? -> [dirt area, walkable area]
        for model, _orient, side in sides:
            self.mask(model, 0)                                # reads the walkmesh if it isn't yet
            tris = self.woks.get(model) if model else None
            if not tris:
                continue
            acc = share[any(side)]
            for t in tris:
                if t[6] in self.walkable:
                    a = _tri_area(t)
                    acc[1] += a
                    if t[6] == self.dirt:
                        acc[0] += a
        road = share[True][0] / share[True][1] if share[True][1] else 0.0
        other = share[False][0] / share[False][1] if share[False][1] else 0.0
        return road >= DIRT_SHARE and road >= DIRT_RATIO * other

    def grid(self, tileset, w, h, tiles):
        """(H, W) uint8 array of cell bits (see the top), row 0 = south, or None when the area has
        no usable walkmesh."""
        if self.walkable is None or not (isinstance(w, int) and isinstance(h, int)
                                         and 1 <= w <= MAX_AREA_TILES and 1 <= h <= MAX_AREA_TILES
                                         and len(tiles) == w * h):
            return None
        path = self.path(tileset, w, h, tiles)
        shape = (h * TILE_CELLS, w * TILE_CELLS)
        cached = load_grid(path, (3 * shape[0], shape[1]))     # free, wall east, wall north
        if cached is not None:
            try:
                path.touch()                           # recently used: the cache pruning keeps it
            except OSError:
                pass
            return with_walls(*np.split(cached, 3))
        self.info(tileset)
        models, rise = self.models[tileset], self.rises.get(tileset, 0.0)
        grid = np.zeros(shape, dtype=bool)
        rows = np.full((shape[0], shape[1] * LINE_STEP), np.nan, dtype=np.float32)
        cols = np.full((shape[1], shape[0] * LINE_STEP), np.nan, dtype=np.float32)
        n, m = TILE_CELLS, TILE_CELLS * LINE_STEP
        found = 0
        for i, (tid, orient, height) in enumerate(tiles):
            time.sleep(0)                      # let the game loop in (see YIELD_EVERY)
            mask = self.mask(models.get(tid), orient & 3)
            if mask is None:
                continue
            found += 1
            r, c = i // w, i % w
            grid[r * n:(r + 1) * n, c * n:(c + 1) * n] = mask
            along_x, along_y = self.ground(models[tid], orient & 3)
            rows[r * n:(r + 1) * n, c * m:(c + 1) * m] = along_x + height * rise
            cols[c * n:(c + 1) * n, r * m:(r + 1) * m] = along_y + height * rise
        if found * 2 < len(tiles):                     # mostly missing: paths would be nonsense
            return None
        east, north = closed_steps(rows), closed_steps(cols).T
        save_grid(np.concatenate([grid, east, north]), path)
        return with_walls(grid, east, north)

    def ground(self, model, orient):
        """ground_lines() of a tile model mask() could read, turned."""
        if model not in self.lines:
            self.lines[model] = ground_lines(self.woks[model], self.walkable)
        return turned_lines(self.lines[model], orient)

    def shape(self, appearance):
        """(T, 6) array: the triangles you can't walk into of a placed object's collision shape, in
        metres around it, or None (it has none: grass, ivy, a rug)."""
        if self.props is None:
            self.props = prop_models(self.res.get("placeables", TWODA))
        model = self.props.get(appearance)
        if not model:
            return None
        if model not in self.shapes:
            tris = []
            try:
                data = self.res.get(model, PWK)
                tris = parse_wok(data, PROP_REACH) if data else []
            except (ValueError, IndexError):
                pass
            tris = {t[:6] for t in tris if t[6] not in (self.walkable or ())}
            self.shapes[model] = np.array(sorted(tris), dtype=float) if tris else None
        return self.shapes[model]

    def props_mask(self, shape, props):
        """(H, W) bool array: the cells of a grid of this shape taken up by placed objects. props:
        (appearance, x, y, facing x, facing y) each; a model as drawn faces north."""
        H, W = shape
        out = np.zeros(shape, dtype=bool)
        for k, (appearance, x, y, fx, fy) in enumerate(props[:MAX_PROPS]):
            if not k & 31:
                time.sleep(0)                          # let the game loop in (see YIELD_EVERY)
            tris = self.shape(appearance)
            size = math.hypot(fx, fy)
            if tris is None or not (math.isfinite(x) and math.isfinite(y) and math.isfinite(size)):
                continue
            c, s = (fy / size, -fx / size) if size > 1e-6 else (1.0, 0.0)
            tx, ty = tris[:, 0::2], tris[:, 1::2]
            at = np.stack([x + c * tx - s * ty, y + s * tx + c * ty], axis=2)
            lo, hi = at.min(axis=(0, 1)) - PROP_CLEAR, at.max(axis=(0, 1)) + PROP_CLEAR
            x0, y0 = max(0, math.floor(lo[0] / CELL)), max(0, math.floor(lo[1] / CELL))
            x1, y1 = min(W, math.ceil(hi[0] / CELL)), min(H, math.ceil(hi[1] / CELL))
            if x0 >= x1 or y0 >= y1:
                continue
            px, py = np.meshgrid((np.arange(x0, x1) + 0.5) * CELL, (np.arange(y0, y1) + 0.5) * CELL)
            for part in range(0, len(at), 64):         # a detailed shape: a few at a time
                out[y0:y1, x0:x1] |= near_triangles(px, py, at[part:part + 64].reshape(-1, 6), PROP_CLEAR)
        return out

    def in_the_way(self, shape, props, points, end):
        """What the path along points runs into, for the log: up to 5 of the props."""
        out = []
        for p in props[:MAX_PROPS]:
            if self.shape(p[0]) is None or not crosses(self.props_mask(shape, (p,)), points, end):
                continue
            out.append(f"{self.props.get(p[0])} ({p[1]:.0f}, {p[2]:.0f})")
            if len(out) == 5:
                break
        return ", ".join(out)

    def mask(self, model, orient, only=None):
        if not model:
            return None
        if model not in self.woks:
            try:
                data = self.res.get(model, WOK)
                self.woks[model] = parse_wok(data) if data else None
            except (ValueError, IndexError):
                self.woks[model] = None
        if self.woks[model] is None:
            return None
        key = (model, orient, only)
        if key not in self.masks:
            self.masks[key] = tile_mask(self.woks[model], self.walkable, orient, only)
        return self.masks[key]


def save_grid(grid, path):
    h, w = grid.shape
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(h.to_bytes(4, "little") + w.to_bytes(4, "little") + np.packbits(grid).tobytes())
        os.replace(tmp, path)
    except OSError:
        pass
    finally:
        tmp.unlink(missing_ok=True)


def load_grid(path, shape):
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    h, w = int.from_bytes(raw[:4], "little"), int.from_bytes(raw[4:8], "little")
    if (h, w) != shape or len(raw) != 8 + (h * w + 7) // 8:
        return None
    bits = np.unpackbits(np.frombuffer(raw, dtype=np.uint8, offset=8), count=h * w)
    return bits.reshape(shape).astype(bool)


def with_walls(free, east, north):
    """The uint8 grid of these bool arrays (see the top)."""
    out = free.astype(np.uint8) * CELL_FREE
    out |= (free & east).astype(np.uint8) * WALL_E
    out |= (free & north).astype(np.uint8) * WALL_N
    return out


def open_steps(grid):
    """(east, north) bool arrays: can you step from each cell to the one east / north of it?"""
    g = grid.astype(np.uint8)
    free = g > 0
    east, north = np.zeros_like(free), np.zeros_like(free)
    east[:, :-1] = free[:, :-1] & free[:, 1:] & ((g[:, :-1] & WALL_E) == 0)
    north[:-1] = free[:-1] & free[1:] & ((g[:-1] & WALL_N) == 0)
    return east, north


def _stepper(grid):
    """steps(cell) -> [(cell, length)] you can step to: 8 directions, never cutting a corner or
    crossing a wall. Cells are indexes into the grid with a blocked border: no bounds checks."""
    Wp = grid.shape[1] + 2
    east, north = (np.pad(a, 1).ravel().tolist() for a in open_steps(grid))
    sq2 = math.sqrt(2)

    def steps(c):
        e, w, n, s = east[c], east[c - 1], north[c], north[c - Wp]
        out = []
        if e:
            out.append((c + 1, 1.0))
            if n and north[c + 1] and east[c + Wp]:
                out.append((c + Wp + 1, sq2))
            if s and north[c + 1 - Wp] and east[c - Wp]:
                out.append((c - Wp + 1, sq2))
        if w:
            out.append((c - 1, 1.0))
            if n and north[c - 1] and east[c + Wp - 1]:
                out.append((c + Wp - 1, sq2))
            if s and north[c - 1 - Wp] and east[c - Wp - 1]:
                out.append((c - Wp - 1, sq2))
        if n:
            out.append((c + Wp, 1.0))
        if s:
            out.append((c - Wp, 1.0))
        return out
    return steps


# ---- searching -------------------------------------------------------------------------------------
def cell_of(x, y):
    return int(math.floor(x / CELL)), int(math.floor(y / CELL))


def centre(c):
    return ((c[0] + 0.5) * CELL, (c[1] + 0.5) * CELL)


def snap(grid, x, y, radius_m):
    """Nearest walkable cell to (x, y) within radius_m, or None."""
    H, W = grid.shape
    cx, cy = cell_of(x, y)
    r = int(math.ceil(radius_m / CELL))
    x0, x1, y0, y1 = max(0, cx - r), min(W, cx + r + 1), max(0, cy - r), min(H, cy + r + 1)
    if x0 >= x1 or y0 >= y1:
        return None
    ys, xs = np.nonzero(grid[y0:y1, x0:x1])
    if not len(xs):
        return None
    d = (xs + x0 - cx) ** 2 + (ys + y0 - cy) ** 2
    k = int(np.argmin(d))
    if d[k] > r * r:
        return None
    return int(xs[k] + x0), int(ys[k] + y0)


def cell_costs(grid, roads):
    """(H, W) float array: what a step into each cell costs (ROAD_COST on a road, else 1), or None
    when there are no roads to prefer."""
    if roads is None or roads.shape != grid.shape or not (roads & (grid > 0)).any():
        return None
    return np.where(roads & (grid > 0), ROAD_COST, 1.0)


def astar(grid, start, ends, toward=None, max_expansions=MAX_EXPANSIONS, costs=None):
    """Cells from start to one of `ends` ({cell: extra cost of ending there}), 8 directions and
    never cutting a corner, or None. toward: the cell to aim the search at (one end, no extra
    cost); without it the search spreads evenly (any end will do). costs: cell_costs() (a step
    costs its length times the cost of the cell it lands on), None for every step alike."""
    H, W = grid.shape
    Wp = W + 2                                         # a blocked border: no bounds checks
    free = np.pad(grid > 0, 1).ravel().tolist()
    steps_from = _stepper(grid)
    weight = np.pad(costs, 1, constant_values=1.0).ravel().tolist() if costs is not None else None
    hscale = float(costs.min()) if costs is not None else 1.0   # the heuristic must never overestimate
    s = (start[1] + 1) * Wp + start[0] + 1
    goals = {(y + 1) * Wp + x + 1: extra for (x, y), extra in ends.items()}
    if not free[s] or not any(free[c] for c in goals):
        return None
    tx, ty = (toward[0] + 1, toward[1] + 1) if toward else (None, None)
    sq2 = math.sqrt(2)
    g = {s: 0.0}
    came = {}
    heap = [(0.0, s)]
    done = set()
    END = -1
    expanded = 0
    while heap:
        _, cur = heapq.heappop(heap)
        if cur == END:
            cur = came[END]
            out = [cur]
            while cur in came:
                cur = came[cur]
                out.append(cur)
            return [(i % Wp - 1, i // Wp - 1) for i in reversed(out)]
        if cur in done:
            continue
        done.add(cur)
        expanded += 1
        if expanded > max_expansions:
            return None
        if not expanded & YIELD_EVERY:
            time.sleep(0)                  # let the game loop in (see YIELD_EVERY)
        gc = g[cur]
        if cur in goals:
            ng = gc + goals[cur]
            if ng < g.get(END, 1e18):
                g[END], came[END] = ng, cur
                heapq.heappush(heap, (ng, END))
        for nb, cost in steps_from(cur):
            ng = gc + (cost if weight is None else cost * weight[nb])
            if ng < g.get(nb, 1e18):
                g[nb] = ng
                came[nb] = cur
                if tx is None:
                    h = 0.0
                else:                                  # octile distance: exact on an open grid
                    dx, dy = abs(nb % Wp - tx), abs(nb // Wp - ty)
                    h = (max(dx, dy) + (sq2 - 1) * min(dx, dy)) * hscale
                heapq.heappush(heap, (ng + h, nb))
    return None


def near_cells(grid, x, y, radius_m):
    """{cell: extra cost} of the walkable cells within radius_m of (x, y): ending further from it
    costs more than any detour, so the path ends as close to it as can be reached."""
    H, W = grid.shape
    fx, fy = x / CELL - 0.5, y / CELL - 0.5            # in cell-centre units
    r = radius_m / CELL
    out = {}
    for cy in range(max(0, int(fy - r)), min(H, int(fy + r) + 2)):
        for cx in range(max(0, int(fx - r)), min(W, int(fx + r) + 2)):
            d = math.hypot(cx - fx, cy - fy)
            if d <= r and grid[cy, cx]:
                out[(cx, cy)] = FAR_PENALTY * d
    return out


def line_clear(grid, a, b):
    """Is the straight line between cell centres a and b on walkable cells all the way, with no
    wall between them?"""
    (ax, ay), (bx, by) = a, b
    n = int(max(abs(bx - ax), abs(by - ay)) * 4) + 1
    ts = np.linspace(0.0, 1.0, n + 1)
    xs = np.floor(ax + 0.5 + (bx - ax) * ts).astype(int)
    ys = np.floor(ay + 0.5 + (by - ay) * ts).astype(int)
    if not grid[ys, xs].all():
        return False
    if grid.dtype == bool:
        return True

    def wall(x0, y0, x1, y1):                          # between neighbours in a row or column (or the same cell)
        x, y = np.minimum(x0, x1), np.minimum(y0, y1)
        bit = np.where(x0 != x1, WALL_E, np.where(y0 != y1, WALL_N, 0))
        return (grid[y, x] & bit) > 0
    x0, y0, x1, y1 = xs[:-1], ys[:-1], xs[1:], ys[1:]
    # past a corner: one of the two cells beside it has to do
    return not ((wall(x0, y0, x1, y0) | wall(x1, y0, x1, y1) | (grid[y0, x1] == 0))
                & (wall(x0, y0, x0, y1) | wall(x0, y1, x1, y1) | (grid[y1, x0] == 0))).any()


def line_cost(costs, a, b):
    """What walking the straight line between cell centres a and b costs (cells, by costs)."""
    (ax, ay), (bx, by) = a, b
    n = int(max(abs(bx - ax), abs(by - ay)) * 4) + 1
    ts = (np.arange(n) + 0.5) / n
    xs = np.floor(ax + 0.5 + (bx - ax) * ts).astype(int)
    ys = np.floor(ay + 0.5 + (by - ay) * ts).astype(int)
    return math.hypot(bx - ax, by - ay) * float(costs[ys, xs].mean())


def straighten(grid, cells, costs=None):
    """The few cells where the path has to turn (string pulling along the grid path). With costs,
    a shortcut must also cost no more than the cells it skips: it won't cut a road's corner over
    the grass."""
    if len(cells) <= 2:
        return list(cells)
    along = None
    if costs is not None:                              # cost along the grid path up to each cell
        along = [0.0]
        for p, q in zip(cells, cells[1:]):
            along.append(along[-1] + math.hypot(q[0] - p[0], q[1] - p[1]) * float(costs[q[1], q[0]]))
    out = [cells[0]]
    ai, last = 0, 1
    for k in range(2, len(cells)):
        c = cells[k]
        ok = line_clear(grid, cells[ai], c)
        if ok and along is not None:
            ok = line_cost(costs, cells[ai], c) <= (along[k] - along[ai]) * 1.02 + 0.5
        if not ok:
            out.append(cells[last])
            ai = last
        last = k
    out.append(cells[-1])
    return out


def door_pairs(grid, doors):
    """Pairs of doors ((x, y), (x, y)) that are a way through: each the other's nearest door,
    within DOOR_GAP, with no walkable ground straight between them (Arelith's Bramble Woods
    (North): a door on either side of a belt of trees, the road running up to each, and the
    trees' walkmesh solid between). Only tried for ground you can't otherwise reach (find_path):
    a building's rooms, each door with the next one past a wall, are joined on foot anyway."""
    snapped = {}
    for d in doors:
        d = (float(d[0]), float(d[1]))
        c = snap(grid, *d, SNAP_START)
        if c is not None:
            snapped.setdefault(d, c)                   # the same door recorded twice: once
    pts = list(snapped)

    def nearest(p):
        others = [q for q in pts if q != p]
        return min(others, key=lambda q: math.dist(p, q)) if others else None
    out = []
    for i, p in enumerate(pts):
        q = nearest(p)
        if (q is not None and pts.index(q) > i and nearest(q) == p and math.dist(p, q) <= DOOR_GAP
                and not line_clear(grid, snapped[p], snapped[q])):
            out.append((p, q))
    return out


def _leg(grid, a, goal, costs):
    """Cells from cell a to goal (x, y): to its walkable spot, else as near it as can be reached
    within SNAP_GOAL; None if neither."""
    b = snap(grid, *goal, SNAP_GOAL)
    if b is None:
        return None
    cells = astar(grid, a, {b: 0.0}, toward=b, costs=costs)
    return cells if cells is not None else astar(grid, a, near_cells(grid, *goal, SNAP_GOAL), costs=costs)


def _cells_len(cells):
    return sum(math.dist(u, v) for u, v in zip(cells, cells[1:])) * CELL


def crosses(mask, points, end):
    """Does the way along points ((x, y) in metres) run into a marked cell of mask? The last bit,
    within PROP_GOAL of end, doesn't count: signs, chests and gateposts stand where you're going."""
    H, W = mask.shape
    for a, b in zip(points, points[1:]):
        n = int(math.dist(a, b) / CELL * 4) + 1
        ts = np.linspace(0.0, 1.0, n + 1)
        xs, ys = a[0] + (b[0] - a[0]) * ts, a[1] + (b[1] - a[1]) * ts
        cx = np.clip(np.floor(xs / CELL).astype(int), 0, W - 1)
        cy = np.clip(np.floor(ys / CELL).astype(int), 0, H - 1)
        if (mask[cy, cx] & (np.hypot(xs - end[0], ys - end[1]) > PROP_GOAL)).any():
            return True
    return False


def find_path_round(grid, props, start, goal, roads=None, doors=()):
    """(points, blocked): find_path(), but round the cells of props (bool array, see props_mask)
    if there's a way. blocked: there isn't, and the path runs through some."""
    points, end = _find_path(grid, start, goal, roads, doors)
    if not points or props is None or end is None or not crosses(props, points, end):
        return points, False
    clear = np.where(props, 0, grid).astype(grid.dtype)
    a = snap(clear, *start, SNAP_START)
    ends = near_cells(clear, *end, PROP_GOAL)
    if a is None or not ends:
        return points, True
    costs = cell_costs(clear, roads)
    b = min(ends, key=ends.get)
    cells = astar(clear, a, {b: 0.0}, toward=b, costs=costs) or astar(clear, a, ends, costs=costs)
    if cells is None:
        return points, True
    turns = [centre(c) for c in straighten(clear, cells, costs)[1:-1]]
    if math.dist(end, goal) > SNAP_GOAL:               # short of the goal: see _find_path
        turns.append(centre(cells[-1]))
    return [tuple(start)] + turns + [tuple(goal)], False


def find_path(grid, start, goal, roads=None, doors=()):
    """[(x, y), ...] in metres from start to goal along walkable ground, or None. The path ends
    at the walkable spot nearest the goal, or if that can't be reached (a walled-off corner),
    through a pair of doors (see door_pairs), or as near the goal as you can get. roads: road
    cells to keep to where that isn't a long way round. doors: (x, y) of the area's doors."""
    return _find_path(grid, start, goal, roads, doors)[0]


def _find_path(grid, start, goal, roads=None, doors=()):
    """(find_path(), the (x, y) where it stops being on walkable ground near the goal)"""
    a = snap(grid, *start, SNAP_START)
    b = snap(grid, *goal, SNAP_GOAL)
    if a is None or b is None:
        return None, None
    costs = cell_costs(grid, roads)
    cells = astar(grid, a, {b: 0.0}, toward=b, costs=costs)
    if cells is None:
        cells = astar(grid, a, near_cells(grid, *goal, SNAP_GOAL), costs=costs)
    if cells is None and doors:
        # cut off on foot: through a door on this side and out of its pair on the far side
        best = None
        for p, q in door_pairs(grid, doors):
            for u, v in ((p, q), (q, p)):
                there = _leg(grid, a, u, costs)
                out = snap(grid, *v, SNAP_START)
                on = _leg(grid, out, goal, costs) if there and out else None
                if on:
                    n = _cells_len(there) + math.dist(u, v) + _cells_len(on)
                    if best is None or n < best[0]:
                        best = (n, there, u, v, on)
        if best:
            _, there, u, v, on = best
            mid = [tuple(u), tuple(v)]
            return ([tuple(start)] + [centre(c) for c in straighten(grid, there, costs)[1:-1]] + mid
                    + [centre(c) for c in straighten(grid, on, costs)[1:-1]] + [tuple(goal)]), None
    short = None
    if cells is None:
        # on ground you can't get to from here (a ship's deck off the end of a pier): to the
        # nearest spot you can reach instead, then the line points the rest of the way
        short = nearest_reachable(grid, a, goal)
        if short is not None and short != a:
            cells = astar(grid, a, {short: 0.0}, toward=short, costs=costs)
    if cells is None:
        return None, None
    turns = [centre(c) for c in straighten(grid, cells, costs)[1:-1]]
    if short is not None:
        turns.append(centre(short))
    return [tuple(start)] + turns + [tuple(goal)], centre(cells[-1])


def nearest_reachable(grid, start_cell, goal, max_cells=MAX_EXPANSIONS):
    """The cell you can walk to from start_cell that's nearest goal (x, y in metres)."""
    H, W = grid.shape
    Wp = W + 2
    east, north = (np.pad(a, 1).ravel().tolist() for a in open_steps(grid))
    s = (start_cell[1] + 1) * Wp + start_cell[0] + 1
    gx, gy = goal[0] / CELL - 0.5 + 1, goal[1] / CELL - 0.5 + 1      # in padded cells
    seen = {s}
    todo = [s]
    best, best_d = s, float("inf")
    while todo and len(seen) < max_cells:
        nxt = []
        for i in todo:
            y, x = divmod(i, Wp)
            d = (x - gx) ** 2 + (y - gy) ** 2
            if d < best_d:
                best, best_d = i, d
            for j, ok in ((i + 1, east[i]), (i - 1, east[i - 1]), (i + Wp, north[i]), (i - Wp, north[i - Wp])):
                if ok and j not in seen:
                    seen.add(j)
                    nxt.append(j)
        todo = nxt
    y, x = divmod(best, Wp)
    return x - 1, y - 1


def distances(grid, start, targets, max_expansions=MAX_EXPANSIONS):
    """{target: metres on foot, or None if there's no way} from start to each target (x, y),
    all from one search. Grid steps run a few percent longer than a straight line, so a leg
    counts as GRID_STRETCH shorter, and never shorter than the straight line itself."""
    out = {t: None for t in targets}
    a = snap(grid, *start, SNAP_START)
    if a is None:
        return out
    H, W = grid.shape
    Wp = W + 2
    want = {}
    for t in targets:
        b = snap(grid, *t, SNAP_GOAL)
        if b is not None:
            want.setdefault((b[1] + 1) * Wp + b[0] + 1, []).append((t, b))
    if not want:
        return out
    steps_from = _stepper(grid)
    s = (a[1] + 1) * Wp + a[0] + 1
    g = {s: 0.0}
    heap = [(0.0, s)]
    done = set()
    left = set(want)
    lead = math.dist(start, centre(a))
    while heap and left and len(done) < max_expansions:
        cost, cur = heapq.heappop(heap)
        if cur in done:
            continue
        done.add(cur)
        if not len(done) & YIELD_EVERY:
            time.sleep(0)                  # let the game loop in (see YIELD_EVERY)
        if cur in left:
            left.discard(cur)
            for t, b in want[cur]:
                metres = lead + cost * CELL / GRID_STRETCH + math.dist(centre(b), t)
                out[t] = max(math.dist(start, t), metres)
        for nb, c in steps_from(cur):
            ng = cost + c
            if ng < g.get(nb, 1e18):
                g[nb] = ng
                heapq.heappush(heap, (ng, nb))
    return out


def key_xy(xy):
    return (round(float(xy[0]), 1), round(float(xy[1]), 1))


def dist_path(tileset, w, h, tiles):
    return MAP_DIR / f"{Maps.key(tileset, w, h, tiles)}.walkdist{DIST_VERSION}"


def load_dists(path):
    """{(from, to): metres or None} saved for one layout (our own cache; damaged = empty)."""
    import json
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        out = {}
        for k, v in raw.items():
            a, b = k.split("|")
            fx, fy = map(float, a.split(","))
            tx, ty = map(float, b.split(","))
            if v is not None and not (isinstance(v, (int, float)) and math.isfinite(v) and v >= 0):
                continue
            out[((fx, fy), (tx, ty))] = None if v is None else float(v)
        return out
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def save_dists(table, path):
    import json
    data = {f"{a[0]},{a[1]}|{b[0]},{b[1]}": (None if v is None else round(v, 1)) for (a, b), v in table.items()}
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass
    finally:
        tmp.unlink(missing_ok=True)


# ---- following a path ------------------------------------------------------------------------------
class Walk:
    """Where you are on a path: the rest of it from you, how far that is, and where to head now."""

    def __init__(self, points, length, aim, off):
        self.points, self.length, self.aim, self.off = points, length, aim, off


def _project(p, a, b):
    ax, ay = a
    dx, dy = b[0] - ax, b[1] - ay
    L2 = dx * dx + dy * dy
    t = 0.0 if L2 == 0 else max(0.0, min(1.0, ((p[0] - ax) * dx + (p[1] - ay) * dy) / L2))
    q = (ax + t * dx, ay + t * dy)
    return q, math.dist(p, q)


class Route:
    def __init__(self, area, target, points):
        self.area, self.target, self.points = area, target, points
        self.blocked = False                           # runs through props: there was no way round
        self.seg = 0                                   # the segment you're on (only moves forward)

    def follow(self, pos):
        pts = self.points
        best = None
        for i in range(self.seg, len(pts) - 1):
            _q, d = _project(pos, pts[i], pts[i + 1])
            if best is None or d < best[1] - 1e-6:
                best = (i, d)
        if best is None:
            return Walk([tuple(pos), pts[-1]], math.dist(pos, pts[-1]), pts[-1], 0.0)
        i, off = best
        self.seg = i
        rest = [tuple(pos)] + pts[i + 1:]
        length = sum(math.dist(a, b) for a, b in zip(rest, rest[1:]))
        aim = rest[1]
        if math.dist(pos, aim) < 1.5 and len(rest) > 2:
            aim = rest[2]                              # at the corner already: head for the next one
        return Walk(rest, length, aim, off)


def _same(a, b):
    return a is not None and b is not None and abs(a[0] - b[0]) < 0.05 and abs(a[1] - b[1]) < 0.05


class Paths:
    """Paths in the area you're in, searched on a background thread."""

    def __init__(self, log=print, make_resources=None, fill=True):
        self.log = log
        self.make_resources = make_resources
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.layout, self.host = None, None            # (area, (tileset, w, h, tiles)) of the area you're in
        self.want = None                               # (area, start, target): the search to run next
        self.route = None                              # the last path found
        self.failed = None                             # (area, start, target, when) of the last "no path"
        self.thread = None
        self.fill = fill                               # False: only read tables another GPS window saved
        self.dists = {}                                # area -> {(from, to): metres or None (no way)}
        self.dists_for = {}                            # area -> layout those distances belong to
        self.jobs = []                                 # [(area, layout, sources, targets)], most wanted first
        self.here = None                               # (area, pos, {target: metres or None}) from you
        self.here_want = None                          # (area, pos, targets): distances from you to work out
        self.prefer_roads = True                       # the "prefer_roads" setting (see set_prefer_roads)
        self.props = None                              # (area, props loaded there): see set_props
        self.here_stale = False                        # the props changed since `here` was worked out
        self.pos = None                                # where walk() was last asked from
        self.doors = {}                                # area -> ((x, y), ...) doors a path may go through

    def set_prefer_roads(self, on):
        """Keep to roads where there are some (the setting). A change finds the path again."""
        on = bool(on)
        with self.lock:
            if on == self.prefer_roads:
                return
            self.prefer_roads = on
            self.route, self.failed = None, None

    def set_doors(self, area, doors):
        """The doors in `area` a path on foot may go through (see door_pairs). A change finds the
        path again."""
        doors = tuple((float(x), float(y)) for x, y in doors)
        with self.lock:
            if self.doors.get(area) == doors:
                return
            self.doors[area] = doors
            if self.route and self.route.area == area:
                self.route = None
            if self.failed and self.failed[0] == area:
                self.failed = None

    def set_props(self, area, props):
        """The placed objects the game has loaded in `area`, the one you're in: a tuple of
        (appearance, x, y, facing x, facing y). Paths go round them, and a path that turns out to
        run into one (they load as you walk) is found again."""
        with self.lock:
            if self.props is not None and self.props[0] == area and self.props[1] == props:
                return
            self.props = (area, props)
            self.here_stale = True
        self.wake.set()

    def set_area(self, area, layout, host=None):
        """The area you're in now and its tile layout (None: unknown, straight lines)."""
        if not available():
            return
        with self.lock:
            self.layout = (area, layout) if layout else None
            self.host = host
            self.want = None
        self.start()
        self.wake.set()

    def walk(self, area, pos, target):
        """The way on foot from pos to target in `area`, or None (straight line)."""
        if not available() or target is None or pos is None:
            return None
        pos = (float(pos[0]), float(pos[1]))
        target = (float(target[0]), float(target[1]))
        with self.lock:
            r = self.route
            here = self.layout and self.layout[0] == area
            if not here:
                return None
            self.pos = pos
            w = r.follow(pos) if r and r.area == area and _same(r.target, target) else None
            if w is None or w.off > STRAY:
                self._ask(area, pos, target)
        if w is None or w.off > LOST:
            return None
        return w

    # ---- walking distances between exits, for choosing routes --------------------------------------
    def cost(self, area, frm, to):
        """Metres on foot from point frm to point to in `area`: a number, math.inf (no way there),
        or None (not known yet: use a straight line)."""
        with self.lock:
            table = self.dists.get(area)
            if table is None:
                return None
            k = (key_xy(frm), key_xy(to))
            if k not in table:
                return None
            v = table[k]
        return math.inf if v is None else v

    def here_cost(self, area, to):
        """Like cost(), from where you were when the distances from you were last worked out."""
        with self.lock:
            h = self.here
        if not h or h[0] != area:
            return None
        k = key_xy(to)
        if k not in h[2]:
            return None
        return math.inf if h[2][k] is None else h[2][k]

    def want_here(self, area, pos, targets):
        """Work out the distances from you (pos) to these targets, if you've moved far enough."""
        if not available():
            return
        targets = tuple(sorted({key_xy(t) for t in targets}))
        with self.lock:
            h = self.here
            if (h and h[0] == area and not self.here_stale and math.dist(h[1], pos) < HERE_MOVED
                    and set(targets) <= set(h[2])):
                return
            w = self.here_want
            if w and w[0] == area and math.dist(w[1], pos) < HERE_MOVED and w[2] == targets:
                return
            self.here_want = (area, (float(pos[0]), float(pos[1])), targets)
            self.here_stale = False
        self.wake.set()

    def want_distances(self, jobs):
        """Areas to work out exit-to-exit distances for, most wanted first:
        [(area, layout, sources, targets)]. Replaces the previous list."""
        if not available():
            return
        clean = []
        for area, layout, sources, targets in jobs:
            if layout:
                clean.append((area, layout, tuple(sorted({key_xy(p) for p in sources})),
                              tuple(sorted({key_xy(p) for p in targets}))))
        with self.lock:
            self.jobs = clean
            if not self.fill:         # read what the other window has saved since
                for area, *_ in clean:
                    self.dists_for.pop(area, None)
        self.start()
        self.wake.set()

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, name="paths", daemon=True)
            self.thread.start()

    def _next_job(self):
        """(area, layout, source, targets) still to work out, or None. Loads saved tables on the way."""
        with self.lock:
            jobs = list(self.jobs)
        for area, layout, sources, targets in jobs:
            with self.lock:
                fresh = self.dists_for.get(area) != layout
            if fresh:
                table = load_dists(dist_path(*layout))
                with self.lock:
                    self.dists[area], self.dists_for[area] = table, layout
            with self.lock:
                table = self.dists.get(area, {})
                for src in sources:
                    missing = tuple(t for t in targets if (src, t) not in table and t != src)
                    if missing:
                        return area, layout, src, missing
        return None

    def _ask(self, area, pos, target):
        f = self.failed
        if f and f[0] == area and _same(f[2], target) and time.time() - f[3] < RETRY_AFTER:
            return                                     # just failed: don't search again as you walk
        w = self.want
        if w and w[0] == area and _same(w[2], target) and math.dist(w[1], pos) < 1.0:
            return
        self.want = (area, pos, target)
        self.wake.set()

    def _run(self):
        grids, grids_host = None, object()
        cache = {}                                     # layout -> grid (the area you're in + one more)
        road_cache = {}                                # its roads
        mask, mask_for, checked = None, None, None     # the cells taken up by props, for which props
        while True:
            self.wake.wait()
            self.wake.clear()
            with self.lock:
                layout, host, want, here_want = self.layout, self.host, self.want, self.here_want
                props = self.props
            try:
                if grids is None or host != grids_host:
                    grids_host = host
                    grids = Grids(self.make_resources(host) if self.make_resources else _resources(host))
                    cache, road_cache = {}, {}
                    mask, mask_for, checked = None, None, None

                def grid_of(area, lay):
                    key = repr(lay)
                    if key not in cache:
                        t0 = time.time()
                        g = grids.grid(*lay)
                        if len(cache) >= 2:
                            cache.pop(next(iter(cache)))
                        cache[key] = g
                        self.log(f"paths: {area} " + (f"walkable grid in {time.time() - t0:.2f}s"
                                                      if g is not None else "has no usable walkmesh"))
                    return cache[key]

                def roads_of(area, lay):
                    key = "roads " + repr(lay)
                    if key not in road_cache:
                        t0 = time.time()
                        r = grids.roads(*lay)
                        road_cache.clear()                 # only the area you're in
                        road_cache[key] = r
                        if r is not None and r.any():
                            self.log(f"paths: {area} roads ({int(r.sum()) * CELL * CELL:.0f} m2) "
                                     f"in {time.time() - t0:.2f}s")
                    return road_cache[key]
                if props and layout and props[0] == layout[0]:
                    if mask_for is None or mask_for[0] != layout or mask_for[1] is not props:
                        grid = grid_of(*layout)
                        t0 = time.time()
                        new = grids.props_mask(grid.shape, props[1]) if grid is not None else None
                        if mask_for is None or mask_for[0] != layout:
                            self.log(f"paths: {props[0]} {len(props[1])} props in {time.time() - t0:.2f}s")
                        same = mask is not None and new is not None and np.array_equal(mask, new)
                        mask, mask_for = new, (layout, props)
                        if not same and self._recheck(props[0], mask):
                            continue
                else:
                    mask, mask_for = None, None
                if want and layout and want[0] == layout[0]:
                    grid = grid_of(*layout)
                    with self.lock:
                        prefer = self.prefer_roads
                    self._find(want, grid, roads_of(*layout) if prefer and grid is not None else None,
                               mask, lambda pts, end: grids.in_the_way(grid.shape, props[1], pts, end))
                elif here_want and layout and here_want[0] == layout[0]:
                    self._from_here(here_want, grid_of(*layout), mask)
                else:
                    self._fill_step(grid_of)
            except Exception as e:                     # never break navigation over a path
                self.log(f"paths: {e!r}")
                with self.lock:
                    if want and self.want == want:
                        self.want, self.failed = None, (*want, time.time())
                    if here_want and self.here_want == here_want:
                        self.here_want = None
                time.sleep(1.0)

    def _recheck(self, area, mask):
        """The props changed: if the path you're on runs into one, or only ran through them for
        want of a way round, ask for it again. True if it did."""
        with self.lock:
            r, pos = self.route, self.pos
            if mask is None or r is None or r.area != area or pos is None or self.want:
                return False
            rest = [pos] + r.points[r.seg + 1:]
            if not r.blocked and not crosses(mask, rest, r.points[-1]):
                return False
            self.want = (area, pos, r.target)
        self.wake.set()
        return True

    def _find(self, want, grid, roads=None, props=None, blame=None):
        t0 = time.time()
        with self.lock:
            doors = self.doors.get(want[0], ())
        points, blocked = (find_path_round(grid, props, want[1], want[2], roads, doors)
                           if grid is not None else (None, False))
        with self.lock:
            if self.want != want:
                self.wake.set()                        # asked for something else meanwhile
                return
            self.want = None
            if points:
                self.route, self.failed = Route(want[0], want[2], points), None
                self.route.blocked = blocked
            else:
                self.failed = (*want, time.time())
        self.log(f"paths: {want[0]} {'found' if points else 'no path'} "
                 f"in {time.time() - t0:.2f}s" + (f", {len(points) - 2} turns" if points else "")
                 + (", through props (no way round)" if blocked else ""))
        if blocked and blame and getattr(self, "_blamed", None) != (want[0], want[2]):
            self._blamed = (want[0], want[2])          # once per spot, not at every step
            self.log(f"paths: {want[0]} in the way: {blame(points, points[-1])}")
        self.wake.set()                                # more may be waiting

    def _from_here(self, here_want, grid, props=None):
        area, pos, targets = here_want
        found = {}
        if grid is not None and props is not None:
            found = distances(np.where(props, 0, grid).astype(grid.dtype), pos, targets)
        if grid is not None and (props is None or None in found.values()):
            for t, d in distances(grid, pos, targets).items():
                if found.get(t) is None:               # only through props (a gate, maybe): prefer another way
                    found[t] = d if d is None or props is None else d + BLOCKED_DETOUR
        with self.lock:
            if self.here_want == here_want:
                self.here_want = None
            self.here = (area, pos, {t: found.get(t) for t in targets})
        self.wake.set()

    def _fill_step(self, grid_of):
        """One background search: the distances from one arrival point to an area's exits."""
        job = self._next_job()
        if job is None:
            return
        area, layout, src, targets = job
        grid = grid_of(area, layout) if self.fill else None
        if grid is None:              # no walkmesh (or another window works them out): straight lines
            with self.lock:
                self.jobs = [j for j in self.jobs if j[0] != area]
            self.wake.set()
            return
        found = distances(grid, src, targets)
        with self.lock:
            if self.dists_for.get(area) != layout:
                return
            table = self.dists.setdefault(area, {})
            for t in targets:
                table[(src, t)] = found.get(t)
            done = not any((s_, t) not in table for a_, _lay, srcs, tgts in self.jobs if a_ == area
                           for s_ in srcs for t in tgts if t != s_)
            snapshot = dict(table) if done else None
        if snapshot is not None:
            save_dists(snapshot, dist_path(*layout))
        time.sleep(FILL_PAUSE)
        self.wake.set()


def _resources(host):
    from .resources import Resources
    return Resources(host)
