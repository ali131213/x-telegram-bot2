"""Downloads of public X media, isolated from Telegram; no credentials or cookies."""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx

from core import BotProblem, extract_links

USER_AGENT = "XTelegramArchive/1.7 (small personal downloader)"
PUBLIC_APIS = (
    ("Fx-v2", "https://api.fxtwitter.com/2/status/"),
    ("Vx", "https://api.vxtwitter.com/i/status/"),
    ("Fx-v1", "https://api.fxtwitter.com/status/"),
)


class SourceError(BotProblem):
    """A runtime error with a short, non-sensitive diagnostic tag."""
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def reason_for(exc):
    if isinstance(exc, SourceError):
        return exc.reason
    if isinstance(exc, httpx.HTTPStatusError):
        return "HTTP_" + str(exc.response.status_code)
    if isinstance(exc, (httpx.TimeoutException, TimeoutError, subprocess.TimeoutExpired)):
        return "TIEMPO"
    if isinstance(exc, (json.JSONDecodeError, KeyError, ValueError, TypeError)):
        return "RESPUESTA"
    # Never include the upstream text, the request URL or file paths in Telegram/logs.
    msg = str(exc).lower()
    if "certificate_verify_failed" in msg or "certificate verify failed" in msg:
        return "TLS"
    if "too many requests" in msg or "rate limit" in msg or "rate-limit" in msg:
        return "HTTP_429"
    if "sign in" in msg or "login required" in msg or "log in" in msg:
        return "ACCESO"
    if "no video could be found" in msg or "no video formats" in msg:
        return "SIN_MEDIOS"
    if "timed out" in msg:
        return "TIEMPO"
    if "filesize" in msg or "max-filesize" in msg:
        return "TAMANO"
    match = re.search(r"http error (\d{3})", msg)
    if match:
        return "HTTP_" + match[1]
    if isinstance(exc, OSError) and exc.errno == 28:
        return "DISCO"
    if isinstance(exc, httpx.RequestError):
        return "RED"
    if isinstance(exc, (subprocess.CalledProcessError, BotProblem)):
        return "FORMATO"
    return "EXTRACCION"


def failure_message(trace):
    reasons = {part.split(":")[-1] for part in trace}
    if "DISCO" in reasons:
        return "El servidor no tiene espacio para preparar este archivo."
    if "TAMANO" in reasons:
        return "Una versión del video supera el límite de descarga y no encontré otra que pueda entregar."
    if "FORMATO" in reasons or "INCOMPLETO" in reasons:
        return "Recibí archivos incompletos o sin una pista de video válida. Inténtalo más tarde."
    if "HTTP_429" in reasons:
        return "Se alcanzó un límite temporal de consultas. Espera unos minutos antes de reenviar el enlace."
    if "ACCESO" in reasons or "HTTP_401" in reasons:
        return "No se pudo acceder a esta publicación sin iniciar sesión. Comprueba si es pública."
    if "SIN_MEDIOS" in reasons:
        return "No encontré fotos ni videos públicos descargables en esa publicación."
    if "HTTP_403" in reasons:
        return "Una fuente rechazó el acceso y las demás no devolvieron un archivo. Prueba más tarde."
    if "HTTP_404" in reasons:
        return "No encontré la publicación disponible públicamente. Revisa el enlace."
    if "TIEMPO" in reasons:
        return "La consulta tardó demasiado. Inténtalo más tarde."
    if reasons & {"TLS", "RED"}:
        return "Falló la conexión con las fuentes de descarga. Inténtalo más tarde."
    return "No se pudo obtener un archivo de las fuentes públicas. Prueba otra publicación o inténtalo después."


def validate_cdn(url: str) -> str:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if (parsed.scheme != "https" or not (host == "twimg.com" or host.endswith(".twimg.com"))
            or parsed.username or parsed.password or parsed.port not in (None, 443)):
        raise SourceError("ORIGEN")
    return url


def original_photo(url: str) -> str:
    parsed = urlsplit(validate_cdn(url))
    query = dict(parse_qsl(parsed.query))
    query["name"] = "orig"
    return urlunsplit(parsed._replace(query=urlencode(query)))


def fetch_file(client: httpx.Client, url: str, path: Path, maximum: int):
    current = validate_cdn(url)
    for _ in range(4):
        with client.stream("GET", current) as response:
            if response.is_redirect:
                current = validate_cdn(urljoin(current, response.headers["location"]))
                continue
            response.raise_for_status()
            announced = int(response.headers.get("content-length") or "0")
            if announced > maximum:
                raise SourceError("TAMANO")
            if response.status_code == 206:
                whole = response.headers.get("content-range", "").split("/")[-1]
                if not whole.isdigit() or int(whole) != announced:
                    raise SourceError("INCOMPLETO")
            size = 0
            with path.open("wb") as output:
                for data in response.iter_bytes(128 * 1024):
                    size += len(data)
                    if size > maximum:
                        raise SourceError("TAMANO")
                    output.write(data)
            if size == 0 or (announced and not response.headers.get("content-encoding") and size != announced):
                raise SourceError("INCOMPLETO")
            return
    raise SourceError("REDIRECCION")


def video_variants(item: dict) -> list[str]:
    options = []
    for group in ("formats", "variants"):
        for v in item.get(group) or []:
            if not isinstance(v, dict) or not isinstance(v.get("url"), str):
                continue
            if (".mp4" in v["url"].lower() or v.get("container") == "mp4"
                    or v.get("content_type") == "video/mp4"):
                def number(value):
                    return int(value) if str(value).isdigit() else 0
                options.append((number(v.get("bitrate") or v.get("bit_rate")), number(v.get("height")), v["url"]))
    ordered = [u for _, _, u in sorted(options, reverse=True)]
    if item.get("url"):
        ordered.append(item["url"])
    return list(dict.fromkeys(u for u in ordered if isinstance(u, str) and ".m3u8" not in u.lower()))


def public_media(payload, source, post_id):
    """Normalize Fx v1, Fx v2 and Vx; only use an embedded quote if no media belongs to the post."""
    if not isinstance(payload, dict):
        raise SourceError("RESPUESTA")
    code = payload.get("code", 200)
    if str(code) != "200":
        raise SourceError("HTTP_" + str(code) if re.fullmatch(r"[45][0-9]{2}", str(code)) else "RESPUESTA")
    vx = source == "Vx"
    tweet = payload if vx else payload.get("status") or payload.get("tweet")
    if not isinstance(tweet, dict) or str(tweet.get("tweetID" if vx else "id")) != post_id:
        raise SourceError("RESPUESTA")

    def get_items(t):
        media = t.get("media") or {}
        items = t.get("media_extended") if vx else media.get("all") or (
            (media.get("photos") or []) + (media.get("videos") or []))
        return [m for m in (items or []) if isinstance(m, dict)]

    items = get_items(tweet)
    quote = tweet.get("qrt" if vx else "quote")
    if not items and isinstance(quote, dict) and get_items(quote):
        tweet, items = quote, get_items(quote)
    if not items:
        raise SourceError("SIN_MEDIOS")
    if len(items) > 20:
        raise SourceError("DEMASIADOS")
    author = tweet.get("author") or {}
    return {"author": tweet.get("user_name") if vx else author.get("name"),
            "handle": tweet.get("user_screen_name") if vx else author.get("screen_name"),
            "text": tweet.get("text") or "", "items": items}


def _kind(item):
    if item.get("type") in ("photo", "image"):
        return "photo"
    if item.get("type") in ("video", "gif", "animated_gif"):
        return "video"
    return "unknown"


def _read_item(client, item, index, folder, maximum, source, trace, failed):
    kind = _kind(item)
    if kind == "photo":
        direct = item.get("url", "")
        if not isinstance(direct, str) or not direct:
            return None
        try:
            candidates = list(dict.fromkeys([original_photo(direct), direct]))
        except Exception as exc:
            trace.append(f"{source}/foto:{reason_for(exc)}")
            return None
    else:
        candidates = video_variants(item) if kind == "video" else []
    if not candidates:
        trace.append(f"{source}/medio:SIN_VARIANTE")
    for candidate in candidates[:8]:
        if candidate in failed:
            continue
        path = folder / f"video_{index:02d}.mp4" if kind == "video" else folder / f"foto_{index:02d}.jpg"
        try:
            fetch_file(client, candidate, path, maximum)
            with path.open("rb") as fd:
                head = fd.read(16)
            if kind == "photo":
                if head.startswith(b"\x89PNG\r\n\x1a\n"):
                    path = path.rename(path.with_suffix(".png"))
                elif head[8:12] == b"WEBP":
                    path = path.rename(path.with_suffix(".webp"))
                elif not head.startswith(b"\xff\xd8\xff"):
                    raise SourceError("FORMATO")
            else:
                if head[4:8] not in (b"ftyp", b"moov", b"mdat", b"free", b"wide"):
                    raise SourceError("FORMATO")
                attrs = probe(path)
                if not attrs["width"] or not attrs["height"] or attrs["duration"] <= 0:
                    raise SourceError("INCOMPLETO")
            return {"path": str(path), "kind": kind, "label": f"Archivo {index}",
                    **({"_probe": attrs} if kind == "video" else {})}
        except Exception as exc:
            path.unlink(missing_ok=True)
            reason = reason_for(exc)
            trace.append(f"{source}/{kind}:{reason}")
            if reason in ("TAMANO", "ORIGEN", "FORMATO", "INCOMPLETO", "HTTP_404"):
                failed.add(candidate)
            if reason in ("HTTP_429", "DISCO"):
                break
    return None


def fx_download(url: str, folder: Path, maximum: int, *, trace=None) -> dict:
    post_id = url.rsplit("/", 1)[-1]
    trace = [] if trace is None else trace
    result, slots, layout, failed, used = None, {}, [], set(), []
    with httpx.Client(timeout=httpx.Timeout(30, connect=8), follow_redirects=False,
                      headers={"User-Agent": USER_AGENT}) as client:
        for source, endpoint in PUBLIC_APIS:
            try:
                response = client.get(endpoint + post_id, timeout=12)
                response.raise_for_status()
                current = public_media(response.json(), source, post_id)
            except Exception as exc:
                trace.append(f"{source}/post:{reason_for(exc)}")
                continue
            items = current.pop("items")
            kinds = [_kind(item) for item in items]
            # Keep the order and the media already recovered from the first source.
            # Never merge incompatible lists by blindly using an index.
            if result and layout != kinds:
                trace.append(f"{source}/post:ORDEN_DISTINTO")
                continue
            for i, item in enumerate(items, 1):
                if i in slots:
                    continue
                media = _read_item(client, item, i, folder, maximum, source, trace, failed)
                if media:
                    if not result:
                        result, layout = current, kinds
                    slots[i] = media
                    if source not in used:
                        used.append(source)
            if len(slots) == len(items):
                break
    if not slots:
        raise SourceError("SIN_ARCHIVOS")
    # If a post has photos but none of its videos succeeded, keep the photos
    # and try to fill the missing video slots using the X-only extractor.
    missing_video = [i for i, kind in enumerate(layout, 1) if kind == "video" and i not in slots]
    if missing_video and len(missing_video) == layout.count("video"):
        try:
            extra = ytdlp_download(url, folder, maximum, trace=trace)
            if len(extra["media"]) == len(missing_video):
                slots.update(zip(missing_video, extra["media"]))
                used.append(extra["provider"])
        except SourceError:
            pass
    warnings = [f"Archivo {i}: no se pudo descargar." for i in range(1, len(layout) + 1) if i not in slots]
    return {**result, "url": url, "provider": "+".join(used),
            "media": [slots[i] for i in sorted(slots)], "warnings": warnings}


class QuietLogger:
    def debug(self, message): pass
    def warning(self, message): pass
    def error(self, message): pass


def ytdlp_download(url: str, folder: Path, maximum: int, *, trace=None) -> dict:
    """Allow X/Twitter posts only. Do not follow arbitrary links from a post."""
    import yt_dlp  # Load this fallback only if the direct sources didn't work.

    trace = [] if trace is None else trace
    for api in ("graphql", "syndication"):
        source = f"yt-dlp/{api}"
        attempt = folder / api
        attempt.mkdir(exist_ok=True)

        def progress(data):
            if max(data.get("downloaded_bytes") or 0, data.get("total_bytes") or 0) > maximum:
                raise SourceError("TAMANO")

        options = {
            "format": (f"best[ext=mp4][protocol=https][filesize<=?{maximum}]/"
                       f"best[ext=mp4][filesize<=?{maximum}]/best[filesize<=?{maximum}]"),
            "outtmpl": str(attempt / "%(playlist_index)03d-%(id)s.%(ext)s"),
            "quiet": True, "noprogress": True, "no_warnings": True, "logger": QuietLogger(),
            "socket_timeout": 15, "retries": 1, "fragment_retries": 1, "skip_unavailable_fragments": False,
            "max_filesize": maximum, "playlistend": 20, "noplaylist": False,
            "allowed_extractors": ["twitter"], "extract_flat": True,
            "extractor_args": {"twitter": {"api": [api]}},
            "progress_hooks": [progress], "cachedir": False,
            # Use the system CA bundle installed by the Dockerfile; TLS remains verified.
            "compat_opts": {"no-certifi"},
        }
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(url, download=True)
            entries = [e for e in (info.get("entries") or [info]) if e] if info else []
            files = sorted(p for p in attempt.iterdir()
                           if p.is_file() and p.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov"))
            if not files:
                raise SourceError("SIN_VIDEO")
            media = []
            for i, path in enumerate(files, 1):
                if path.stat().st_size > maximum:
                    raise SourceError("TAMANO")
                attrs = probe(path)
                if attrs["duration"] <= 0:
                    raise SourceError("INCOMPLETO")
                media.append({"path": str(path), "kind": "video", "_probe": attrs,
                              "label": f"Video {i}/{len(files)}"})
            first = entries[0] if entries else info
            return {
                "url": url,
                "author": info.get("uploader") or first.get("uploader"),
                "handle": info.get("uploader_id") or first.get("uploader_id"),
                "text": info.get("description") or first.get("description") or "",
                "media": media,
                "provider": source,
                "warnings": ["Se recuperó video; no se pudo comprobar si había fotos adicionales."],
            }
        except Exception as exc:
            trace.append(f"{source}:{reason_for(exc)}")
            shutil.rmtree(attempt, ignore_errors=True)
    raise SourceError("SIN_ARCHIVOS")


def probe(path: Path) -> dict:
    completed = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        check=True, capture_output=True, timeout=40,
    )
    data = json.loads(completed.stdout)
    stream = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    if not stream:
        raise BotProblem("El archivo obtenido no contiene una pista de video.")
    return {
        "width": int(stream.get("width") or 0), "height": int(stream.get("height") or 0),
        "duration": float(data.get("format", {}).get("duration") or stream.get("duration") or 0),
        "codec": stream.get("codec_name"),
    }


def split_video(path: Path, maximum: int, *, duration=None) -> list[Path]:
    """Split at keyframes without re-encoding. Check actual bytes of every part."""
    if path.stat().st_size <= maximum:
        return [path]
    if duration is None:
        duration = probe(path)["duration"]
    if duration <= 0:
        raise BotProblem("No se pudo medir la duración para dividir el video.")
    segment_time = max(0.25, duration * maximum / path.stat().st_size * 0.72)
    target = path.parent / (path.stem + "_partes")
    for _ in range(7):
        shutil.rmtree(target, ignore_errors=True)
        target.mkdir()
        subprocess.run(
            ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(path),
             "-map", "0:v:0", "-map", "0:a?", "-c", "copy", "-f", "segment",
             "-segment_time", f"{segment_time:.3f}", "-reset_timestamps", "1",
             "-segment_format", "mp4", "-segment_format_options", "movflags=+faststart",
             str(target / "parte_%03d.mp4")],
            check=True, capture_output=True, timeout=240,
        )
        parts = sorted(target.glob("parte_*.mp4"))
        if parts and all(0 < p.stat().st_size <= maximum for p in parts):
            if len(parts) > 80:
                raise BotProblem("El video requiere más de 80 partes; es demasiado grande para este bot.")
            return parts
        segment_time /= 2
    raise BotProblem(
        "No se pudo dividir este video dentro del límite de Telegram sin recomprimirlo. "
        "El bot no envió un archivo incompleto."
    )


def download(url: str, folder: Path, maximum: int, upload_limit: int, *, trace=None) -> dict:
    links = extract_links(url)
    if len(links) != 1:
        raise BotProblem("Envía un enlace válido a una publicación de X.")
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise BotProblem("Falta FFmpeg. En tu Mac ejecuta: brew install ffmpeg")
    folder.mkdir(parents=True, exist_ok=True)
    trace = [] if trace is None else trace
    try:
        post = fx_download(links[0], folder, maximum, trace=trace)
    except Exception as exc:
        if not isinstance(exc, SourceError):
            trace.append("fuentes:" + reason_for(exc))
        try:
            post = ytdlp_download(links[0], folder, maximum, trace=trace)
        except SourceError as final:
            raise BotProblem(failure_message(trace)) from final
    prepared, warnings = [], list(post.get("warnings") or [])
    for media in post["media"]:
        path = Path(media["path"])
        try:
            if media["kind"] == "photo":
                if path.stat().st_size > upload_limit:
                    raise BotProblem(f"{media['label']}: la imagen original supera los 49 MB.")
                prepared.append(media)
                continue
            original = media.pop("_probe", None) or probe(path)
            parts = split_video(path, upload_limit, duration=original["duration"])
            for number, part in enumerate(parts, 1):
                attributes = original if part == path else probe(part)
                label = media["label"]
                if len(parts) > 1:
                    label += f" · Parte {number}/{len(parts)} · sin recomprimir"
                prepared.append({**media, "path": str(part), "label": label, **attributes})
        except BotProblem as exc:
            trace.append("preparacion:" + reason_for(exc))
            warnings.append(str(exc))
        except Exception as exc:
            trace.append("preparacion:" + reason_for(exc))
            warnings.append(f"{media['label']}: no se pudo preparar el archivo para Telegram.")
    if not prepared:
        raise BotProblem("No se pudo preparar ningún archivo. " + " ".join(warnings))
    for i, media in enumerate(prepared, 1):
        # One simple sequence across all delivered attachments and split parts.
        media["label"] = f"({i}/{len(prepared)})"
    post["media"] = prepared
    post["warnings"] = warnings
    return post


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    parser.add_argument("--folder", type=Path, required=True)
    parser.add_argument("--maximum", type=int, default=600_000_000)
    parser.add_argument("--upload-limit", type=int, default=49_000_000)
    args = parser.parse_args()
    trace = []
    try:
        result = {"ok": True, "post": download(args.url, args.folder, args.maximum, args.upload_limit, trace=trace)}
    except BotProblem as exc:
        result = {"ok": False, "error": str(exc)}
    except Exception as exc:
        trace.append("proceso:" + reason_for(exc))
        result = {"ok": False, "error": failure_message(trace)}
    result["trace"] = list(dict.fromkeys(trace))[:12]
    args.folder.mkdir(parents=True, exist_ok=True)
    (args.folder / "resultado.json").write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
