"""Registrering af filformater og selve konverteringen (billeder via Pillow, video via ffmpeg)."""
import asyncio
import json
import subprocess
from pathlib import Path

from PIL import Image, ImageOps

# HEIC/HEIF/AVIF-understøttelse (libheif via pillow-heif)
try:
    import pillow_heif

    pillow_heif.register_heif_opener()
    try:  # ældre versioner har en separat AVIF-opener
        pillow_heif.register_avif_opener()
    except Exception:
        pass
    HEIF_OK = True
except Exception:  # pragma: no cover
    HEIF_OK = False

HEIC_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs"}
HEIF_BRANDS = {b"mif1", b"msf1"}
AVIF_BRANDS = {b"avif", b"avis"}

IMAGE_OUTPUTS = ("jpg", "png")
VIDEO_OUTPUTS = ("h264", "h265")

CRF = {
    "h264": {"high": 18, "medium": 22, "small": 26},
    "h265": {"high": 22, "medium": 26, "small": 30},
}

CODEC_NAMES = {
    "h264": "H.264", "hevc": "H.265", "vp8": "VP8", "vp9": "VP9", "av1": "AV1",
    "mpeg4": "MPEG-4", "mpeg2video": "MPEG-2", "prores": "ProRes", "wmv3": "WMV",
    "mjpeg": "MJPEG", "theora": "Theora",
}
HDR_TRC = {"arib-std-b67", "smpte2084"}


# --------------------------------------------------------------------------- detektion

def _sniff(head: bytes):
    """Returnerer (kind, format) ud fra filens første bytes, eller None."""
    if head[:3] == b"\xff\xd8\xff":
        return "image", "JPEG"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image", "PNG"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image", "GIF"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image", "WebP"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "image", "TIFF"
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in HEIC_BRANDS:
            return "image", "HEIC"
        if brand in HEIF_BRANDS:
            return "image", "HEIF"
        if brand in AVIF_BRANDS:
            return "image", "AVIF"
        return "video", None
    return None


def probe(path: Path):
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "format=duration,format_name:stream=codec_type,codec_name,width,height,pix_fmt,color_transfer",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=60,
        )
        if r.returncode == 0 and r.stdout:
            return json.loads(r.stdout)
    except Exception:
        pass
    return None


def _fmt_duration(sec: float) -> str:
    sec = int(round(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _container_name(format_name: str, ext: str) -> str:
    first = (format_name or "").split(",")[0]
    if "mov" in (format_name or "") or first == "mp4":
        return "MOV" if ext == ".mov" else "MP4"
    if "matroska" in (format_name or ""):
        return "WebM" if ext == ".webm" else "MKV"
    return {"avi": "AVI", "mpegts": "MPEG-TS", "flv": "FLV", "asf": "WMV", "mpeg": "MPEG"}.get(
        first, (ext.lstrip(".") or first or "Video").upper()
    )


def _video_info(path: Path, sniffed_format=None):
    data = probe(path)
    if not data:
        return None
    streams = data.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not v:
        return None
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fmt = data.get("format", {})
    try:
        duration = float(fmt.get("duration") or 0)
    except ValueError:
        duration = 0.0
    container = _container_name(fmt.get("format_name", ""), path.suffix.lower())
    codec = CODEC_NAMES.get(v.get("codec_name"), (v.get("codec_name") or "?").upper())
    parts = [codec]
    if v.get("width") and v.get("height"):
        parts.append(f"{v['width']}×{v['height']}")
    if duration:
        parts.append(_fmt_duration(duration))
    return {
        "kind": "video",
        "format": container,
        "detail": " · ".join(parts),
        "hdr": v.get("color_transfer") in HDR_TRC,
        "warn": None,
        "meta": {
            "duration": duration,
            "pix_fmt": v.get("pix_fmt"),
            "acodec": a.get("codec_name") if a else None,
        },
    }


def detect(path: Path) -> dict:
    """Registrér filens type automatisk. Returnerer kind/format/detail/hdr/warn/meta."""
    base = {"kind": "unknown", "format": "Ukendt", "detail": "", "hdr": False, "warn": None, "meta": {}}
    try:
        head = path.open("rb").read(32)
    except OSError:
        return base
    sniffed = _sniff(head)

    if sniffed and sniffed[0] == "video":
        info = _video_info(path)
        if info:
            return info
        sniffed = None  # ftyp men ingen videostrøm → prøv videre

    if sniffed and sniffed[0] == "image":
        fmt = sniffed[1]
        out = dict(base, kind="image", format=fmt)
        try:
            with Image.open(path) as im:
                out["detail"] = f"{im.width}×{im.height}"
        except Exception:
            if fmt in ("HEIC", "HEIF", "AVIF") and not HEIF_OK:
                out["warn"] = "libheif (pillow-heif) er ikke installeret"
            else:
                out["warn"] = "Kan ikke læses – filen er muligvis beskadiget"
        return out

    # ukendt magic: prøv Pillow (BMP, TGA, ICO …), derefter ffprobe (MKV, AVI, WebM …)
    try:
        with Image.open(path) as im:
            return dict(base, kind="image", format=(im.format or "Billede").upper(),
                        detail=f"{im.width}×{im.height}")
    except Exception:
        pass
    info = _video_info(path)
    if info:
        return info
    return base


# --------------------------------------------------------------------------- billeder

def _flatten_for_jpg(im: Image.Image) -> Image.Image:
    m = im.mode
    if m in ("RGBA", "LA", "PA") or (m == "P" and "transparency" in im.info):
        rgba = im.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        return bg
    if m in ("RGB", "L"):
        return im
    if m == "I;16":
        return im.point(lambda i: i * (1 / 256)).convert("L")
    return im.convert("RGB")


def _prep_for_png(im: Image.Image) -> Image.Image:
    m = im.mode
    if m in ("RGB", "RGBA", "L", "LA", "P", "I;16"):
        return im
    return im.convert("RGBA" if ("A" in m or "transparency" in im.info) else "RGB")


def convert_image(src: Path, dst: Path, out: str, quality: int, keep_meta: bool) -> None:
    with Image.open(src) as im0:
        im0.load()  # første billede (animerede filer / serier)
        icc = im0.info.get("icc_profile")  # farveprofil bevares altid, så farverne er rigtige
        im = ImageOps.exif_transpose(im0)  # roter fysisk efter EXIF-orientering

        exif = None
        if keep_meta:
            ex = im.getexif()
            if len(ex):
                for ifd in (0x8769, 0x8825):  # Exif- og GPS-undertabeller
                    try:
                        ex.get_ifd(ifd)
                    except Exception:
                        pass
                if 0x0112 in ex:
                    ex[0x0112] = 1
                exif = ex

        kw = {}
        if icc:
            kw["icc_profile"] = icc

        if out == "jpg":
            im = _flatten_for_jpg(im)
            args = dict(format="JPEG", quality=int(quality), optimize=True, **kw)
        else:
            im = _prep_for_png(im)
            args = dict(format="PNG", optimize=True, **kw)

        if exif is None:
            im.save(dst, **args)
        else:
            try:
                im.save(dst, exif=exif, **args)
            except Exception:
                # fx for stor EXIF-blok til JPEG – gem uden EXIF hellere end at fejle
                im.save(dst, **args)


# --------------------------------------------------------------------------- video

async def convert_video(src: Path, dst: Path, codec: str, vq: str, keep_meta: bool, meta: dict, on_progress):
    crf = CRF[codec][vq]
    cmd = [
        "ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
        "-i", str(src),
        "-map", "0:v:0", "-map", "0:a?", "-sn", "-dn",
        "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
    ]
    if codec == "h264":
        cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", str(crf),
                "-pix_fmt", "yuv420p", "-profile:v", "high"]
    else:
        ten_bit = "10" in (meta.get("pix_fmt") or "")
        cmd += ["-c:v", "libx265", "-preset", "medium", "-crf", str(crf),
                "-pix_fmt", "yuv420p10le" if ten_bit else "yuv420p",
                "-tag:v", "hvc1", "-x265-params", "log-level=error"]
    if meta.get("acodec") == "aac":
        cmd += ["-c:a", "copy"]
    else:
        cmd += ["-c:a", "aac", "-b:a", "160k"]
    cmd += ["-movflags", "+faststart"]
    cmd += ["-map_metadata", "0"] if keep_meta else ["-map_metadata", "-1", "-map_chapters", "-1"]
    cmd += ["-progress", "pipe:1", "-nostats", str(dst)]

    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    err_chunks = []

    async def drain():
        err_chunks.append(await proc.stderr.read())

    drain_task = asyncio.create_task(drain())
    duration = meta.get("duration") or 0
    try:
        async for raw in proc.stdout:
            line = raw.decode(errors="ignore").strip()
            if line.startswith("out_time_us=") and duration > 0:
                try:
                    us = int(line.split("=", 1)[1])
                except ValueError:
                    continue
                on_progress(max(0, min(99, int(us / 1_000_000 / duration * 100))))
        rc = await proc.wait()
        await drain_task
    except asyncio.CancelledError:
        proc.kill()
        raise
    if rc != 0:
        tail = b"".join(err_chunks).decode(errors="ignore").strip()[-400:]
        raise RuntimeError("ffmpeg fejlede: " + (tail or f"kode {rc}"))
