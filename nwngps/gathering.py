"""Arelith Resource Gathering Helper: the herb, ore and gem nodes around you, live.

Off unless the "arelith_gathering" setting is on, and only ever on Arelith: other servers'
placeables are never matched. Nothing is saved: what's shown is what the game has loaded around
you this visit to the area (it loads a placeable as you come within 45 m, measured 2026-12-19,
and drops it at no fixed distance later; see Session._nodes). Players keep the nodes they want as
saved places.

Arelith's nodes, from placeable scans (recon/placeables.py, 2026-12-19):
  herbs  "Herb (Harnak)", "Bush (Cotton)", or a bare name like "Moonflower" on the herb model K10
  ore    "Resource (Coal)", "Resource (Sand)"
  gems   "Mineral Deposit (Garnet)"
"""
import re

ARELITH_WORLDS = {"nwnarelith.com"}     # session.world_from() of every Arelith server
KINDS = ("herb", "ore", "gem")
READ_EVERY = 1.0                        # seconds between reads of the area's nodes
LOAD_RANGE = 45.0                       # metres: the game loads a placeable as you come this close
GONE_RANGE = 38.0                       # metres: a remembered node missing this close was picked
MAX_NODES = 200                         # never draw more than this many

_PREFIXES = (("Mineral Deposit (", "gem"), ("Resource (", "ore"), ("Herb (", "herb"), ("Bush (", "herb"))
_HERB_MODELS = {"k10"}
_INNER = re.compile(r"\(([^()]{1,40})\)\s*$")


def enabled(settings, world):
    """True when the helper should run: the setting is on and you're on Arelith."""
    return bool((settings or {}).get("arelith_gathering")) and world in ARELITH_WORLDS


def classify(name, model=None):
    """(kind, label) for an Arelith gathering node, else None. label is what's gathered
    ("Garnet" from "Mineral Deposit (Garnet)"), or the whole name."""
    name = (name or "").strip()
    if not name or len(name) > 80:
        return None
    for prefix, kind in _PREFIXES:
        if name.startswith(prefix):
            m = _INNER.search(name)
            return kind, (m.group(1).strip() if m else name)
    if (model or "").strip().lower() in _HERB_MODELS:
        return "herb", name
    return None
