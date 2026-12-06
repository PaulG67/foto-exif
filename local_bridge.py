"""Local helper: lets the server UI read and delete JPEGs on this PC.

Listens only on 127.0.0.1. Start it on the Windows PC, then use
Dubletten → Dieser PC in the app that runs on the server.

    py -3 local_bridge.py
"""

from __future__ import annotations

import json
import os
import string
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from PIL import Image

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

try:
    from duplicates import find_duplicates  # zip: duplicates.py liegt daneben; Repo: app/duplicates.py
except ImportError:
    print("duplicates.py wurde nicht gefunden. Die Zip entpacken und start.bat in diesem Ordner starten.")
    raise SystemExit(1)

HOST = "127.0.0.1"
PORT = 8792


def _private_origin(origin: str) -> bool:
    if not origin:
        return False
    host = urlparse(origin).hostname or ""
    if host in {"localhost", "127.0.0.1", "::1"}:
        return True
    if host.endswith(".local"):
        return True
    parts = host.split(".")
    if len(parts) == 4 and all(part.isdigit() for part in parts):
        a, b = int(parts[0]), int(parts[1])
        if a in {10, 127}:
            return True
        if a == 192 and b == 168:
            return True
        if a == 172 and 16 <= b <= 31:
            return True
    return False


def _drives() -> list[str]:
    if os.name != "nt":
        return []
    return [letter for letter in string.ascii_uppercase if Path(f"{letter}:/").exists()]


def _disk_path(raw: str) -> Path:
    text = (raw or "").strip().replace("\\", "/").rstrip("/")
    if len(text) < 2 or text[1] != ":":
        raise ValueError("Pfad muss mit einem Laufwerk beginnen, z.B. C:/Fotos")
    drive = text[0].upper()
    rest = text[2:].lstrip("/")
    if any(part == ".." for part in rest.split("/")):
        raise ValueError("Ungueltiger Pfad")
    base = Path(f"{drive}:/")
    if not base.exists():
        raise ValueError(f"Laufwerk {drive}: nicht gefunden")
    target = (base / rest).resolve() if rest else base.resolve()
    target.relative_to(base.resolve())
    return target


def _display(drive_root: Path, rel: str) -> str:
    rel = (rel or "").replace("\\", "/").lstrip("/")
    drive = drive_root.drive
    return f"{drive}/{rel}" if rel else drive


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        print(f"[local-bridge] {self.address_string()} {fmt % args}")

    def _cors(self) -> bool:
        origin = self.headers.get("Origin", "")
        if origin and not _private_origin(origin):
            self.send_response(403)
            self.end_headers()
            return False
        return True

    def _send(self, code: int, body: bytes, content_type: str) -> None:
        origin = self.headers.get("Origin", "")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Private-Network", "true")
        if origin and _private_origin(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, payload: dict) -> None:
        self._send(code, json.dumps(payload).encode("utf-8"), "application/json; charset=utf-8")

    def do_OPTIONS(self) -> None:
        origin = self.headers.get("Origin", "")
        if origin and not _private_origin(origin):
            self.send_response(403)
            self.end_headers()
            return
        self.send_response(204)
        self.send_header("Access-Control-Allow-Private-Network", "true")
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.end_headers()

    def do_GET(self) -> None:
        if not self._cors():
            return
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if parsed.path == "/health":
            self._json(200, {"ok": True, "drives": _drives()})
            return
        if parsed.path == "/drives":
            letters = _drives()
            self._json(
                200,
                {
                    "ok": True,
                    "dirs": [{"name": f"{letter}:\\", "path": f"{letter}:"} for letter in letters],
                },
            )
            return
        if parsed.path == "/browse":
            raw = (query.get("path") or [""])[0]
            try:
                if not raw.strip():
                    self._json(
                        200,
                        {
                            "ok": True,
                            "dirs": [{"name": f"{letter}:\\", "path": f"{letter}:"} for letter in _drives()],
                            "files": [],
                        },
                    )
                    return
                folder = _disk_path(raw)
                if not folder.is_dir():
                    self._json(404, {"ok": False, "error": "Ordner nicht gefunden"})
                    return
                dirs = []
                anchor = Path(folder.anchor).resolve()
                for entry in sorted(folder.iterdir(), key=lambda p: p.name.lower()):
                    if entry.name.startswith("."):
                        continue
                    try:
                        if not entry.is_dir():
                            continue
                        rel = entry.resolve().relative_to(anchor).as_posix()
                    except (OSError, ValueError):
                        continue
                    dirs.append({"name": entry.name, "path": _display(anchor, rel)})
                self._json(200, {"ok": True, "dirs": dirs, "files": []})
            except Exception as exc:
                self._json(400, {"ok": False, "error": str(exc)})
            return
        if parsed.path == "/thumb":
            raw = (query.get("path") or [""])[0]
            try:
                path = _disk_path(raw)
                if not path.is_file() or path.suffix.lower() not in {".jpg", ".jpeg"}:
                    self._json(404, {"ok": False, "error": "Keine JPEG-Datei"})
                    return
                with Image.open(path) as im:
                    im = im.convert("RGB")
                    im.thumbnail((240, 240))
                    from io import BytesIO

                    buf = BytesIO()
                    im.save(buf, format="JPEG", quality=82)
                    self._send(200, buf.getvalue(), "image/jpeg")
            except Exception as exc:
                self._json(400, {"ok": False, "error": str(exc)})
            return
        self._json(404, {"ok": False, "error": "Nicht gefunden"})

    def do_POST(self) -> None:
        if not self._cors():
            return
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            self._json(400, {"ok": False, "error": "Ungueltiges JSON"})
            return
        if parsed.path == "/duplicates":
            try:
                folder = _disk_path(data.get("path") or "")
                if not folder.is_dir():
                    self._json(404, {"ok": False, "error": "Ordner nicht gefunden"})
                    return
                scan_root = Path(folder.anchor).resolve()
                result = find_duplicates(
                    folder,
                    scan_root,
                    recursive=bool(data.get("recursive", True)),
                    threshold=int(data.get("threshold", 10)),
                )
                if result.get("ok"):
                    for group in result.get("sets") or []:
                        for item in group.get("files") or []:
                            item["path"] = _display(scan_root, item.get("path") or "")
                self._json(200 if result.get("ok") else 400, result)
            except Exception as exc:
                self._json(400, {"ok": False, "error": str(exc)})
            return
        if parsed.path == "/delete":
            deleted = []
            errors = []
            for rel in data.get("paths") or []:
                try:
                    path = _disk_path(rel)
                    if not path.is_file() or path.suffix.lower() not in {".jpg", ".jpeg"}:
                        raise ValueError("Keine JPEG-Datei")
                    path.unlink()
                    deleted.append(rel)
                except Exception as exc:
                    errors.append({"path": rel, "error": str(exc)})
            self._json(200 if not errors else 400, {"ok": not errors, "deleted": len(deleted), "errors": errors})
            return
        self._json(404, {"ok": False, "error": "Nicht gefunden"})


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Lokaler Foto-Helfer auf http://{HOST}:{PORT}")
    print("Nur dieser PC kann ihn erreichen. Beenden mit Strg+C.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nBeendet.")


if __name__ == "__main__":
    main()
