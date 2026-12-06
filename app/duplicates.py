"""Group visually similar JPEGs and suggest which copy to drop."""

from __future__ import annotations

import os
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

JPEG_EXTS = {".jpg", ".jpeg"}
MAX_FILES = 6000


def _dhash(im: Image.Image) -> int:
    """64-bit difference hash. Same scene stays close across compression and size."""
    small = im.convert("L").resize((9, 8), Image.Resampling.BOX)
    px = list(small.getdata())
    bits = 0
    for y in range(8):
        row = y * 9
        for x in range(8):
            bits = (bits << 1) | (1 if px[row + x] > px[row + x + 1] else 0)
    return bits


def _thumb(im: Image.Image) -> tuple[int, ...]:
    """Tiny RGB preview so different photos with a similar edge pattern stay apart."""
    small = im.convert("RGB").resize((16, 16), Image.Resampling.BOX)
    flat: list[int] = []
    for r, g, b in small.getdata():
        flat.extend((r, g, b))
    return tuple(flat)


def _thumb_distance(a: tuple[int, ...], b: tuple[int, ...]) -> float:
    acc = 0
    for x, y in zip(a, b):
        acc += abs(x - y)
    return acc / len(a)


def _sharpness(im: Image.Image) -> float:
    """Mean edge strength on a small preview. Higher means more detail."""
    g = im.convert("L")
    g.thumbnail((128, 128), Image.Resampling.BOX)
    w, h = g.size
    if w < 4 or h < 4:
        return 0.0
    px = list(g.getdata())
    acc = 0
    n = 0
    for y in range(h - 1):
        row = y * w
        nxt = row + w
        for x in range(w - 1):
            acc += abs(px[row + x] - px[row + x + 1])
            acc += abs(px[row + x] - px[nxt + x])
            n += 2
    return acc / max(1, n)


def _iter_jpegs(folder: Path, root: Path, recursive: bool):
    def accept(path: Path):
        if path.name.startswith("."):
            return False
        if path.suffix.lower() not in JPEG_EXTS:
            return False
        try:
            if not path.is_file():
                return False
            path.resolve().relative_to(root)
        except (OSError, ValueError):
            return False
        return True

    if not recursive:
        try:
            children = list(folder.iterdir())
        except OSError:
            return
        for path in children:
            if accept(path):
                yield path
        return

    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        dirnames[:] = [name for name in dirnames if not name.startswith(".")]
        base = Path(dirpath)
        for name in filenames:
            path = base / name
            if accept(path):
                yield path


def _annotate(files: list[dict]) -> None:
    best = max(files, key=lambda f: (f["pixels"], f["sharpness"], f["bpp"], f["size"]))
    others = [f for f in files if f is not best]
    for item in files:
        if item is best:
            bits = []
            if any(o["pixels"] < item["pixels"] * 0.85 for o in others):
                bits.append("höchste Auflösung")
            if any(o["sharpness"] + 1.5 < item["sharpness"] for o in others):
                bits.append("am schärfsten")
            if any(o["bpp"] < item["bpp"] * 0.75 for o in others):
                bits.append("weniger komprimiert")
            if not bits and any(o["size"] < item["size"] for o in others):
                bits.append("grössere Datei")
            item["suggest_delete"] = False
            item["reason"] = "Vorschlag: behalten" + (" — " + ", ".join(bits) if bits else "")
            continue
        bits = []
        if item["pixels"] < best["pixels"] * 0.85:
            bits.append(
                f"nur {item['width']}×{item['height']} statt {best['width']}×{best['height']}"
            )
        if item["sharpness"] + 1.5 < best["sharpness"]:
            bits.append("unschärfer")
        if item["bpp"] < best["bpp"] * 0.75:
            bits.append("stärker komprimiert")
        if not bits and item["size"] < best["size"]:
            bits.append("kleinere Datei bei gleichem Motiv")
        if not bits:
            bits.append("geringfügig schwächer")
        item["suggest_delete"] = True
        item["reason"] = "Vorschlag löschen: " + ", ".join(bits)


def _cluster(items: list[dict], threshold: int) -> list[list[dict]]:
    color_limit = 12 + threshold * 1.6
    n = len(items)
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i in range(n):
        hi = items[i]["hash"]
        ai = items[i]["aspect"]
        for j in range(i + 1, n):
            if abs(ai - items[j]["aspect"]) > 0.12:
                continue
            if (hi ^ items[j]["hash"]).bit_count() > threshold:
                continue
            if _thumb_distance(items[i]["thumb"], items[j]["thumb"]) > color_limit:
                continue
            union(i, j)

    groups: dict[int, list[dict]] = {}
    for i, item in enumerate(items):
        groups.setdefault(find(i), []).append(item)
    return [g for g in groups.values() if len(g) >= 2]


def find_duplicates(
    folder: Path,
    root: Path,
    *,
    recursive: bool = True,
    threshold: int = 10,
) -> dict:
    threshold = max(0, min(24, int(threshold)))
    items: list[dict] = []
    errors: list[dict] = []
    scanned = 0

    for path in _iter_jpegs(folder, root, recursive):
        scanned += 1
        if scanned > MAX_FILES:
            return {
                "ok": False,
                "error": f"Mehr als {MAX_FILES} Fotos. Bitte einen kleineren Ordner wählen.",
                "scanned": scanned,
            }
        try:
            size = path.stat().st_size
            with Image.open(path) as im:
                im = ImageOps.exif_transpose(im)
                width, height = im.size
                if width < 8 or height < 8:
                    continue
                digest = _dhash(im)
                thumb = _thumb(im)
                sharp = _sharpness(im)
        except (UnidentifiedImageError, OSError, ValueError) as exc:
            errors.append({"path": path.name, "error": str(exc)})
            continue
        pixels = width * height
        rel = path.resolve().relative_to(root).as_posix()
        items.append(
            {
                "path": rel,
                "name": path.name,
                "width": width,
                "height": height,
                "pixels": pixels,
                "size": size,
                "sharpness": round(sharp, 2),
                "bpp": round(size / pixels, 3),
                "aspect": width / height,
                "hash": digest,
                "thumb": thumb,
            }
        )

    raw_groups = _cluster(items, threshold)
    groups = []
    for index, group in enumerate(raw_groups, start=1):
        _annotate(group)
        max_dist = 0
        for a in range(len(group)):
            for b in range(a + 1, len(group)):
                max_dist = max(max_dist, (group[a]["hash"] ^ group[b]["hash"]).bit_count())
        group.sort(key=lambda f: (f["suggest_delete"], -f["pixels"], -f["sharpness"]))
        files = []
        for item in group:
            files.append(
                {
                    "path": item["path"],
                    "name": item["name"],
                    "width": item["width"],
                    "height": item["height"],
                    "size": item["size"],
                    "sharpness": item["sharpness"],
                    "bpp": item["bpp"],
                    "suggest_delete": item["suggest_delete"],
                    "reason": item["reason"],
                }
            )
        pixel_spread = max(f["pixels"] for f in group) / max(1, min(f["pixels"] for f in group))
        groups.append(
            {
                "id": index,
                "count": len(files),
                "distance": max_dist,
                "spread": round(pixel_spread, 2),
                "files": files,
            }
        )

    groups.sort(key=lambda g: (-g["spread"], -g["count"], g["distance"]))
    for index, group in enumerate(groups, start=1):
        group["id"] = index

    return {
        "ok": True,
        "scanned": scanned,
        "groups": len(groups),
        "threshold": threshold,
        "sets": groups,
        "errors": errors[:20],
        "error_count": len(errors),
    }
