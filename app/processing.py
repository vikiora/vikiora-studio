"""FFmpeg / FFprobe processing and thumbnail preparation."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from PIL import Image, ImageFilter, ImageStat


class ProcessingError(Exception):
    pass


def _run(cmd: list[str], timeout: int = 1800) -> subprocess.CompletedProcess:
    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                            errors="replace", timeout=timeout)
    except FileNotFoundError as e:
        raise ProcessingError(f"'{cmd[0]}' not found. Install FFmpeg or set FFMPEG_PATH / "
                              f"FFPROBE_PATH in .env") from e
    except subprocess.TimeoutExpired as e:
        raise ProcessingError(f"{cmd[0]} timed out") from e
    if cp.returncode != 0:
        raise ProcessingError(f"{Path(cmd[0]).name} failed: {(cp.stderr or '')[-600:]}")
    return cp


def probe(ffprobe: str, path: Path) -> dict:
    """Validate the file and return duration, size, fps and audio info."""
    if not path.exists() or path.stat().st_size == 0:
        raise ProcessingError(f"file missing or empty: {path}")
    cp = _run([ffprobe, "-v", "error", "-print_format", "json", "-show_format",
               "-show_streams", str(path)], timeout=120)
    data = json.loads(cp.stdout or "{}")
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if video is None:
        raise ProcessingError("no video stream found - the download may be corrupt")
    duration = float(data.get("format", {}).get("duration") or video.get("duration") or 0)
    if duration <= 0:
        raise ProcessingError("video has zero duration")
    num, _, den = (video.get("avg_frame_rate") or "0/1").partition("/")
    fps = float(num) / float(den) if den and float(den) else 0.0
    return {
        "width": int(video["width"]), "height": int(video["height"]),
        "duration": duration, "fps": round(fps, 3),
        "video_codec": video.get("codec_name"),
        "has_audio": audio is not None, "audio_codec": audio.get("codec_name") if audio else None,
        "size_bytes": path.stat().st_size,
    }


def _logo_xy(position: str, margin_expr: str) -> tuple[str, str]:
    m = margin_expr
    return {
        "top-left": (m, m),
        "top-right": (f"W-w-{m}", m),
        "bottom-left": (m, f"H-h-{m}"),
        "bottom-right": (f"W-w-{m}", f"H-h-{m}"),
    }.get(position, (m, m))


def _watermark_delogo_filter(width: int, height: int) -> str:
    """Return an FFmpeg delogo filter covering the bottom-right NotebookLM watermark."""
    if width < height:  # vertical (9:16 Shorts)
        x = int(width * 0.70)
        y = int(height * 0.95)
        w = int(width * 0.28)
        h = int(height * 0.042)
    else:               # landscape / square (16:9)
        x = int(width * 0.82)
        y = int(height * 0.92)
        w = int(width * 0.16)
        h = int(height * 0.065)
    x = max(1, min(x, width - 6))
    y = max(1, min(y, height - 6))
    w = max(4, min(w, width - x - 2))
    h = max(4, min(h, height - y - 2))
    return f"delogo=x={x}:y={y}:w={w}:h={h}"


def process_video(
    *, ffmpeg: str, ffprobe: str, src: Path, dst: Path,
    trim_end_seconds: float = 0.0, remove_watermark: bool = False,
    logo_path: str = "", logo_position: str = "top-left",
    logo_width_fraction: float = 0.12, logo_opacity: float = 0.9,
    logo_margin_fraction: float = 0.04,
) -> dict:
    """Trim the end, remove corner watermark, and/or overlay the logo.
    The original file is never modified. Resolution and aspect ratio are kept."""
    info = probe(ffprobe, src)
    dst.parent.mkdir(parents=True, exist_ok=True)

    keep = info["duration"] - trim_end_seconds if trim_end_seconds > 0 else None
    if keep is not None and keep < 1:
        raise ProcessingError(f"TRIM_END_SECONDS={trim_end_seconds} would leave under 1 second "
                              f"of a {info['duration']:.1f}s video")
    use_logo = bool(logo_path) and Path(logo_path).is_file()
    if logo_path and not use_logo:
        raise ProcessingError(f"logo file not found: {logo_path}")

    if keep is None and not use_logo and not remove_watermark:
        cmd = [ffmpeg, "-y", "-i", str(src), "-c", "copy", "-movflags", "+faststart", str(dst)]
    else:
        cmd = [ffmpeg, "-y", "-i", str(src)]
        delogo = _watermark_delogo_filter(info["width"], info["height"]) if remove_watermark else ""
        if use_logo:
            cmd += ["-i", logo_path]
            logo_w = max(16, int(info["width"] * logo_width_fraction))
            margin = max(2, int(info["width"] * logo_margin_fraction))
            x, y = _logo_xy(logo_position, str(margin))
            opacity = min(1.0, max(0.05, logo_opacity))
            base = f"[0:v]{delogo}[bg];" if delogo else ""
            bg_ref = "[bg]" if delogo else "[0:v]"
            cmd += ["-filter_complex",
                    f"{base}[1:v]scale={logo_w}:-1,format=rgba,colorchannelmixer=aa={opacity}[lg];"
                    f"{bg_ref}[lg]overlay={x}:{y}:format=auto,format=yuv420p[v]",
                    "-map", "[v]", "-map", "0:a?"]
        elif delogo:
            cmd += ["-vf", f"{delogo},format=yuv420p"]
        if keep is not None:
            cmd += ["-t", f"{keep:.3f}"]
        cmd += ["-c:v", "libx264", "-crf", "18", "-preset", "medium", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(dst)]
    _run(cmd)
    out_info = probe(ffprobe, dst)
    if (out_info["width"], out_info["height"]) != (info["width"], info["height"]):
        raise ProcessingError("output resolution changed unexpectedly")
    return out_info


def _sharpness(img: Image.Image) -> float:
    g = img.convert("L").resize((320, int(320 * img.height / img.width)))
    return ImageStat.Stat(g.filter(ImageFilter.FIND_EDGES)).var[0]


def make_thumbnail(*, ffmpeg: str, video: Path, duration: float, out_dir: Path,
                   stem: str) -> tuple[Path, list[Path]]:
    """Extract candidate frames, pick the sharpest as the thumbnail (JPEG under 2 MB).
    Returns (chosen_thumbnail, all_candidates) so you can pick another in review."""
    out_dir.mkdir(parents=True, exist_ok=True)
    candidates: list[Path] = []
    for i, frac in enumerate((0.15, 0.3, 0.45, 0.6, 0.75)):
        p = out_dir / f"{stem}_frame{i + 1}.jpg"
        _run([ffmpeg, "-y", "-ss", f"{duration * frac:.2f}", "-i", str(video),
              "-frames:v", "1", "-q:v", "2", str(p)], timeout=120)
        if p.exists() and p.stat().st_size > 0:
            candidates.append(p)
    if not candidates:
        raise ProcessingError("could not extract any thumbnail frames")
    best = max(candidates, key=lambda p: _sharpness(Image.open(p)))
    final = out_dir / f"{stem}_thumbnail.jpg"
    img = Image.open(best).convert("RGB")
    quality = 92
    while True:
        img.save(final, "JPEG", quality=quality, optimize=True)
        if final.stat().st_size <= 1_900_000 or quality <= 50:
            break
        quality -= 8
    return final, candidates
