"""Foto-exif — EXIF-Datums-Editor für Immich (Unraid Docker)."""

from __future__ import annotations

import os
import re
import shutil
import string
import zipfile
from datetime import datetime
from io import BytesIO
from pathlib import Path

from flask import Flask, abort, jsonify, render_template, request, send_file
from PIL import Image, ImageOps

from app.duplicates import find_duplicates
from app.exif_utils import DEFAULT_SCAN_TAG, patch_exif_dates, read_exif_meta, rotate_jpeg
from app.image_edit import (
    apply_image_adjustments,
    estimate_adjusted_size,
    parse_regions,
    parse_scan_quad,
    render_adjusted_jpeg,
)

JPEG_EXTS = {".jpg", ".jpeg"}
PHOTOS_ROOT = Path(os.environ.get("PHOTOS_ROOT", "/photos")).resolve()
EXPORT_ROOT = Path(os.environ.get("EXPORT_ROOT", "/export")).resolve()
PORT = int(os.environ.get("PORT", "8791"))
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", str(250 * 1024 * 1024)))

ROOTS = {
    "photos": PHOTOS_ROOT,
    "export": EXPORT_ROOT,
}


def unique_dest(dest_dir: Path, name: str) -> Path:
    dest = dest_dir / name
    if not dest.exists():
        return dest
    stem = Path(name).stem
    suffix = Path(name).suffix
    n = 1
    while True:
        candidate = dest_dir / f"{stem}_{n}{suffix}"
        if not candidate.exists():
            return candidate
        n += 1


def create_app() -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
    EXPORT_ROOT.mkdir(parents=True, exist_ok=True)

    def root_of(name: str | None) -> Path:
        key = (name or "photos").strip().lower()
        if key not in ROOTS:
            abort(400, "Ungueltiger Root")
        return ROOTS[key]

    def safe_path(rel: str, root_name: str = "photos") -> Path:
        root = root_of(root_name)
        rel = (rel or "").replace("\\", "/").lstrip("/")
        if ".." in rel.split("/"):
            abort(400, "Ungueltiger Pfad")
        target = (root / rel).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            abort(400, f"Pfad ausserhalb von /{root_name}")
        return target

    def list_windows_drives() -> list[str]:
        if os.name != "nt":
            return []
        found = []
        for letter in string.ascii_uppercase:
            root = Path(f"{letter}:/")
            if root.exists():
                found.append(letter)
        return found

    def safe_disk_path(raw: str) -> Path:
        """Absolute path on a local Windows drive, e.g. C:/Fotos/2024."""
        if os.name != "nt":
            abort(400, "Laufwerke wie C:\\ sind nur sichtbar, wenn die App auf Windows läuft")
        text = (raw or "").strip().replace("\\", "/").rstrip("/")
        if len(text) < 2 or text[1] != ":":
            abort(400, "Pfad muss mit einem Laufwerk beginnen, z.B. C:/Fotos")
        drive = text[0].upper()
        rest = text[2:].lstrip("/")
        if any(part == ".." for part in rest.split("/")):
            abort(400, "Ungueltiger Pfad")
        base = Path(f"{drive}:/")
        if not base.exists():
            abort(400, f"Laufwerk {drive}: nicht gefunden")
        target = (base / rest).resolve() if rest else base.resolve()
        try:
            target.relative_to(base.resolve())
        except ValueError:
            abort(400, "Pfad ausserhalb des Laufwerks")
        return target

    def disk_display_path(drive_root: Path, rel: str) -> str:
        drive = drive_root.drive  # C:
        rel = (rel or "").replace("\\", "/").lstrip("/")
        return f"{drive}/{rel}" if rel else drive

    def rel_of(path: Path, root_name: str = "photos") -> str:
        root = root_of(root_name)
        return path.resolve().relative_to(root).as_posix()

    @app.get("/health")
    def health():
        return {
            "ok": True,
            "photos": str(PHOTOS_ROOT),
            "photos_exists": PHOTOS_ROOT.is_dir(),
            "export": str(EXPORT_ROOT),
            "export_exists": EXPORT_ROOT.is_dir(),
        }

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/local-helper.zip")
    def local_helper_zip():
        base = Path(__file__).resolve().parents[1]
        bridge = base / "local_bridge.py"
        duplicates = Path(__file__).resolve().parent / "duplicates.py"
        if not bridge.is_file() or not duplicates.is_file():
            abort(404)
        bat = (
            "@echo off\r\n"
            "cd /d \"%~dp0\"\r\n"
            "title Foto-exif lokal\r\n"
            "echo Foto-exif liest die Fotos auf diesem PC. Die Web-App bleibt auf dem Server.\r\n"
            "echo Dieses Fenster offen lassen. Beenden mit Strg+C.\r\n"
            "echo.\r\n"
            "where py >nul 2>&1\r\n"
            "if errorlevel 1 (\r\n"
            "  echo Python 3 fehlt. Installer: https://www.python.org/downloads/\r\n"
            "  echo Beim Setup \"Add python.exe to PATH\" aktivieren.\r\n"
            "  pause\r\n"
            "  exit /b 1\r\n"
            ")\r\n"
            "py -3 -c \"import PIL\" >nul 2>&1\r\n"
            "if errorlevel 1 (\r\n"
            "  echo Installiere Pillow ...\r\n"
            "  py -3 -m pip install --disable-pip-version-check Pillow\r\n"
            "  if errorlevel 1 (\r\n"
            "    echo Pillow konnte nicht installiert werden.\r\n"
            "    pause\r\n"
            "    exit /b 1\r\n"
            "  )\r\n"
            ")\r\n"
            "py -3 local_bridge.py\r\n"
            "echo.\r\n"
            "pause\r\n"
        )
        buf = BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.write(bridge, "foto-exif-lokal/local_bridge.py")
            archive.write(duplicates, "foto-exif-lokal/duplicates.py")
            archive.writestr("foto-exif-lokal/start.bat", bat)
        buf.seek(0)
        return send_file(
            buf,
            as_attachment=True,
            download_name="foto-exif-lokal.zip",
            mimetype="application/zip",
        )

    @app.get("/api/browse")
    def browse():
        root_name = request.args.get("root", "photos")
        rel = request.args.get("path", "")
        if root_name == "disk" and not (rel or "").strip():
            drives = list_windows_drives()
            return jsonify(
                {
                    "root": "disk",
                    "path": "",
                    "dirs": [{"name": f"{letter}:\\", "path": f"{letter}:"} for letter in drives],
                    "files": [],
                    "windows": os.name == "nt",
                    "hint": ""
                    if drives
                    else "Kein Laufwerk sichtbar. C:\\ gibt es nur, wenn diese App auf dem Windows-PC läuft.",
                }
            )
        if root_name == "disk":
            folder = safe_disk_path(rel)
        else:
            folder = safe_path(rel, root_name)
        if not folder.exists():
            abort(404, "Ordner nicht gefunden")
        if not folder.is_dir():
            abort(400, "Kein Ordner")

        dirs = []
        files = []
        try:
            entries = sorted(folder.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except PermissionError:
            abort(403, "Kein Zugriff")

        for entry in entries:
            if entry.name.startswith("."):
                continue
            try:
                if not entry.is_dir():
                    is_dir = False
                else:
                    is_dir = True
            except OSError:
                continue
            if is_dir:
                try:
                    if root_name == "disk":
                        anchor = Path(folder.anchor).resolve()
                        child = disk_display_path(
                            anchor,
                            entry.resolve().relative_to(anchor).as_posix(),
                        )
                    else:
                        child = rel_of(entry, root_name)
                except (OSError, ValueError):
                    continue
                dirs.append({"name": entry.name, "path": child})
            elif entry.is_file() and entry.suffix.lower() in JPEG_EXTS and root_name != "disk":
                meta = read_exif_meta(entry)
                files.append(
                    {
                        "name": entry.name,
                        "path": rel_of(entry, root_name),
                        "size": entry.stat().st_size,
                        "original": meta.get("original"),
                        "digitized": meta.get("digitized"),
                        "modify": meta.get("modify"),
                        "description": meta.get("description"),
                        "tags": meta.get("tags") or [],
                    }
                )

        crumbs = []
        if rel:
            acc = []
            for part in Path(rel).parts:
                acc.append(part)
                crumbs.append({"name": part, "path": "/".join(acc)})

        return jsonify(
            {
                "root": root_name,
                "rootPath": str(root_of(root_name)),
                "path": rel,
                "crumbs": crumbs,
                "dirs": dirs,
                "files": files,
            }
        )

    @app.get("/api/thumb")
    def thumb():
        root_name = request.args.get("root", "photos")
        if root_name == "disk":
            path = safe_disk_path(request.args.get("path", ""))
        else:
            path = safe_path(request.args.get("path", ""), root_name)
        if not path.is_file():
            abort(404)
        try:
            with Image.open(path) as im:
                im = im.convert("RGB")
                im.thumbnail((240, 240), Image.Resampling.LANCZOS)
                buf = BytesIO()
                im.save(buf, format="JPEG", quality=82)
                buf.seek(0)
                return send_file(buf, mimetype="image/jpeg")
        except Exception:
            abort(500)

    @app.get("/api/preview")
    def preview():
        root_name = request.args.get("root", "photos")
        path = safe_path(request.args.get("path", ""), root_name)
        if not path.is_file():
            abort(404)
        return send_file(path)

    @app.get("/api/adjust-preview")
    def adjust_preview():
        root_name = request.args.get("root", "photos")
        path = safe_path(request.args.get("path", ""), root_name)
        if not path.is_file() or path.suffix.lower() not in JPEG_EXTS:
            abort(404)
        try:
            regions = parse_regions(request.args.get("regions", ""))
            scan_quad = parse_scan_quad(request.args.get("scan_quad", ""))
            data = render_adjusted_jpeg(
                path,
                brightness=float(request.args.get("brightness", 1)),
                contrast=float(request.args.get("contrast", 1)),
                saturation=float(request.args.get("saturation", 1)),
                shadows=float(request.args.get("shadows", 0)),
                highlights=float(request.args.get("highlights", 0)),
                denoise=float(request.args.get("denoise", 0)),
                sharpen=float(request.args.get("sharpen", 0)),
                regions=regions,
                pixel_strength=float(request.args.get("pixel_strength", 0.045)),
                scan_quad=scan_quad,
                quality=88,
                max_side=1600,
            )
            return send_file(BytesIO(data), mimetype="image/jpeg")
        except Exception:
            abort(500)

    @app.get("/api/adjust-size")
    def adjust_size():
        root_name = request.args.get("root", "photos")
        rel = request.args.get("path", "")
        path = safe_path(rel, root_name)
        if not path.is_file() or path.suffix.lower() not in JPEG_EXTS:
            abort(404)
        try:
            brightness = float(request.args.get("brightness", 1))
            contrast = float(request.args.get("contrast", 1))
            saturation = float(request.args.get("saturation", 1))
            shadows = float(request.args.get("shadows", 0))
            highlights = float(request.args.get("highlights", 0))
            denoise = float(request.args.get("denoise", 0))
            sharpen = float(request.args.get("sharpen", 0))
            pixel_strength = float(request.args.get("pixel_strength", 0.045))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "Ungueltige Werte"}), 400
        regions = parse_regions(request.args.get("regions", ""))
        scan_quad = parse_scan_quad(request.args.get("scan_quad", ""))
        try:
            current = path.stat().st_size
            estimated = estimate_adjusted_size(
                path,
                brightness=brightness,
                contrast=contrast,
                saturation=saturation,
                shadows=shadows,
                highlights=highlights,
                denoise=denoise,
                sharpen=sharpen,
                regions=regions,
                pixel_strength=pixel_strength,
                scan_quad=scan_quad,
            )
            return jsonify(
                {
                    "ok": True,
                    "path": rel,
                    "current_size": current,
                    "estimated_size": estimated,
                    "delta": estimated - current,
                    "regions": len(regions),
                }
            )
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

    @app.post("/api/adjust")
    def adjust():
        data = request.get_json(force=True, silent=True) or {}
        root_name = data.get("root") or "photos"
        rel = data.get("path") or ""
        try:
            brightness = float(data.get("brightness", 1))
            contrast = float(data.get("contrast", 1))
            saturation = float(data.get("saturation", 1))
            shadows = float(data.get("shadows", 0))
            highlights = float(data.get("highlights", 0))
            denoise = float(data.get("denoise", 0))
            sharpen = float(data.get("sharpen", 0))
            pixel_strength = float(data.get("pixel_strength", 0.045))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "Ungueltige Werte"}), 400
        regions = parse_regions(data.get("regions"))
        scan_quad = parse_scan_quad(data.get("scan_quad"))

        try:
            path = safe_path(rel, root_name)
            if not path.is_file() or path.suffix.lower() not in JPEG_EXTS:
                raise ValueError("Keine JPEG-Datei")
            apply_image_adjustments(
                path,
                brightness=brightness,
                contrast=contrast,
                saturation=saturation,
                shadows=shadows,
                highlights=highlights,
                denoise=denoise,
                sharpen=sharpen,
                regions=regions,
                pixel_strength=pixel_strength,
                scan_quad=scan_quad,
            )
            meta = read_exif_meta(path)
            return jsonify(
                {
                    "ok": True,
                    "path": rel,
                    "regions": len(regions),
                    **meta,
                }
            )
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc), "path": rel}), 400

    @app.post("/api/apply")
    def apply_dates():
        data = request.get_json(force=True, silent=True) or {}
        root_name = data.get("root") or "photos"
        paths = data.get("paths") or []
        date_str = data.get("date")
        time_str = data.get("time") or "12:00:00"
        opts = data.get("fields") or {}
        tag_opts = data.get("tags") or {}
        description = (data.get("description") or "").strip()
        rename_opts = data.get("rename") or {}

        if not paths:
            return jsonify({"ok": False, "error": "Keine Dateien"}), 400

        exif_date = to_exif(date_str, time_str)
        if not exif_date:
            return jsonify({"ok": False, "error": "Ungueltiges Datum/Uhrzeit"}), 400

        set_original = bool(opts.get("original", True))
        set_digitized = bool(opts.get("digitized", True))
        set_modify = bool(opts.get("modify", True))
        if not (set_original or set_digitized or set_modify):
            return jsonify({"ok": False, "error": "Mindestens ein Datumsfeld waehlen"}), 400

        tags = collect_tags(tag_opts)
        do_rename = bool(rename_opts.get("enabled"))
        rename_prefix = sanitize_basename(str(rename_opts.get("prefix") or "foto"))
        try:
            start_num = int(rename_opts.get("start") or 1)
            digits = int(rename_opts.get("digits") or 3)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "Ungueltige Nummerierung"}), 400
        if start_num < 0 or digits < 1 or digits > 8:
            return jsonify({"ok": False, "error": "Nummerierung: Start >= 0, Stellen 1-8"}), 400

        written = []
        errors = []
        new_selection = []

        for index, rel in enumerate(paths):
            try:
                path = safe_path(rel, root_name)
                if not path.is_file() or path.suffix.lower() not in JPEG_EXTS:
                    raise ValueError("Keine JPEG-Datei")
                patch_exif_dates(
                    path,
                    exif_date,
                    set_original=set_original,
                    set_digitized=set_digitized,
                    set_modify=set_modify,
                    tags=tags,
                    merge_tags=True,
                    description=description or None,
                )

                new_rel = rel
                new_name = path.name
                if do_rename:
                    num = start_num + index
                    suffix = path.suffix.lower() if path.suffix else ".jpg"
                    candidate = f"{rename_prefix}{num:0{digits}d}{suffix}"
                    dest = unique_dest(path.parent, candidate)
                    if dest.resolve() != path.resolve():
                        path.rename(dest)
                        path = dest
                    new_name = path.name
                    new_rel = rel_of(path, root_name)

                meta = read_exif_meta(path)
                written.append(
                    {
                        "path": new_rel,
                        "from": rel,
                        "name": new_name,
                        **meta,
                    }
                )
                new_selection.append(new_rel)
            except Exception as exc:
                errors.append({"path": rel, "error": str(exc)})

        return jsonify(
            {
                "ok": len(errors) == 0,
                "written": len(written),
                "files": written,
                "errors": errors,
                "date": exif_date,
                "tags": tags,
                "description": description or None,
                "renamed": do_rename,
                "paths": new_selection,
            }
        )

    @app.post("/api/rotate")
    def rotate():
        data = request.get_json(force=True, silent=True) or {}
        root_name = data.get("root") or "photos"
        rel = data.get("path") or ""
        try:
            degrees = int(data.get("degrees") or 90)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "Ungueltiger Winkel"}), 400

        # allow -90 as CCW
        if degrees == -90:
            degrees = 270
        if degrees not in (90, 180, 270):
            return jsonify({"ok": False, "error": "Nur 90, 180 oder 270 Grad"}), 400

        try:
            path = safe_path(rel, root_name)
            if not path.is_file() or path.suffix.lower() not in JPEG_EXTS:
                raise ValueError("Keine JPEG-Datei")
            method = rotate_jpeg(path, degrees)
            meta = read_exif_meta(path)
            return jsonify(
                {
                    "ok": True,
                    "path": rel,
                    "degrees": degrees,
                    "method": method,
                    **meta,
                }
            )
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc), "path": rel}), 400

    @app.post("/api/move-to-export")
    def move_to_export():
        data = request.get_json(force=True, silent=True) or {}
        paths = data.get("paths") or []
        if not paths:
            return jsonify({"ok": False, "error": "Keine Dateien"}), 400

        EXPORT_ROOT.mkdir(parents=True, exist_ok=True)
        moved = []
        errors = []

        for rel in paths:
            try:
                src = safe_path(rel, "photos")
                if not src.is_file() or src.suffix.lower() not in JPEG_EXTS:
                    raise ValueError("Keine JPEG-Datei")
                dest = unique_dest(EXPORT_ROOT, src.name)
                shutil.move(str(src), str(dest))
                meta = read_exif_meta(dest)
                moved.append(
                    {
                        "from": rel,
                        "to": dest.name,
                        "path": dest.name,
                        **meta,
                    }
                )
            except Exception as exc:
                errors.append({"path": rel, "error": str(exc)})

        return jsonify(
            {
                "ok": len(errors) == 0,
                "moved": len(moved),
                "files": moved,
                "errors": errors,
            }
        )

    @app.post("/api/duplicates")
    def duplicates():
        data = request.get_json(force=True, silent=True) or {}
        root_name = data.get("root") or "photos"
        rel = data.get("path") or ""
        recursive = bool(data.get("recursive", True))
        try:
            threshold = int(data.get("threshold", 10))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "Ungueltiger Schwellwert"}), 400
        if root_name != "disk" and root_name not in ROOTS:
            return jsonify({"ok": False, "error": "Ungueltiger Root"}), 400
        try:
            if root_name == "disk":
                folder = safe_disk_path(rel)
                scan_root = Path(folder.anchor).resolve()
            else:
                folder = safe_path(rel, root_name)
                scan_root = root_of(root_name)
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        if not folder.is_dir():
            return jsonify({"ok": False, "error": "Ordner nicht gefunden"}), 404
        try:
            result = find_duplicates(
                folder,
                scan_root,
                recursive=recursive,
                threshold=threshold,
            )
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        if root_name == "disk" and result.get("ok"):
            for group in result.get("sets") or []:
                for item in group.get("files") or []:
                    item["path"] = disk_display_path(scan_root, item.get("path") or "")
        result["root"] = root_name
        result["path"] = rel
        status = 200 if result.get("ok") else 400
        return jsonify(result), status

    @app.post("/api/delete")
    def delete_files():
        data = request.get_json(force=True, silent=True) or {}
        root_name = data.get("root") or "photos"
        paths = data.get("paths") or []
        if not paths:
            return jsonify({"ok": False, "error": "Keine Dateien"}), 400
        if root_name != "disk" and root_name not in ROOTS:
            return jsonify({"ok": False, "error": "Ungueltiger Root"}), 400

        deleted = []
        errors = []
        for rel in paths:
            try:
                path = safe_disk_path(rel) if root_name == "disk" else safe_path(rel, root_name)
                if not path.is_file() or path.suffix.lower() not in JPEG_EXTS:
                    raise ValueError("Keine JPEG-Datei")
                path.unlink()
                deleted.append({"path": rel})
            except Exception as exc:
                errors.append({"path": rel, "error": str(exc)})

        return jsonify(
            {
                "ok": len(errors) == 0,
                "deleted": len(deleted),
                "files": deleted,
                "errors": errors,
            }
        )

    @app.post("/api/upload")
    def upload():
        """Save dropped/selected images into the current /photos folder."""
        rel = (request.form.get("path") or "").strip()
        try:
            folder = safe_path(rel, "photos")
        except Exception:
            return jsonify({"ok": False, "error": "Ungueltiger Ordner"}), 400
        if not folder.exists() or not folder.is_dir():
            return jsonify({"ok": False, "error": "Ordner nicht gefunden"}), 404

        uploads = request.files.getlist("files")
        if not uploads:
            return jsonify({"ok": False, "error": "Keine Dateien"}), 400

        saved = []
        errors = []
        for storage in uploads:
            try:
                if not storage or not storage.filename:
                    continue
                dest, converted = save_upload_file(storage, folder)
                meta = read_exif_meta(dest)
                saved.append(
                    {
                        "path": rel_of(dest, "photos"),
                        "name": dest.name,
                        "size": dest.stat().st_size,
                        "converted": converted,
                        **meta,
                    }
                )
            except Exception as exc:
                errors.append(
                    {
                        "name": getattr(storage, "filename", "?"),
                        "error": str(exc),
                    }
                )

        return jsonify(
            {
                "ok": len(errors) == 0 and len(saved) > 0,
                "saved": len(saved),
                "files": saved,
                "errors": errors,
                "path": rel,
            }
        )

    return app


def save_upload_file(storage, folder: Path) -> tuple[Path, bool]:
    """Write an uploaded image into folder. Returns (path, was_converted)."""
    raw = storage.read()
    if not raw:
        raise ValueError("Leere Datei")

    original_name = sanitize_basename(Path(storage.filename or "foto.jpg").name)
    stem = Path(original_name).stem or "foto"
    suffix = Path(original_name).suffix.lower()

    if raw[:2] == b"\xff\xd8":
        name = f"{stem}{suffix if suffix in JPEG_EXTS else '.jpg'}"
        dest = unique_dest(folder, name)
        dest.write_bytes(raw)
        return dest, False

    try:
        with Image.open(BytesIO(raw)) as im:
            im = ImageOps.exif_transpose(im)
            im = im.convert("RGB")
            dest = unique_dest(folder, f"{stem}.jpg")
            im.save(dest, format="JPEG", quality=92, optimize=True)
            return dest, True
    except Exception as exc:
        raise ValueError(f"Kein unterstuetztes Bild ({exc})") from exc


def sanitize_basename(name: str) -> str:
    name = (name or "").strip()
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "", name)
    name = name.strip(". ")
    return name or "foto"


def collect_tags(tag_opts: dict) -> list[str]:
    tags: list[str] = []
    if bool(tag_opts.get("fotoScan", True)):
        tags.append(DEFAULT_SCAN_TAG)
    extra = tag_opts.get("extra") or ""
    if isinstance(extra, list):
        tags.extend(str(t).strip() for t in extra if str(t).strip())
    else:
        for part in re.split(r"[,;]+", str(extra)):
            part = part.strip()
            if part:
                tags.append(part)
    # dedupe preserve order
    seen: set[str] = set()
    out: list[str] = []
    for t in tags:
        key = t.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
    return out


def to_exif(date_str: str | None, time_str: str | None) -> str | None:
    if not date_str:
        return None
    time_str = (time_str or "12:00:00").strip()
    if re.fullmatch(r"\d{2}:\d{2}", time_str):
        time_str += ":00"
    try:
        dt = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return dt.strftime("%Y:%m:%d %H:%M:%S")


app = create_app()


def main() -> None:
    app.run(host="0.0.0.0", port=PORT, debug=False)


if __name__ == "__main__":
    main()
