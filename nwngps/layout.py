"""Field offsets for client objects, build 26c6e573 (Oct 6 2025).
Discovered in recon; see recon/FINDINGS.md. Re-verify after game patches."""

# vtable RVAs (find_vtables.py)
VTABLES = {
    "CNWCArea": 0xE45A38,
    "CNWCCreature": 0xE474E8,
    "CNWCDoor": 0xE52F68,
    "CNWCTrigger": 0xE533F8,
    "CNWCMapPin": 0xE72800,
    "CNWCPlaceable": 0xE53950,
    "CNWCModule": 0xE44D18,
}

# Pointer chains (offsets applied as: p = *(p + off) for each)
G_APP_MANAGER = 0x12DF970                    # exported global RVA
CHAIN_CLIENT_INTERNAL = [0x0, 0x8]           # CAppManager -> CClientExoApp -> internal
INTERNAL_MODULE = 0x30                       # -> CNWCModule*
MODULE_CURRENT_AREA = 0xF8                   # -> CNWCArea*
INTERNAL_PLAYER_ID = 0x48                    # u32 our creature's object id (0xFFFFFFF6 seen) -> object table
# (the old +0x640 -> +0xE8 chain moved between sessions; don't use it)

# CNWCObject common header
OBJ_ID = 0x08          # uint32 client object id
OBJ_AREA = 0x30        # CNWCArea*
OBJ_POS = 0x38         # float x, y, z
OBJ_FACING = 0x44      # float x, y, z (unit vector)

# CNWCArea
AREA_OBJ_ID = 0x118    # uint32
AREA_RESREF = 0x128    # char[16] inline
AREA_TILESET = 0x150   # char[16] inline
AREA_NAME = 0x238      # char* (CExoString)
AREA_WIDTH = 0x0C      # int32 tiles (7x9 Mercantile Building, 15x12 Cordor Frontier)
AREA_HEIGHT = 0x10     # (+0x2A0 was wrong: that's the size of a 10-entry list)

AREA_TILES = 0x298     # CNWCTile[w*h], contiguous, row-major from the south-west corner
TILE_STRIDE = 0x60
TILE_ID, TILE_HEIGHT, TILE_X, TILE_Y, TILE_ORIENT = 0x14, 0x18, 0x1C, 0x20, 0x24   # from CNWTile setters
AREA_PINS = 0x2B8      # CExoArrayList<CNWCMapPin*> {ptr, int size, int cap}
AREA_OBJECT_IDS = 0x318  # CExoArrayList<OBJECT_ID>: every object in the area
AREA_SOUND_IDS = 0x2C8   # CExoArrayList<OBJECT_ID>: sound objects
AREA_PLACEABLE_IDS = 0x338

# Client object table: hash array of node* indexed by (id & 0x7FFFFFFF) % N,
# node = {u32 key, pad, CGameObject* obj, node* next}
OBJTABLE_BUCKETS = 65536
NODE_KEY, NODE_OBJ, NODE_NEXT = 0x0, 0x8, 0x10

# CNWCMapPin
PIN_TEXT = 0x178       # char* (CExoString)

# CNWCDoor
DOOR_NAME = 0x170      # char*
DOOR_TAG = 0x1C8       # char*

# CNWCPlaceable (recon/placeables.py; objects are 0x210 apart; no tag on the client)
PLC_NAME = 0x170       # char*: "Resource (Coal)", "Torch Bracket"; empty for props you can't use
PLC_APPEARANCE = 0x190  # u16: placeables.2da row (matched against 23 models, 2026-12-24)
PLC_MODEL = 0x1E0      # char*: appearance model, e.g. "K10", "crys_grnt"

# CNWCModule
MODULE_NAME = 0x18     # char*
MODULE_NWSYNC_URL = 0xB0   # shared by all servers of one world (e.g. all Arelith servers)
MODULE_SERVER_NAME = 0xD8  # e.g. "ARE_CitiesAndPlanes": identifies the server within the world
MODULE_PLAYER_ID = 0x124   # u32 copy of our creature id

# Your group, from the party bar (the portraits down the side of the screen). The bar is rebuilt on
# every area change; this static always points at the current one. Optional: if the classes don't
# check out (a game update), group markers are off and everything else works as before.
PARTY_VTABLES = {"CPanelPartyBar": 0xE4F828, "CPanelPartyMember": 0xE4F720}
G_PARTY_BAR = 0x1427A88    # static RVA -> CPanelPartyBar*
BAR_MEMBERS = 0x1190       # CExoArrayList<CPanelPartyMember*>: group members and their associates
MEMBER_ID = 0x1E8          # u32 object id of the member's creature (ids change with the area)
MEMBER_PARENT = 0x68       # the bar for a player; the owner's member panel for an associate
PARTY_MAX = 64             # list sizes past this are a misread
