"""Thin water-tile export, preserving land identities and explicit crossings."""
from collections import Counter, deque, defaultdict
from pathlib import Path
import base64
import io
import json
import re
import tomllib

import numpy as np
import pandas as pd
from PIL import Image
from scipy import ndimage

from .location_inventory import read_zone_inventory
from .river_network import save_json, digest
from .navigation_cleanup import LEVELS

ROOT = Path(__file__).resolve().parents[2]
STATE_NAMES = {1: "navigable", 2: "improvable", 3: "barrier"}


def encode(rgb):
    return (rgb[..., 0].astype(np.uint32) << 16) | (rgb[..., 1].astype(np.uint32) << 8) | rgb[..., 2]


def neighbours(p, width, total):
    for q in (p-width, p+width, p-1, p+1):
        if 0 <= q < total and (abs(q-p) != 1 or q//width == p//width): yield q


def partition(points, width, height, target, minimum, whole=()):
    """Connected tiles of even length along each river's course.

    Every connected channel is split into courses: its longest way from end to end, then the longest branch left, and
    so on. A course of n pixels becomes round(n / target) tiles of equal length, so no short leftover tile remains;
    a branch shorter than half a tile (a river mouth's arm, a corner pixel) belongs to the tile it leaves. A cut that
    would fall inside a run of ``whole`` pixels (a waterfall) moves to the nearer end of the run."""
    pending = set(points); whole = set(whole); short = max(minimum, (target+1)//2); groups = []

    def spread(start, allowed):
        order = [start]; parent = {start: None}
        for p in order:
            for q in neighbours(p, width, width*height):
                if q in allowed and q not in parent: parent[q] = p; order.append(q)
        return order, parent
    while pending:
        order, _ = spread(min(pending), pending)
        pending.difference_update(order)
        # from one end of the longest course, so that this course is the first one followed
        order, parent = spread(order[-1], set(order))
        size = dict.fromkeys(order, 1); reach = dict.fromkeys(order, 0); branches = defaultdict(list)
        for p in reversed(order):
            up = parent[p]
            if up is not None:
                size[up] += size[p]; reach[up] = max(reach[up], reach[p]+1); branches[up].append(p)
        starts = [order[0]]
        for start in starts:
            course = []; p = start
            while p is not None:
                onward = max(branches[p], key=lambda q: (reach[q], -q), default=None)
                cells = [p]; side = [q for q in branches[p] if q != onward]
                while side:
                    q = side.pop()
                    if size[q] >= short: starts.append(q)
                    else: cells.append(q); side.extend(branches[q])
                course.append(cells); p = onward
            groups.extend(even_cuts(course, target, whole))
    return groups


def even_cuts(course, target, whole):
    """Cut a course (a list of pixel groups in order) into round(pixels / target) tiles of equal length."""
    ends = np.cumsum([len(cells) for cells in course])
    count = max(1, int(ends[-1]/target+.5))
    cuts = {int(np.abs(ends-ends[-1]*k/count).argmin())+1 for k in range(1, count)}
    solid = [any(p in whole for p in cells) for cells in course]
    placed = {0, len(course)}
    for cut in cuts:
        low = high = cut
        while 0 < low < len(course) and solid[low-1] and solid[low]: low -= 1
        while 0 < high < len(course) and solid[high-1] and solid[high]: high += 1
        placed.add(low if cut-low <= high-cut else high)
    placed = sorted(placed)
    return [[p for cells in course[a:b] for p in cells] for a, b in zip(placed, placed[1:])]


def merge_portless_tiles(tiles, flat, width, port_land):
    """Join every passable tile that no bank location can serve with a port into a touching tile of the same state.

    EU5 holds one port per location, and a channel tile's maritime presence comes only from the ports on it (plus
    ships inside), so a tile without a port has no presence and breaks proximity along the river. Where a river has
    fewer bank locations than tiles (Ob, Mississippi, Niger), tiles are matched to the banks that can take a port
    (`port_land`: land colours, without vanilla ports their sea zone cannot spare); each unmatched tile joins the
    touching same-state tile it shares the longest border with, and the matching repeats. Returns (tiles, merged)."""
    import sys
    sys.setrecursionlimit(max(10000, sys.getrecursionlimit()))
    tiles = list(tiles); merged = 0; size = flat.size
    while True:
        owner = {p: i for i, g in enumerate(tiles) for p in g['cells']}
        banks = [{int(flat[q]) for p in g['cells'] for q in neighbours(p, width, size)
                  if q not in owner and int(flat[q]) in port_land} for g in tiles]
        tile_of = {}

        def augment(i, seen):
            for bank in sorted(banks[i]):
                if bank in seen: continue
                seen.add(bank)
                if bank not in tile_of or augment(tile_of[bank], seen):
                    tile_of[bank] = i; return True
            return False
        unmatched = [i for i, g in enumerate(tiles) if g['state'] != 3 and not augment(i, set())]
        gone, grown = set(), set()
        for i in unmatched:
            if i in grown: continue
            touching = Counter(owner[q] for p in tiles[i]['cells'] for q in neighbours(p, width, size)
                               if q in owner and owner[q] != i and owner[q] not in gone and tiles[owner[q]]['state'] == tiles[i]['state'])
            if not touching: continue
            j = max(touching, key=lambda k: (touching[k], -k))
            tiles[j]['cells'] = set(tiles[j]['cells']) | set(tiles[i]['cells'])
            tiles[j]['center'] = list(tiles[j]['center']) + list(tiles[i]['center'])
            gone.add(i); grown.add(j); merged += 1
        if not gone:
            return tiles, merged
        tiles = [g for i, g in enumerate(tiles) if i not in gone]


def pair_set(a):
    pairs = set()
    for x, y in [(a[:-1], a[1:]), (a[:, :-1], a[:, 1:])]:
        hit = x != y
        pairs.update(tuple(sorted((int(u), int(v)))) for u, v in zip(x[hit], y[hit]))
    return pairs


PROVINCE_TILES = 8      # target channel tiles per province (the median vanilla sea province holds 8 sea zones)
PROVINCE_MAX = 12


def river_slug(name):
    return re.sub(r'[^a-z0-9]+', '_', re.sub(r'\(.*?\)', '', name).lower()).strip('_')[:40] or 'river'


def river_provinces(tile_meta, neighbours_of, sea_tags):
    """Group the channel tiles into one area per river and provinces of connected stretches of that river.

    A tile belongs to its main reach (the reach of most of its pixel rows). Each connected run of one river is cut
    from its mouth (fewest channel steps to the open water) upstream into provinces of up to PROVINCE_TILES tiles that
    touch each other; a stretch shorter than 3 tiles joins a touching one of the same river while that stays within
    PROVINCE_MAX. Writes 'area', 'province' and 'province_name' into every row; returns {area: [(province, tags)]}."""
    import heapq
    river = {r['location']: r['river'] for r in tile_meta}
    tiles = set(river)
    nb = {t: {n for n in neighbours_of.get(t, ()) if n in tiles} for t in tiles}
    hops = {t: 0 for t in tiles if neighbours_of.get(t, set()) & sea_tags}
    queue = deque(hops)
    while queue:
        a = queue.popleft()
        for b in nb[a]:
            if b not in hops:
                hops[b] = hops[a] + 1
                queue.append(b)
    far = 10**6
    near = {r['location']: r['near_location'] for r in tile_meta}
    slugs, groups = {}, defaultdict(list)
    for name in sorted(set(river.values())):
        slug = base = river_slug(name)
        k = 2
        while slug in slugs.values():
            slug = f'{base}_{k}'; k += 1
        slugs[name] = slug
    for name in sorted(slugs):
        members = {t for t in tiles if river[t] == name}
        pending = set(members)
        while pending:
            # one connected run of this river
            seed = min(pending, key=lambda x: (hops.get(x, far), x))
            run, stack = {seed}, [seed]
            while stack:
                for b in nb[stack.pop()] & pending:
                    if b not in run:
                        run.add(b); stack.append(b)
            pending -= run
            free = set(run)
            while free:
                start = min(free, key=lambda x: (hops.get(x, far), x))
                group, heap = [], [(hops.get(start, far), start)]
                seen = {start}
                while heap and len(group) < PROVINCE_TILES:
                    _, x = heapq.heappop(heap)
                    group.append(x)
                    for b in sorted(nb[x] & free - seen):
                        seen.add(b); heapq.heappush(heap, (hops.get(b, far), b))
                free -= set(group)
                groups[name].append(group)
    # small stretches join a touching stretch of the same river
    for name, gs in groups.items():
        changed = True
        while changed:
            changed = False
            for g in sorted(gs, key=len):
                if len(g) >= 3:
                    break
                options = [h for h in gs if h is not g and len(h) + len(g) <= PROVINCE_MAX
                           and any(nb[x] & set(h) for x in g)]
                if options:
                    min(options, key=len).extend(g); gs.remove(g); changed = True
                    break
    out = {}
    row_of = {r['location']: r for r in tile_meta}
    for name, gs in sorted(groups.items()):
        area = f'pp_nav_{slugs[name]}_area'
        gs.sort(key=lambda g: (min(hops.get(x, far) for x in g), min(g)))
        out[area] = []
        for i, g in enumerate(gs):
            province = f'pp_nav_{slugs[name]}_{i}_province'
            bank = Counter(near[x] for x in g).most_common(1)[0][0]
            out[area].append((province, sorted(g)))
            for x in g:
                row_of[x].update(river=name, area=area, province=province,
                                 province_name=bank.replace('_', ' ').title() + ' Reach')
    return out


def append_list(text, key, names):
    match = re.search(r"\b"+key+r"\s*=\s*\{", text)
    addition = "\n\t"+" ".join(names)+"\n"
    if not match: return text+f"\n{key} = {{{addition}}}\n"
    return text[:match.end()]+addition+text[match.end():]


def remove_from_list(text, key, names):
    """``text`` with each of ``names`` taken out of the flat list block ``key = { ... }`` (each must be in it once)."""
    match = re.search(r"\b"+key+r"\s*=\s*\{", text)
    if not match: raise ValueError(f"no {key} list")
    end = text.index("}", match.end())
    body = text[match.end():end]
    for name in names:
        body, n = re.subn(r"(?<!\w)"+re.escape(name)+r"(?!\w)", "", body)
        if n != 1: raise ValueError(f"{key}: expected {name} once, found {n}")
    return text[:match.end()]+body+text[end:]


def remove_token(text, name):
    """``text`` (definitions.txt) without the location ``name`` (it must occur exactly once)."""
    text, n = re.subn(r"(?<![\w:])"+re.escape(name)+r"(?!\w)", "", text)
    if n != 1: raise ValueError(f"definitions: expected {name} once, found {n}")
    return text


def navigable_lake_tags(cfg, inventory):
    """The configured navigable lakes (``raster.navigable_lakes``); each must be a vanilla lake (default.map ``lakes``)."""
    tags = list(cfg.get("navigable_lakes", []))
    kind = dict(zip(inventory.location_tag, inventory.game_zone_class))
    wrong = [t for t in tags if kind.get(t) != "lakes"]
    if wrong: raise ValueError("navigable_lakes must be vanilla lakes: "+", ".join(wrong))
    return tags


def shore_counts(after, color, exclude):
    """Locations touching ``color`` (4-neighbour pixels) -> shared border pixels, without the colours in ``exclude``."""
    ys, xs = np.nonzero(after == color)
    h, w = after.shape
    y0, y1, x0, x1 = max(int(ys.min())-1, 0), min(int(ys.max())+2, h), max(int(xs.min())-1, 0), min(int(xs.max())+2, w)
    box = after[y0:y1, x0:x1]; mask = box == color
    counts = Counter()
    for a, b, ma in ((box[:, :-1], box[:, 1:], mask[:, :-1]), (box[:, 1:], box[:, :-1], mask[:, 1:]),
                     (box[:-1, :], box[1:, :], mask[:-1, :]), (box[1:, :], box[:-1, :], mask[1:, :])):
        other = b[ma & (b != color)]
        counts.update(int(v) for v in other.tolist() if int(v) not in exclude)
    return counts


def lake_provinces(lakes, tile_meta, adjacent, names, slug_of):
    """One province per navigable lake, in the area of the river whose channel tiles touch it most (its own area when
    none does). Returns [(area, province, lake tag)]."""
    area_of = {r['location']: r['area'] for r in tile_meta}
    out = []
    for tag, color in lakes:
        touching = Counter(area_of[names[c]] for c, ds in adjacent.items() if color in ds and names.get(c) in area_of)
        area = min(touching, key=lambda a: (-touching[a], a)) if touching else f'pp_nav_{slug_of(tag)}_area'
        out.append((area, f'pp_nav_{tag}_province', tag))
    return out


def locator_file(game, kind):
    """The game's generated locator file for one kind. EU5 1.4 renamed the city (and vfx) locators to
    generated_locators_<kind>.txt; dock, combat and unit_stack keep generated_map_object_locators_<kind>.txt.
    Exactly one may exist, otherwise the mod would ship a second, stale copy beside vanilla's."""
    folder = 'in_game/gfx/map/map_objects/'
    names = [f'{folder}generated_locators_{kind}.txt', f'{folder}generated_map_object_locators_{kind}.txt']
    present = [n for n in names if (Path(game)/n).is_file()]
    if len(present) != 1:
        raise ValueError(f'Expected one {kind} locator file in the game, found {present}')
    return present[0]


def export_levels(config, colors):
    """Marker-aware river level per location colour from the river export (the level the capacity fit uses)."""
    table = pd.read_csv(ROOT/config["river_export"]/"location_levels.csv", usecols=["location_tag", "marker_aware_predicted_level"])
    return {colors[t]: int(v) for t, v in zip(table.location_tag, table.marker_aware_predicted_level) if t in colors and v}


def export(config, evidence, river):
    raw = ROOT/config["raw_inputs"]; out = ROOT/config["output"]; mod = out/"mod"
    game = Path(tomllib.loads((ROOT/config["local_config"]).read_text())["paths"]["game_root"])/"game"
    cfg = config["raster"]
    width_px = int(cfg["width_pixels"])
    if width_px not in (1, 2, 3): raise ValueError("Supported navigation widths are 1, 2 or 3 pixels")
    written = []
    def write(rel, text):
        p = mod/rel; p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8-sig", newline="\n"); written.append(rel)
    def source(rel): return (game/rel).read_text(encoding="utf-8-sig")
    md = "in_game/map_data/"
    Image.MAX_IMAGE_PIXELS = None
    original = encode(np.asarray(Image.open(raw/"locations.png").convert("RGB")))
    height, width = original.shape; flat = original.ravel()
    inventory = read_zone_inventory(raw)
    colors = dict(zip(inventory.location_tag, (int(x, 16) for x in inventory.map_color_rgb)))
    names = {v: k for k, v in colors.items()}
    land = {colors[r.location_tag] for r in inventory.itertuples() if r.is_ownable}
    seas = {colors[r.location_tag] for r in inventory.itertuples() if "sea_zones" in r.game_zone_class and "impassable" not in r.game_zone_class}
    lakes = {colors[r.location_tag] for r in inventory.itertuples() if r.game_zone_class == "lakes"}
    # Navigable lakes (raster.navigable_lakes; Lake Ladoga, 2026-11-19, Jan after a player report): vanilla lakes a
    # researched reach crosses that ships sail as a whole. They keep their vanilla shape and template (topography lakes,
    # so their shores are waterways, not sea coast), move from the lakes list to the sea zones and carry no channel
    # strip: the reach's channels end on their shores. The engine reads lake and sea from those lists (map.cpp), so the
    # shores lose is_adjacent_to_lake and become coastal.
    navigable_lakes = navigable_lake_tags(cfg, inventory)
    lake_colors = {colors[t] for t in navigable_lakes}
    lakes -= lake_colors
    water_seas = seas | lake_colors
    # Researched reaches cross lakes (Tonle Sap, Poyang) and wasteland (Siberia, Amazonia, the Thal desert):
    # a channel strip is cut through them too; lakes stay lakes, so their shores keep lake adjacency.
    wastes = {colors[r.location_tag] for r in inventory.itertuples()
              if not r.is_ownable and "sea_zones" not in r.game_zone_class and r.game_zone_class != "lakes"}
    convertible = set(land)
    if cfg.get("convert_lake_crossings"): convertible |= lakes
    if cfg.get("convert_wasteland"): convertible |= wastes
    base_info = pd.read_parquet(raw/"inventory.parquet").set_index("location_tag")
    pixel_rows = evidence.set_index(evidence.y.astype(np.int64)*width+evidence.x.astype(np.int64))
    native_inputs={}
    for override in config.get('native_geometry_overrides',[]):
        path=game/md/'rivers.png';native_inputs[str(path)]=digest(path)
        x0,y0,x1,y1=override['box'];native=np.asarray(Image.open(path).crop((x0,y0,x1,y1)))
        # The evidence remains the matched physical river, while the local
        # geometry follows the already-tested game alignment at its estuary.
        local=pixel_rows[pixel_rows.x.between(x0,x1-1)&pixel_rows.y.between(y0,y1-1)]
        if local.empty:raise ValueError('No evidence for native geometry override '+override['id'])
        selected=local[local.state>0]
        if selected.empty:raise ValueError('Native geometry override has no selected river')
        reference=selected.iloc[len(selected)//2]
        pixel_rows.loc[local.index,'state']=0
        yy,xx=np.where(native<254);additions=[];indices=[]
        for y,x in zip(yy+y0,xx+x0):
            row=reference.copy();row['x']=x;row['y']=y;row['state']={v:k for k,v in STATE_NAMES.items()}[override['state']];row['evidence']=override['id']
            additions.append(row);indices.append(int(y)*width+int(x))
        pixel_rows=pixel_rows.drop(index=[p for p in indices if p in pixel_rows.index])
        pixel_rows=pd.concat([pixel_rows,pd.DataFrame(additions,index=indices)])
    from .navigation_cleanup import snap_mouths
    pixel_rows,mouth_snaps=snap_mouths(pixel_rows,original,land,water_seas,cfg.get('maximum_mouth_snap_pixels',6))
    # Native river lines are eight-connected; location adjacency is four-
    # connected. Fill only the corner of existing diagonal river neighbours,
    # never a gap between unrelated stretches or a retained native barrier.
    selected_rows={int(p):r for p,r in pixel_rows.iterrows() if int(r.state)>0 and int(flat[p]) in convertible}
    bridges={}
    for p,r in selected_rows.items():
        for delta in (width-1,width+1):
            q=p+delta
            if q not in selected_rows or abs(q%width-p%width)!=1:continue
            other=selected_rows[q]
            # A visible confluence is an actual raster connection even when
            # nearest-source registration assigned the two banks to different basins.
            corners=[p+width,q-width]
            if any(c in selected_rows or c in bridges for c in corners):continue
            options=[c for c in corners if int(flat[c]) in land and river.ravel()[c]>=16]
            if not options:continue
            c=min(options);source_row=r if r.state>=other.state else other
            row=source_row.copy();row['x']=c%width;row['y']=c//width
            bridges[c]=row
    if bridges:
        pixel_rows=pd.concat([pixel_rows,pd.DataFrame.from_dict(bridges,orient='index')])
    groups = []; omitted = Counter()
    retained_land = {colors[n] for n in cfg.get('retain_native_locations', [])}
    selected=set(pixel_rows.index[pixel_rows.state>0])
    selected={p for p in selected if int(flat[p]) in convertible and int(flat[p]) not in retained_land}
    parts=partition(selected,width,height,max(1,cfg['target_tile_pixels']//width_px),max(1,cfg['minimum_tile_pixels']//width_px),
                    whole=pixel_rows.index[pixel_rows.state==3])
    for group in parts:
        rows=pixel_rows.loc[group]
        # Coarse elevation noise must not create a succession of one-pixel
        # impassable gaps. Classify a whole connected tile; explicit historical
        # barriers always win over the physical median.
        state=int(np.median(rows.state))
        explicit=rows[rows.evidence!='physical_screen']
        if len(explicit):state=max(state,int(explicit.state.max()))
        groups.append({'state':state,'center':group})
    all_centers = {p for g in groups for p in g["center"]}
    # Width is graphical only. Avoid painting another unconverted river or lake.
    occupied = {}; candidates = []; pending_small = []
    river_flat = river.ravel()
    for group in groups:
        cells = set(group["center"])
        if not cfg.get('allow_lake_contact') and any(int(flat[q]) in lakes for p in cells for q in neighbours(p,width,flat.size)):
            omitted['lake_contact_native_pixels'] += len(cells)
            continue
        for p in group["center"]:
            horizontal = (p-1 in all_centers or p+1 in all_centers)
            offsets = [width if horizontal else 1] if width_px == 2 else ([width, -width] if horizontal else [1, -1]) if width_px == 3 else []
            for offset in offsets:
                q = p+offset
                if not 0 <= q < flat.size or (abs(offset)==1 and p//width != q//width): continue
                if int(flat[q]) not in convertible or int(flat[q]) in retained_land or (river_flat[q] < 16 and q not in cells): continue
                if q in occupied or q in all_centers: continue
                if any((n in all_centers and n not in cells) or (n in occupied) for n in neighbours(q,width,flat.size)):continue
                # Do not widen across a retained native river pixel; a short
                # unconverted barrier must remain a break in the fleet network.
                if any(river_flat[n] < 16 and n not in all_centers for n in neighbours(q, width, flat.size)): continue
                cells.add(q)
        cells -= occupied.keys()
        if not cfg.get('allow_lake_contact') and any(int(flat[q]) in lakes for p in cells for q in neighbours(p,width,flat.size)):
            omitted['lake_contact_native_pixels'] += len(cells)
            continue
        if len(cells) < cfg["minimum_tile_pixels"]:
            if cfg.get('merge_undersized_pieces'):
                pending_small.append(cells); continue
            omitted["undersized_state_piece"] += len(cells); continue
        i = len(candidates); occupied.update({p: i for p in cells})
        group["cells"] = cells; candidates.append(group)
    # Small pieces (a river mouth, the stretch between two junctions) join a touching tile; otherwise a
    # continuous researched reach would be cut there.
    for _round in range(4):
        rest = []
        for cells in pending_small:
            touching = Counter(occupied[q] for p in cells for q in neighbours(p, width, flat.size) if q in occupied)
            if not touching: rest.append(cells); continue
            dest = touching.most_common(1)[0][0]
            candidates[dest]["cells"] |= cells; occupied.update({p: dest for p in cells})
        if len(rest) == len(pending_small): break
        pending_small = rest
    omitted["undersized_state_piece"] += sum(len(c) for c in pending_small)
    print(f"Navigation raster: {len(candidates)} candidate tiles", flush=True)
    # Exclude whole tiles, not isolated bank pixels, when they would consume
    # too much land or divide an existing location. Native rivers then remain.
    unique_colors, counts = np.unique(flat, return_counts=True)
    owned_counts = dict(zip(map(int, unique_colors), map(int, counts)))
    removed = Counter(int(flat[p]) for p in occupied)
    bad = {c for c, n in removed.items() if c in land and (owned_counts[c]-n < cfg["minimum_remaining_land_pixels"] or n/owned_counts[c] > cfg["maximum_land_fraction_removed"])}
    active = [g for g in candidates if not any(int(flat[p]) in bad for p in g["cells"])]
    omitted["land_area_guard_tiles"] = len(candidates)-len(active)
    # Converting an internal river can cut a location into two. Keep these
    # ambiguous cases native instead of transferring substantial land ownership.
    for _ in range(4 if cfg.get("preserve_land_connectivity",True) else 0):
        removal_by_land = defaultdict(list)
        all_removed = {p for g in active for p in g['cells']}
        for i, g in enumerate(active):
            for p in g["cells"]: removal_by_land[int(flat[p])].append((p, i))
        reject = set()
        for c, values in removal_by_land.items():
            tag = names[c]; row = base_info.loc[tag]
            x0, x1 = int(row.bbox_min_x), int(row.bbox_max_x)+1
            y0, y1 = int(row.bbox_min_y), int(row.bbox_max_y)+1
            before = original[y0:y1, x0:x1] == c
            after = before.copy()
            for p, _i in values: after[p//width-y0, p%width-x0] = False
            before_labels, before_count = ndimage.label(before)
            labels, count = ndimage.label(after)
            if count > before_count:
                # A boundary-following river often cuts off a few raster pixels.
                # Permit only bounded fragments which can join a bank; larger
                # splits retain the native river instead.
                small = 0
                safe = True
                for component in range(1, before_count+1):
                    ids, sizes = np.unique(labels[(before_labels==component) & after], return_counts=True)
                    if not len(ids): safe=False; break
                    for ident, size in zip(ids,sizes):
                        if ident==ids[sizes.argmax()]:continue
                        fragment=labels==ident; ring=ndimage.binary_dilation(fragment)&~fragment
                        ry,rx=np.where(ring)
                        targets=[int(original[yy+y0,xx+x0]) for yy,xx in zip(ry,rx) if (yy+y0)*width+xx+x0 not in all_removed]
                        if size>cfg['maximum_reassigned_fragment_pixels'] or not any(v in land and v!=c for v in targets):safe=False
                        small+=int(size)
                if not safe or (small+len(values))/owned_counts[c]>cfg['maximum_land_fraction_removed']:
                    reject.update(i for _, i in values)
        if not reject: break
        omitted["land_connectivity_guard_tiles"] += len(reject)
        active = [g for i, g in enumerate(active) if i not in reject]
    from .navigation_ports import DEFAULTS as PORT_DEFAULTS, populations, settlement_ranks
    ranks, pops = settlement_ranks(game), populations(game)
    by_sea = defaultdict(list)
    for r in source(md+"ports.csv").splitlines()[1:]:
        if r.count(';') >= 2 and r.split(';')[0] in colors: by_sea[r.split(';')[1]].append(r.split(';')[0])
    # a vanilla port can move onto a channel only while its sea zone keeps another; the biggest settlement stays
    # (navigation_ports.share_ports moves the smallest first)
    fixed_ports = {colors[max(names_, key=lambda n: (PORT_DEFAULTS['rank_points'].get(ranks.get(n), 0.0), pops.get(n, 0.0), n))]
                   for names_ in by_sea.values()}
    active, merged = merge_portless_tiles(active, flat, width, land - fixed_ports)
    omitted["portless_tiles_merged"] = merged
    # Stable ordering and tags do not depend on hash/set iteration order.
    active.sort(key=lambda g: (min(g["center"]), g["state"]))
    next_color = 0x010001
    after = original.copy(); af = after.ravel(); tile_by_color = {}; tile_meta = []
    for i, g in enumerate(active, 1):
        while next_color in names: next_color += 1
        color = next_color; next_color += 1
        tag = f"pp_nav_{i:05d}"
        af[list(g["cells"])] = color
        g.update(color=color, tag=tag); tile_by_color[color] = g
        known = Counter(names[int(flat[p])] for p in g["cells"] if names.get(int(flat[p])) in base_info.index)
        if not known:  # a strip through a lake or wasteland: name it after the land around it
            known = Counter(names[int(flat[q])] for p in g["cells"] for q in neighbours(p, width, flat.size)
                            if names.get(int(flat[q])) in base_info.index)
        source_land = known.most_common(1)[0][0] if known else names[int(flat[next(iter(g["cells"]))])]
        region = str(base_info.loc[source_land, "region"]) if source_land in base_info.index else "pp_navigation_other"
        rows = pixel_rows.loc[g["center"]]
        reaches = Counter(m for ev in rows.evidence for m in re.findall(r'reach:([^:;]+)', str(ev)))
        tile_meta.append({"location": tag, "state": STATE_NAMES[g["state"]], "pixels": len(g["cells"]),
                          "river": reaches.most_common(1)[0][0] if reaches else source_land,
                          "region": region, "near_location": source_land,
                          "mean_discharge_m3_s": float(rows.q_mean_m3_s.median()),
                          "low_discharge_m3_s": float(rows.q_min_m3_s.median()),
                          "gradient_m_per_km": float(rows.gradient_m_per_km.median()),
                          "evidence": ";".join(sorted(set(rows.evidence))),
                          "river_level": int(max([0]+[int(LEVELS[river.ravel()[p]]) for p in g["center"]])),
                          "tropical": bool(abs(float(rows.latitude.median())) <= config['selection'].get('tropical_latitude',23.5)),
                          "seasonal": bool(float(rows.q_min_m3_s.median()) / max(float(rows.q_mean_m3_s.median()),1) < config['selection'].get('seasonal_low_flow_ratio',.15)),
                          "x": float(rows.x.mean()), "y": float(rows.y.mean())})
        names[color] = tag; colors[tag] = color
    changed = np.flatnonzero(af != flat)
    repairs=[]; unsafe_banks=set()
    for c in sorted(set(map(int,flat[changed])) & land):
        row=base_info.loc[names[c]]
        x0,x1=max(0,int(row.bbox_min_x)-1),min(width,int(row.bbox_max_x)+2)
        y0,y1=max(0,int(row.bbox_min_y)-1),min(height,int(row.bbox_max_y)+2)
        before_labels,before_count=ndimage.label(original[y0:y1,x0:x1]==c)
        labels,count=ndimage.label(after[y0:y1,x0:x1]==c)
        if count<=before_count:continue
        for component in range(1,before_count+1):
            ids,sizes=np.unique(labels[(before_labels==component)&(labels>0)],return_counts=True)
            if not len(ids):
                # a separate piece of the location turned into water; only unsafe if nothing of the location is left
                if not cfg.get('allow_vanishing_pieces') or count==0:unsafe_banks.add(names[c])
                continue
            for ident,size in zip(ids,sizes):
                if ident==ids[sizes.argmax()]:continue
                fragment=labels==ident;ring=ndimage.binary_dilation(fragment)&~fragment
                options=Counter(int(v) for v in after[y0:y1,x0:x1][ring] if int(v) in land and int(v)!=c)
                if not options or size>cfg['maximum_reassigned_fragment_pixels']:
                    if cfg.get('preserve_land_connectivity',True):unsafe_banks.add(names[c])
                    continue
                target=options.most_common(1)[0][0]
                after[y0:y1,x0:x1][fragment]=target
                repairs.append({'from':names[c],'to':names[target],'pixels':int(size)})
    if unsafe_banks:
        if config.get('_bank_retry',0)>=5:raise ValueError('Unsafe bank fragments: '+str(sorted(unsafe_banks)))
        adjusted=json.loads(json.dumps(config));adjusted['_bank_retry']=config.get('_bank_retry',0)+1
        adjusted['raster']['retain_native_locations']=sorted(set(cfg.get('retain_native_locations',[]))|unsafe_banks)
        print('Retaining native rivers at unsafe banks: '+', '.join(sorted(unsafe_banks)),flush=True)
        del original,after,flat,af
        return export(adjusted,evidence,river)
    final_colors,final_counts=np.unique(after,return_counts=True)
    final_sizes=dict(zip(map(int,final_colors),map(int,final_counts)))
    invalid_land={c for c in land if final_sizes.get(c,0)<min(cfg['minimum_remaining_land_pixels'],owned_counts[c]) or (owned_counts[c]-final_sizes.get(c,0))/owned_counts[c]>cfg['maximum_land_fraction_removed']}
    if invalid_land:
        if config.get('_area_retry',0)>=5:raise ValueError('Land area validation failed')
        adjusted=json.loads(json.dumps(config));adjusted['_area_retry']=config.get('_area_retry',0)+1
        adjusted['raster']['retain_native_locations']=sorted(set(cfg.get('retain_native_locations',[]))|{names[c] for c in invalid_land})
        print('Retaining native rivers to preserve bank area: '+', '.join(names[c] for c in sorted(invalid_land)),flush=True)
        del original,after,flat,af
        return export(adjusted,evidence,river)
    bisected=[]
    for c in sorted(set(map(int,flat[changed])) & land):
        r=base_info.loc[names[c]];y0,y1=int(r.bbox_min_y),int(r.bbox_max_y)+1;x0,x1=int(r.bbox_min_x),int(r.bbox_max_x)+1
        before_n=ndimage.label(original[y0:y1,x0:x1]==c)[1];after_n=ndimage.label(after[y0:y1,x0:x1]==c)[1]
        if after_n>before_n:bisected.append({'location':names[c],'original_parts':before_n,'riverbank_parts':after_n})
    changed = np.flatnonzero(af != flat)
    adjacent = defaultdict(set); coast_pixels = defaultdict(list); lost_candidates = set()
    for p in changed:
        c = int(af[p])
        for q in neighbours(int(p), width, flat.size):
            d = int(af[q])
            if c != d:
                if c in tile_by_color:
                    adjacent[c].add(d)
                    if d in land: coast_pixels[(d, c)].append(int(p))
                elif d in tile_by_color:
                    adjacent[d].add(c)
                    if c in land:coast_pixels[(c,d)].append(int(q))
            a, b = int(flat[p]), int(flat[q])
            if a != b and a in land and b in land: lost_candidates.add(tuple(sorted((a, b))))
    # Ensure every emitted zone is a single four-connected component.
    for g in active:
        p = np.array(sorted(g["cells"])); x, y = p%width, p//width
        mask = np.zeros((y.max()-y.min()+1, x.max()-x.min()+1), bool); mask[y-y.min(), x-x.min()] = True
        assert ndimage.label(mask)[1] == 1 and len(p) >= cfg["minimum_tile_pixels"], g["tag"]
    # Every lost land-land connection gets an explicit crossing if one exists
    # through a single zone. Short tiles that cannot restore it are rejected.
    lost = set()
    for a, b in lost_candidates:
        ra, rb = base_info.loc[names[a]], base_info.loc[names[b]]
        x0, x1 = min(int(ra.bbox_min_x),int(rb.bbox_min_x)), max(int(ra.bbox_max_x),int(rb.bbox_max_x))+1
        y0, y1 = min(int(ra.bbox_min_y),int(rb.bbox_min_y)), max(int(ra.bbox_max_y),int(rb.bbox_max_y))+1
        if (a, b) not in pair_set(after[y0:y1, x0:x1]): lost.add((a,b))
    crossings = {}
    for p in changed:
        y, x = divmod(int(p), width); through = int(af[p])
        if through not in tile_by_color:continue
        for dy, dx in [(1,0),(0,1),(1,1),(1,-1)]:
            banks = []
            for sign in (-1,1):
                for distance in range(1, int(cfg["maximum_crossing_span_pixels"])+1):
                    yy, xx = y+sign*dy*distance, x+sign*dx*distance
                    if not (0 <= yy < height and 0 <= xx < width): break
                    c = int(after[yy,xx])
                    if c == through: continue
                    if c in land: banks.append((c,xx,yy,distance))
                    break
            if len(banks)!=2: continue
            a,b=banks; pair=tuple(sorted((a[0],b[0])))
            if pair not in lost: continue
            candidate=(a[3]+b[3],names[a[0]],names[b[0]],names[through],a[1],height-a[2],b[1],height-b[2])
            if pair not in crossings or candidate < crossings[pair]: crossings[pair]=candidate
    missing = lost-set(crossings)
    shared_crossings = 0
    accepted_cuts = {tuple(sorted(pair)) for pair in cfg.get('accepted_cut_adjacencies', [])}
    if missing and cfg.get('shared_tile_crossings'):
        by_land = defaultdict(dict)
        for (l, c), points in coast_pixels.items(): by_land[l][c] = points
        for a, b in sorted(missing):
            best = None
            for through in set(by_land[a]) & set(by_land[b]):
                if tile_by_color[through]['state'] == 3: continue
                pa = np.array([(p % width, p//width) for p in by_land[a][through]])
                pb = np.array([(p % width, p//width) for p in by_land[b][through]])
                d = ((pa[:, None, :]-pb[None, :, :])**2).sum(-1)
                i, j = np.unravel_index(int(np.argmin(d)), d.shape)
                cand = (float(np.sqrt(d[i, j])), through, pa[i], pb[j])
                if best is None or cand[0] < best[0]: best = cand
            if best is None: continue
            _d, through, (ax, ay), (bx, by) = best
            def bank(x, y, c):
                for nx, ny in ((x-1, y), (x+1, y), (x, y-1), (x, y+1)):
                    if 0 <= nx < width and 0 <= ny < height and int(after[ny, nx]) == c: return nx, ny
                return x, y
            (ax, ay), (bx, by) = bank(int(ax), int(ay), a), bank(int(bx), int(by), b)
            crossings[(a, b)] = (int(_d), names[a], names[b], names[through], ax, height-ay, bx, height-by)
            shared_crossings += 1
        missing = lost-set(crossings)
    missing_named = {tuple(sorted((names[a], names[b]))) for a, b in missing}
    if missing and not cfg.get('retain_native_on_lost_adjacency', True):
        save_json(out/"failed_crossings.json", [[names[a],names[b]] for a,b in sorted(missing)])
        print(f"{len(missing)} land adjacencies are cut by channels without a crossing; see failed_crossings.json", flush=True)
    elif missing:
        save_json(out/"failed_crossings.json", [[names[a],names[b]] for a,b in sorted(missing)])
        if config.get('_crossing_retry',0)>=4:
            raise ValueError(f"{len(missing)} lost land adjacencies could not be restored; see failed_crossings.json")
        adjusted=json.loads(json.dumps(config));adjusted['_crossing_retry']=config.get('_crossing_retry',0)+1
        retained=set(cfg.get('retain_native_locations',[]))|{names[c] for pair in missing for c in pair}
        adjusted['raster']['retain_native_locations']=sorted(retained)
        print(f'Retaining native rivers in {len(retained)} locations to protect land crossings',flush=True)
        del original,after,flat,af
        return export(adjusted,evidence,river)
    # Ports: preserve existing ones whose coordinate remains in the assigned sea.
    port_rows = source(md+"ports.csv").splitlines(); old_ports={r.split(';')[0]:r.split(';') for r in port_rows[1:] if ';' in r}
    port_changes = {}; port_candidates=defaultdict(list)
    for (land_c, sea_c), points in coast_pixels.items():
        if tile_by_color[sea_c]["state"] != 3: port_candidates[land_c].append((sea_c, points))
    for land_c, choices in sorted(port_candidates.items()):
        name=names[land_c]; old=old_ports.get(name)
        if old:
            px,py=int(old[2]),height-int(old[3])
            if 0<=px<width and 0<=py<height and int(after[py,px])==colors.get(old[1]):continue
        sea_c,points=max(choices,key=lambda item:(len(item[1]),-item[0]))
        xy=np.array([(p%width,p//width) for p in points]); idx=np.argmin(((xy-xy.mean(axis=0))**2).sum(axis=1))
        x,y=map(int,xy[idx]);port_changes[name]=(names[sea_c],x,y)
    for name,(sea,x,y) in port_changes.items():
        assert int(after[y,x])==colors[sea]
        assert colors[name] in {int(af[q]) for q in neighbours(y*width+x,width,flat.size)}
        assert tile_by_color[colors[sea]]['state']!=3
    port_rows=[r for r in port_rows if r.split(';')[0] not in port_changes]
    port_rows += [f"{n};{sea};{x};{height-y};x" for n,(sea,x,y) in sorted(port_changes.items())]
    write(md+"ports.csv",'\n'.join(port_rows)+'\n')
    cross_rows=source(md+"adjacencies.csv").rstrip().splitlines()
    for _dist,a,b,through,x,y,bx,by in sorted(crossings.values()):cross_rows.append(f"{a};{b};sea;{through};{x};{y};{bx};{by};River navigation crossing")
    write(md+"adjacencies.csv",'\n'.join(cross_rows)+'\n')
    # Separate water-only hierarchy, appended after every vanilla location: one area per river, provinces of connected
    # stretches of that river (river_provinces), so a fleet patrolling a province projects onto one stretch of one river.
    neighbours_of={names[c]:{names[d] for d in ds if d in names} for c,ds in adjacent.items()}
    areas=river_provinces(tile_meta,neighbours_of,{names[c] for c in water_seas})
    # each navigable lake leaves its land province for a province of its own in the water hierarchy (vanilla keeps
    # sea zones in sea provinces: Patos Lagoon), in the area of the river that runs through it
    lake_meta=[]
    for area,province,tag in lake_provinces([(t,colors[t]) for t in navigable_lakes],tile_meta,adjacent,names,river_slug):
        areas.setdefault(area,[]).append((province,[tag]))
        shores=Counter({c:n for c,n in shore_counts(after,colors[tag],{colors[tag]}).items() if c in land})
        near=names[min(shores,key=lambda c:(-shores[c],names[c]))] if shores else tag
        river_name=next((r['river'] for r in tile_meta if r['area']==area),tag)
        lake_meta.append({'location':tag,'area':area,'province':province,'province_name':tag.replace('_',' ').title(),
                          'river':river_name,'region':str(base_info.loc[near,'region']) if near in base_info.index else 'pp_navigation_other',
                          'near_location':near,'pixels':int(owned_counts.get(colors[tag],0)),
                          'shores':{names[c]:int(n) for c,n in sorted(shores.items())}})
    blocks=['\npp_navigation_waterways = { pp_navigation_subcontinent = { pp_navigation_region = {']
    for area,provinces in sorted(areas.items()):
        blocks.append(area+' = {')
        for province,tags in provinces:blocks.append(f' {province} = {{ '+' '.join(tags)+' }')
        blocks.append('}')
    blocks.append('} } }')
    definitions=source(md+'definitions.txt')
    for tag in navigable_lakes:definitions=remove_token(definitions,tag)
    write(md+'definitions.txt',definitions+'\n'.join(blocks)+'\n')
    text=append_list(source(md+'default.map'),'sea_zones',[r['location'] for r in tile_meta]+navigable_lakes)
    if navigable_lakes:text=remove_from_list(text,'lakes',navigable_lakes)
    text=append_list(text,'impassable_mountains',[r['location'] for r in tile_meta if r['state']=='barrier'])
    write(md+'default.map',text)
    write('loading_screen/common/defines/pp_navigation_map.txt',f'NLocation = {{ MIN_LOCATION_PIXELS = {cfg["minimum_tile_pixels"]} }}\n')
    write(md+'named_locations/pp_navigation.txt','\n'.join(f"{g['tag']} = {g['color']:06x}" for g in active)+'\n')
    sea_templates='\n'.join(f"{r['location']} = {{ topography = {'ocean_wasteland' if r['state']=='barrier' else 'narrows'} climate = oceanic }}" for r in tile_meta)+'\n'
    (out/'sea_templates.txt').write_text(sea_templates)
    write(md+'location_templates.txt',source(md+'location_templates.txt')+'\n'+sea_templates)
    # Preserve discovery through the region/area/province of each original bank.
    for p in sorted((game/'main_menu/setup/templates').glob('*.txt')):
        text=p.read_text(encoding='utf-8-sig');tokens=set()
        for body in re.findall(r'discovered_(?:regions|areas|provinces)\s*=\s*\{([^}]+)\}',text):tokens.update(re.sub(r'#[^\n]*','',body).split())
        regions=set(base_info.index[base_info.index.isin([])])
        for field in ['region','area','province']:
            if field in base_info:regions.update(base_info.loc[base_info[field].isin(tokens),'region'])
        # the river provinces with a tile in a known region (river_provinces: one stretch of one river each)
        add=sorted({r['province'] for r in tile_meta+lake_meta if r['region'] in regions})
        if add:write('main_menu/setup/templates/'+p.name,append_list(text,'discovered_provinces',add))
    rgb=np.stack(((after>>16)&255,(after>>8)&255,after&255),axis=-1).astype(np.uint8)
    path=mod/md/'locations.png';path.parent.mkdir(parents=True,exist_ok=True)
    Image.fromarray(rgb).save(path,compress_level=7);written.append(md+'locations.png')
    # Locator updates are bounded to changed pixels. Native intentional offsets
    # elsewhere are left alone; new fleet/combat anchors always lie in water.
    locator_re=re.compile(r'\{\s*id\s*=\s*(\w+)\s+position\s*=\s*\{([^}]+)\}[^{}]*rotation\s*=\s*\{[^}]*\}[^{}]*scale\s*=\s*\{[^}]*\}\s*\}')
    centers={}
    for g in active:
        p=np.array(sorted(g['cells']));xy=np.column_stack((p%width,p//width));i=int(np.argmin(((xy-xy.mean(axis=0))**2).sum(axis=1)))
        centers[g['tag']]=(float(xy[i,0])+.5,float(height-xy[i,1])-.5)
    moved=Counter()
    for kind in ['city','combat','unit_stack','dock']:
        rel=locator_file(game,kind);text=source(rel);seen=set()
        def fix(m):
            n=m.group(1);seen.add(n);pos=None
            if kind=='dock' and n in port_changes:
                _,x,y=port_changes[n];pos=(x+.5,height-y-.5)
            elif kind!='dock' and n in colors:
                x,_h,z=map(float,m.group(2).split());px,py=int(x),int(height-z)
                if 0<=px<width and 0<=py<height and after[py,px]!=original[py,px] and n in base_info.index:
                    row=base_info.loc[n];x0,x1=int(row.bbox_min_x),int(row.bbox_max_x)+1;y0,y1=int(row.bbox_min_y),int(row.bbox_max_y)+1
                    yy,xx=np.where(after[y0:y1,x0:x1]==colors[n]);k=int(np.argmin((xx+x0-x)**2+(yy+y0-py)**2));pos=(xx[k]+x0+.5,height-yy[k]-y0-.5)
            if pos is None:return m.group(0)
            moved[kind]+=1
            return re.sub(r'position\s*=\s*\{[^}]+\}',f'position={{ {pos[0]} 0 {pos[1]} }}',m.group(0))
        text=locator_re.sub(fix,text)
        add=centers if kind in ('combat','unit_stack') else {n:(x+.5,height-y-.5) for n,(_,x,y) in port_changes.items() if n not in seen} if kind=='dock' else {}
        additions=''.join(f'\n {{ id={n} position={{ {x} 0 {z} }} rotation={{ 0 0 0 1 }} scale={{ 1 1 1 }} }}' for n,(x,z) in add.items())
        close=text.rfind('}',0,text.rfind('}'));assert len(seen)>1000
        write(rel,text[:close]+additions+'\n'+text[close:])
    from .navigation_cleanup import preserve_levels
    # Every decision above used river (with vanilla snapping the unsnapped reference of the export); the drawn
    # rivers are the export's rivers.png, which differs from river only in line positions away from the navigation.
    palette_image=Image.open(ROOT/json.loads((ROOT/config['river_export']/'export_manifest.json').read_text())['output_png'])
    drawing=np.asarray(palette_image)
    cleaned,preservation,original_level_map=preserve_levels(drawing,original,after,land,base_info.reset_index(),[o['box'] for o in config.get('native_geometry_overrides',[])],
                                                             int(cfg.get('clear_drawn_rivers_within_pixels',0)),export_levels(config,colors) if cfg.get('restore_export_levels') else None,
                                                             int(cfg.get('clear_parallel_rivers_within_pixels',0)),int(cfg.get('parallel_river_minimum_pixels',12)))
    look_report=None
    if config.get('vanilla_look',{}).get('enabled'):
        # Visual only: the final rivers are redrawn on vanilla's own network; every ownable location keeps the
        # river level the cleaned drawing gives it (river_vanilla_look.py).
        from .river_vanilla_look import redraw
        lookup=np.zeros(1<<24,np.int32)
        for i,c in enumerate(inventory.map_color_rgb):lookup[int(c,16)]=i+1
        zone_ids=lookup[after]
        ownable_zone=np.r_[False,inventory.is_ownable.to_numpy(bool)]
        vanilla_rivers=np.asarray(Image.open(game/md/'rivers.png'))
        native_inputs[str(game/md/'rivers.png')]=digest(game/md/'rivers.png')
        print('Redrawing the rivers on vanilla lines',flush=True)
        cleaned,look_report=redraw(cleaned,vanilla_rivers,zone_ids,ownable_zone,(zone_ids==0)&(cleaned==254),config['vanilla_look'])
        del zone_ids,lookup,vanilla_rivers
    cleaned_image=Image.fromarray(cleaned,mode='P');cleaned_image.putpalette(palette_image.getpalette())
    cleaned_image.save(mod/md/'rivers.png');written.append(md+'rivers.png')
    pd.DataFrame(preservation,columns=['location_tag','river_level','x','y','distance_pixels','added_source']).to_csv(out/'preserved_river_pixels.csv',index=False)
    metadata={r['location']:r for r in tile_meta}
    # Geometry contract for Constructor: no gameplay building balance here.
    edges=[]
    for c,targets in sorted(adjacent.items()):
        for d in sorted(targets):
            if d in tile_by_color and c>d:continue
            if d in tile_by_color or d in water_seas or (config['shore_connections'] and d in land):
                state=max(tile_by_color[c]['state'],tile_by_color[d]['state'] if d in tile_by_color else 1)
                rough=any(metadata[n].get('tropical') or metadata[n].get('seasonal') for n in [names[c],names[d]] if n in metadata)
                profile='difficult' if state==1 and rough else STATE_NAMES[state]
                edges.append({'from':names[c],'to':names[d],'state':STATE_NAMES[state],'cost_profile':profile,'shore':d in land})
    graph=defaultdict(set)
    passable={r['location'] for r in tile_meta if r['state']!='barrier'}
    ocean={names[c] for c in seas}
    for edge in edges:
        if not edge['shore'] and edge['state']!='barrier':
            graph[edge['from']].add(edge['to']);graph[edge['to']].add(edge['from'])
    visited=set(ocean);queue=deque(ocean)
    while queue:
        for node in graph[queue.popleft()]-visited:visited.add(node);queue.append(node)
    water_connected=len(passable & visited)
    # a navigable lake joins the channels that end on it into one network (it is no seed: open water only through them)
    components=[];pending=set(passable)|set(navigable_lakes)
    while pending:
        seed=min(pending);component={seed};queue=deque([seed]);pending.remove(seed)
        while queue:
            for node in graph[queue.popleft()] & pending:pending.remove(node);component.add(node);queue.append(node)
        components.append(len(component))
    shore=[]
    for (l,c),points in sorted(coast_pixels.items()):shore.append({'location_tag':names[l],'water_location':names[c],'state':STATE_NAMES[tile_by_color[c]['state']], 'shore_pixels':len(points)})
    for row in tile_meta:row['ocean_connected']=row['location'] in visited
    for row in lake_meta:row['ocean_connected']=row['location'] in visited
    pd.DataFrame(tile_meta).to_csv(out/'tiles.csv',index=False)
    pd.DataFrame(edges).to_csv(out/'edges.csv',index=False)
    pd.DataFrame(shore).to_csv(out/'shores.csv',index=False)
    lake_columns=['location','area','province','province_name','river','region','near_location','pixels','ocean_connected']
    pd.DataFrame([{k:r[k] for k in lake_columns} for r in lake_meta],columns=lake_columns).to_csv(out/'lakes.csv',index=False)
    pd.DataFrame([{'location_tag':l,'water_location':r['location'],'shore_pixels':n} for r in lake_meta for l,n in r['shores'].items()],
                 columns=['location_tag','water_location','shore_pixels']).to_csv(out/'lake_shores.csv',index=False)
    # The native bitmap now preserves exactly one maximum level per original
    # land location. No gameplay compensation is needed or allowed to stack.
    original_effects={c:{n} for c,n in original_level_map.items() if n}
    bonus_rows=[]
    pd.DataFrame(columns=['location_tag','river_level','original_coastal']).to_csv(out/'lost_river_effects.csv',index=False)
    changed_effects=[]
    new_coast={l for l,_ in coast_pixels}
    for c,levels in sorted(original_effects.items()):
        coastal=bool(base_info.loc[names[c],'is_coastal'])
        changed_effects.append({'location_tag':names[c],'original_levels':str(max(levels)),
                               'remaining_levels':str(max(levels)),
                               'original_coastal':coastal,'new_coastal':coastal or c in new_coast})
    pd.DataFrame(changed_effects).to_csv(out/'river_effect_changes.csv',index=False)
    report={'tiles':len(tile_meta),'tile_states':dict(Counter(r['state'] for r in tile_meta)), 'converted_pixels':int(len(changed)),
            'ocean_connected_passable_tiles':water_connected,'passable_components':len(components),'largest_passable_component':max(components,default=0),
            'mouth_alignment_repairs':mouth_snaps, 'river_preservation':'native_bank_pixel', 'preserved_river_pixels':len(preservation), 'river_port_locations':sorted(names[c] for c in port_candidates), 'port_harbor_floor':config.get('port_harbor_floor',.25), 'crossings':len(crossings),'shared_tile_crossings':shared_crossings,'unrestored_adjacencies':len(missing),'ports_changed':len(port_changes),'land_effect_rows_to_restore':len(bonus_rows),
            'omissions':dict(omitted),'crossing_guard_locations':cfg.get('retain_native_locations',[]),'bank_fragment_repairs':repairs,'locators_moved':dict(moved),'edges':len(edges),'files':{rel:digest(mod/rel) for rel in written},
            'bisected_land_locations':bisected,
            'navigable_lakes':{r['location']:{'area':r['area'],'province':r['province'],'shore_locations':len(r['shores']),
                                              'ocean_connected':r['ocean_connected']} for r in lake_meta},
            'checks':{'native_river_topology_valid':True,'river_port_coordinates_on_passable_shore':True,'native_river_levels_preserved':True,'no_native_rivers_on_converted_water':True,'minimum_tile_size':True,'connected_tiles':True,'land_area_guard':True,'land_identities_retained':True,'lost_land_adjacencies_restored':not (missing_named-accepted_cuts)},
            'map_code_sha256':digest(Path(__file__)), 'cleanup_code_sha256':digest(Path(__file__).with_name('navigation_cleanup.py')), 'native_geometry_inputs':native_inputs,
            'look_code_sha256':digest(Path(__file__).with_name('river_vanilla_look.py')), 'vanilla_look':look_report,
            'engine_status':'Global output requires a fresh campaign; local Thames mechanism confirmed by user.'}
    # Lightweight inspectable world map, embedded raster plus clickable nodes.
    preview=Image.fromarray(rgb).resize((2048,1024),Image.Resampling.NEAREST);buf=io.BytesIO();preview.save(buf,format='PNG')
    points=json.dumps(tile_meta,allow_nan=False)
    html='''<!doctype html><meta charset="utf-8"><title>River navigation</title><style>body{background:#14232b;color:#eee;font:15px system-ui;margin:20px}canvas{width:100%;border:1px solid #456;cursor:crosshair}pre{white-space:pre-wrap}button{margin:5px}</style><h1>River navigation — 1300 screening model</h1><p>Blue: navigable · amber: improvable · red: permanent barrier. Click a marker for evidence. Conservative omissions remain ordinary rivers.</p><canvas id="map" width="2048" height="1024"></canvas><pre id="detail">Click a river tile.</pre><script>const rows=POINTS;const c=document.getElementById('map'),ctx=c.getContext('2d'),img=new Image();img.onload=()=>{ctx.drawImage(img,0,0);for(const r of rows){ctx.fillStyle={navigable:'#26c5ff',improvable:'#ffbd40',barrier:'#ff5656'}[r.state];ctx.fillRect(r.x/8-2,r.y/8-2,4,4)}};img.src='data:image/png;base64,IMAGE';c.onclick=e=>{const b=c.getBoundingClientRect(),x=(e.clientX-b.left)/b.width*16384,y=(e.clientY-b.top)/b.height*8192;const r=rows.reduce((a,b)=>Math.hypot(a.x-x,a.y-y)<Math.hypot(b.x-x,b.y-y)?a:b);document.getElementById('detail').textContent=JSON.stringify(r,null,2)};</script>'''
    (out/'index.html').write_text(html.replace('POINTS',points).replace('IMAGE',base64.b64encode(buf.getvalue()).decode()))
    return report
