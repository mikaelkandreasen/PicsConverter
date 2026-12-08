"""Lille konverter-service: billeder (HEIC/HEIF/AVIF/PNG/JPG …) og video via ffmpeg."""
import asyncio
import contextlib
import os
import re
import shutil
import time
import uuid
from datetime import datetime
import zipfile
from pathlib import Path

from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse
from starlette.routing import Route

from . import convert as cv

DATA = Path(os.environ.get("DATA_DIR", "/data"))
CLEANUP_HOURS = float(os.environ.get("CLEANUP_HOURS", "24"))  # 0 = slå oprydning fra
IMAGE_SEM = asyncio.Semaphore(int(os.environ.get("MAX_IMAGE_JOBS", "2")))
VIDEO_SEM = asyncio.Semaphore(int(os.environ.get("MAX_VIDEO_JOBS", "1")))
STATIC = Path(__file__).parent / "static"

FILES: dict[str, dict] = {}
TASKS: set = set()

PUBLIC_KEYS = (
    "id", "name", "origin", "kind", "format", "detail", "hdr", "warn", "size", "status",
    "progress", "error", "output", "out_name", "out_size",
)


def public(f: dict) -> dict:
    return {k: f.get(k) for k in PUBLIC_KEYS}


def safe_name(name: str, default: str = "fil") -> str:
    name = os.path.basename(name.replace("\\", "/"))
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(" .")
    return name[:200] or default


def remove_file(fid: str) -> None:
    FILES.pop(fid, None)
    for sub in ("in", "out"):
        shutil.rmtree(DATA / sub / fid, ignore_errors=True)


# --------------------------------------------------------------------------- routes

async def index(request: Request):
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


async def healthz(request: Request):
    return PlainTextResponse("ok")


async def config(request: Request):
    return JSONResponse({
        "cleanup_hours": CLEANUP_HOURS,
        "image_outputs": list(cv.IMAGE_OUTPUTS),
        "video_outputs": list(cv.VIDEO_OUTPUTS),
        "heif": cv.HEIF_OK,
    })


def _save_upload(fileobj, path: Path) -> None:
    with path.open("wb") as out:
        shutil.copyfileobj(fileobj, out, 1024 * 1024)


MAX_ZIP_FILES = int(os.environ.get("MAX_ZIP_FILES", "5000"))
MAX_ZIP_BYTES = int(float(os.environ.get("MAX_ZIP_GB", "20")) * 1024**3)
JUNK = {".ds_store", "thumbs.db", "desktop.ini"}


def _entry_name(info: zipfile.ZipInfo) -> str:
    """Zip-navne uden UTF-8-flag er cp437 for Python; danske Windows-zips er typisk cp850."""
    name = info.filename
    if not info.flag_bits & 0x800:
        try:
            raw = name.encode("cp437")
            try:
                name = raw.decode("utf-8")
            except UnicodeDecodeError:
                name = raw.decode("cp850")
        except UnicodeEncodeError:
            pass
    return name


def _expand_zip(zpath: Path) -> tuple[list, int]:
    """Pak zip ud til én mappe pr. fil under DATA/in. Returnerer ([(fid, sti, visningsnavn)], sprunget_over)."""
    entries, skipped, total = [], 0, 0
    with zipfile.ZipFile(zpath) as z:
        infos = [i for i in z.infolist() if not i.is_dir()]
        if len(infos) > MAX_ZIP_FILES:
            raise ValueError(f"for mange filer i zip ({len(infos)} > {MAX_ZIP_FILES})")
        if sum(i.file_size for i in infos) > MAX_ZIP_BYTES:
            raise ValueError("zip-filen fylder for meget udpakket")
        for info in infos:
            parts = [p for p in _entry_name(info).replace("\\", "/").split("/") if p not in ("", ".", "..")]
            if not parts or parts[0] == "__MACOSX":
                continue
            base = parts[-1]
            if base.startswith("._") or base.lower() in JUNK:
                continue
            if info.flag_bits & 1 or base.lower().endswith(".zip"):
                skipped += 1  # krypterede og indlejrede zip-filer springes over
                continue
            fid = uuid.uuid4().hex[:12]
            d = DATA / "in" / fid
            d.mkdir(parents=True)
            path = d / safe_name(base)
            try:
                with z.open(info) as src, path.open("wb") as out:
                    while chunk := src.read(1024 * 1024):
                        total += len(chunk)
                        if total > MAX_ZIP_BYTES:
                            raise ValueError("zip-filen fylder for meget udpakket")
                        out.write(chunk)
            except Exception:
                shutil.rmtree(d, ignore_errors=True)
                for e in entries:
                    shutil.rmtree(DATA / "in" / e[0], ignore_errors=True)
                raise
            entries.append((fid, path, "/".join(parts)))
    return entries, skipped


async def _register(fid: str, path: Path, display: str | None = None, drop_unknown: bool = False):
    info = await asyncio.to_thread(cv.detect, path)
    if info["kind"] == "unknown" and drop_unknown:
        shutil.rmtree(path.parent, ignore_errors=True)
        return None
    now = time.time()
    f = {
        "id": fid, "name": path.name, "origin": display or path.name, "path": str(path),
        "size": path.stat().st_size, "created": now, "updated": now,
        "status": "uploaded" if info["kind"] != "unknown" else "unsupported",
        "progress": 0, "error": None, "output": None,
        "out_name": None, "out_path": None, "out_size": None,
        **info,
    }
    FILES[fid] = f
    return f


async def upload(request: Request):
    form = await request.form()
    files, skipped, notes = [], 0, []
    try:
        for up in form.getlist("files"):
            if not getattr(up, "filename", None):
                continue
            fid = uuid.uuid4().hex[:12]
            name = safe_name(up.filename)
            d = DATA / "in" / fid
            d.mkdir(parents=True)
            path = d / name
            await asyncio.to_thread(_save_upload, up.file, path)

            if name.lower().endswith(".zip") and zipfile.is_zipfile(path):
                try:
                    entries, skip = await asyncio.to_thread(_expand_zip, path)
                except (ValueError, zipfile.BadZipFile, OSError) as e:
                    notes.append(f"{name}: {e}")
                else:
                    skipped += skip
                    for efid, epath, display in entries:
                        f = await _register(efid, epath, display, drop_unknown=True)
                        if f:
                            files.append(public(f))
                        else:
                            skipped += 1
                finally:
                    shutil.rmtree(d, ignore_errors=True)  # selve zip-filen skal ikke blive liggende
                continue

            files.append(public(await _register(fid, path)))
    finally:
        await form.close()
    return JSONResponse({"files": files, "skipped": skipped, "notes": notes})


async def list_files(request: Request):
    ids = [i for i in request.query_params.get("ids", "").split(",") if i]
    return JSONResponse([public(FILES[i]) for i in ids if i in FILES])


async def start(request: Request):
    body = await request.json()
    quality = max(50, min(100, int(body.get("quality", 92))))
    vq = body.get("video_quality", "medium")
    if vq not in ("high", "medium", "small"):
        vq = "medium"
    keep = body.get("metadata", "keep") == "keep"

    started = []
    for item in body.get("items", []):
        f = FILES.get(item.get("id"))
        out = item.get("output")
        if not f or f["status"] in ("working", "queued"):
            continue
        valid = {"image": cv.IMAGE_OUTPUTS, "video": cv.VIDEO_OUTPUTS}.get(f["kind"], ())
        if out not in valid:
            continue
        f.update(status="queued", progress=0, error=None)
        task = asyncio.create_task(run_job(f, out, quality, vq, keep))
        TASKS.add(task)
        task.add_done_callback(TASKS.discard)
        started.append(f["id"])
    return JSONResponse({"started": started})


async def run_job(f: dict, out: str, quality: int, vq: str, keep: bool) -> None:
    sem = VIDEO_SEM if f["kind"] == "video" else IMAGE_SEM
    async with sem:
        if f["id"] not in FILES:
            return
        f.update(status="working", progress=0)
        out_dir = DATA / "out" / f["id"]
        shutil.rmtree(out_dir, ignore_errors=True)
        out_dir.mkdir(parents=True)
        ext = {"jpg": ".jpg", "png": ".png", "h264": ".mp4", "h265": ".mp4"}[out]
        out_name = (Path(f["name"]).stem or "fil") + ext
        tmp = out_dir / (".tmp" + ext)
        try:
            if f["kind"] == "image":
                await asyncio.to_thread(cv.convert_image, Path(f["path"]), tmp, out, quality, keep)
            else:
                def progress(p: int) -> None:
                    f["progress"] = p
                await cv.convert_video(Path(f["path"]), tmp, out, vq, keep, f["meta"], progress)
            final = out_dir / out_name
            tmp.replace(final)
            f.update(
                status="done", progress=100, output=out, out_name=out_name,
                out_path=str(final), out_size=final.stat().st_size, updated=time.time(),
            )
        except Exception as e:  # noqa: BLE001 – fejl vises i brugerfladen
            shutil.rmtree(out_dir, ignore_errors=True)
            f.update(
                status="error", error=str(e)[:300] or e.__class__.__name__, output=None,
                out_name=None, out_path=None, out_size=None, updated=time.time(),
            )


async def download(request: Request):
    f = FILES.get(request.path_params["fid"])
    if not f or f["status"] != "done" or not f.get("out_path"):
        return PlainTextResponse("Ikke fundet", status_code=404)
    return FileResponse(f["out_path"], filename=f["out_name"])


async def delete(request: Request):
    f = FILES.get(request.path_params["fid"])
    if not f:
        return JSONResponse({"ok": True})
    if f["status"] in ("working", "queued"):
        return JSONResponse({"ok": False, "error": "Filen konverteres lige nu"}, status_code=409)
    remove_file(f["id"])
    return JSONResponse({"ok": True})


def _zip_name(raw) -> str:
    name = safe_name(str(raw or ""), datetime.now().strftime("%Y-%m-%d %H.%M"))
    if name.lower().endswith(".zip"):
        name = name[:-4]
    return (name.strip(" .") or "konverteret") + ".zip"


def _make_zip(items: list, target: Path) -> None:
    used: set[str] = set()
    with zipfile.ZipFile(target, "w", zipfile.ZIP_STORED) as z:  # medierne er allerede komprimeret
        for f in items:
            name = f["out_name"]
            if name.lower() in used:
                stem, ext = os.path.splitext(name)
                n = 2
                while f"{stem}-{n}{ext}".lower() in used:
                    n += 1
                name = f"{stem}-{n}{ext}"
            used.add(name.lower())
            z.write(f["out_path"], name)


async def zip_download(request: Request):
    form = await request.form()
    try:
        ids = form.getlist("ids")
        zip_name = _zip_name(form.get("name"))
    finally:
        await form.close()
    items = [FILES[i] for i in ids if i in FILES and FILES[i]["status"] == "done"]
    if not items:
        return PlainTextResponse("Ingen færdige filer", status_code=404)
    target = DATA / "tmp" / f"{uuid.uuid4().hex}.zip"
    await asyncio.to_thread(_make_zip, items, target)
    return FileResponse(
        target, media_type="application/zip", filename=zip_name,
        background=BackgroundTask(target.unlink, missing_ok=True),
    )


# --------------------------------------------------------------------------- oprydning

def sweep() -> None:
    now = time.time()
    for z in (DATA / "tmp").glob("*.zip"):
        if z.stat().st_mtime < now - 3600:
            z.unlink(missing_ok=True)
    if CLEANUP_HOURS <= 0:
        return
    cutoff = now - CLEANUP_HOURS * 3600
    for fid, f in list(FILES.items()):
        if f["status"] not in ("working", "queued") and f["updated"] < cutoff:
            remove_file(fid)
    for sub in ("in", "out"):  # forladte mapper fra før en genstart
        for d in (DATA / sub).glob("*"):
            if d.name not in FILES and d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)


async def janitor() -> None:
    while True:
        with contextlib.suppress(Exception):
            await asyncio.to_thread(sweep)
        await asyncio.sleep(600)


@contextlib.asynccontextmanager
async def lifespan(app):
    for sub in ("in", "out", "tmp"):
        (DATA / sub).mkdir(parents=True, exist_ok=True)
    task = asyncio.create_task(janitor())
    yield
    task.cancel()


app = Starlette(
    routes=[
        Route("/", index),
        Route("/healthz", healthz),
        Route("/api/config", config),
        Route("/api/files", upload, methods=["POST"]),
        Route("/api/files", list_files, methods=["GET"]),
        Route("/api/convert", start, methods=["POST"]),
        Route("/api/files/{fid}/download", download),
        Route("/api/files/{fid}", delete, methods=["DELETE"]),
        Route("/api/zip", zip_download, methods=["POST"]),
    ],
    lifespan=lifespan,
)
