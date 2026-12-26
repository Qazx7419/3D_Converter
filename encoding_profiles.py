"""FFmpeg command profiles ported from the user's four reference BAT files.

The TAB->SBS QSV profile is a derived profile: it keeps the exact TAB geometry
filter from the NVENC BAT and applies the Intel QSV encoder/rate-control settings
from the Intel BAT. Its split/crop/scale/hstack geometry filters use system-memory
frames; QSV performs the final H.264 encoding.

The Full SBS -> Half SBS QSV profile uses a fully hardware-resident Intel path:
HEVC QSV decode -> vpp_qsv scaling -> H.264 QSV encode. This path was verified
with the user's Intel Iris Xe / oneVPL setup using a 10-bit HEVC source.

The Full SBS -> Half SBS and Half SBS -> Full SBS profiles support NVIDIA CUDA
and Intel QSV VPP scaling. Half SBS -> Full SBS crops the left and right eyes
independently before upscaling, preventing interpolation across the stereo seam.

The Half TAB -> Half SBS NVENC profile crops the two views as hardware-frame
metadata, scales both views with scale_cuda, and joins them with overlay_cuda.
The QSV profile uses Intel VPP and hstack_qsv to join QSV surfaces. If required
filters are absent, the command builder keeps a compatible software geometry
fallback for that encoder.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional
import math
import re
import shutil
import subprocess
from functools import lru_cache

Encoder = Literal["nvenc", "qsv"]
Operation = Literal[
    "remux_2d_to_ts",
    "full_sbs_to_half_sbs",
    "half_tab_to_half_sbs",
    "half_sbs_to_full_sbs",
    "full_sbs_to_anaglyph",
    "half_sbs_to_anaglyph",
    "half_tab_to_anaglyph",
]
QualityMode = Literal["auto", "vbr_mbps", "vbr_mbytes", "target_size", "quality", "cbr_mbps"]
ScalingMode = Literal["auto", "gpu", "cpu"]
AnaglyphMode = Literal[
    "arcd", "arcc", "arch", "arcg",  # red-cyan (FFmpeg stereo3d)
    "agmd", "agmc", "agmh", "agmg",  # green-magenta
]


@dataclass(frozen=True)
class SourceInfo:
    height: int
    bitrate_bps: int
    duration_seconds: float
    width: int = 0


@dataclass(frozen=True)
class QualitySettings:
    mode: QualityMode = "auto"
    value: Optional[float] = None
    preset: Optional[str] = None


@dataclass(frozen=True)
class ConversionSettings:
    input_path: str
    operation: Operation
    encoder: Optional[Encoder] = None
    container: str = "ts"
    audio_mode: str = "ac3"  # ac3 | copy
    quality: QualitySettings = QualitySettings()
    test_duration_seconds: Optional[int] = None
    test_start_seconds: Optional[int] = None
    output_path: Optional[str] = None
    ffmpeg_path: Optional[str] = None
    scaling_mode: ScalingMode = "auto"  # auto = GPU when available; gpu = require GPU; cpu = software Lanczos
    fps: Optional[float] = None  # None = keep source rate; otherwise target FPS (e.g. 24, 25, 30, 60)
    anaglyph_mode: AnaglyphMode = "arcd"  # Dubois red-cyan by default


@dataclass(frozen=True)
class ConversionPlan:
    command: list[str]
    output_path: str
    operation: str
    encoder: str
    summary: str


class ProfileError(ValueError):
    """Raised when the selected profile/settings are inconsistent."""



def _anaglyph_stereo_in(operation: Operation) -> str:
    """Map converter operation to FFmpeg stereo3d input layout code."""
    mapping = {
        "full_sbs_to_anaglyph": "sbsl",   # full side-by-side, left first
        "half_sbs_to_anaglyph": "sbs2l",  # half side-by-side, left first
        "half_tab_to_anaglyph": "ab2l",   # half over-under / top-bottom, top=left
    }
    code = mapping.get(operation)
    if not code:
        raise ProfileError(f"Операция не является конвертацией в анаглиф: {operation}")
    return code


def _anaglyph_filter(operation: Operation, mode: str, pixel_format: str = "yuv420p") -> str:
    """Build stereo3d filter: packed stereo -> monoscopic anaglyph frame."""
    mode = (mode or "arcd").strip().lower()
    if mode not in ANAGLYPH_MODE_LABELS:
        raise ProfileError(
            f"Неизвестный режим анаглифа: {mode}. "
            f"Доступны: {', '.join(ANAGLYPH_MODE_LABELS)}"
        )
    stereo_in = _anaglyph_stereo_in(operation)
    # stereo3d outputs a single 2D frame; force encoder-friendly pixel format.
    return f"stereo3d={stereo_in}:{mode},format={pixel_format}"

def _normalize_fps(fps: Optional[float]) -> Optional[float]:
    """Return a positive FPS value or None to keep the source rate."""
    if fps is None:
        return None
    value = float(fps)
    if value <= 0:
        raise ProfileError("Частота кадров должна быть больше нуля.")
    if value > 120:
        raise ProfileError("Частота кадров выше 120 fps не поддерживается.")
    return value


def _append_output_fps(command: list[str], fps: Optional[float]) -> list[str]:
    """Insert -r before the final output path when a target FPS is requested."""
    target = _normalize_fps(fps)
    if target is None:
        return command
    if not command:
        return command
    # command ends with ... -y output
    output = command[-1]
    body = command[:-1]
    if body and body[-1] == "-y":
        body = body[:-1]
        return body + ["-r", f"{target:g}", "-y", output]
    return body + ["-r", f"{target:g}", output]


def _fps_summary(fps: Optional[float]) -> str:
    target = _normalize_fps(fps)
    if target is None:
        return "FPS source"
    return f"FPS {target:g}"



@lru_cache(maxsize=16)
def _ffmpeg_supports_filter(ffmpeg_path: str, filter_name: str) -> bool:
    """Check whether the selected FFmpeg build exposes a named video filter.

    The result is cached because FFmpeg's filter list does not change while
    the application is running. A failed probe returns False so the caller
    can choose a compatible fallback instead of breaking conversion.
    """
    try:
        result = subprocess.run(
            [ffmpeg_path, "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return False

    filter_output = f"{result.stdout or ''}\n{result.stderr or ''}"
    for line in filter_output.splitlines():
        fields = line.strip().split()
        if len(fields) >= 2 and fields[1] == filter_name:
            return True
    return False


OPERATION_LABELS = {
    "remux_2d_to_ts": "2D → TS/MP4 (перепаковка или перекодирование)",
    "full_sbs_to_half_sbs": "Full SBS → Half SBS",
    "half_tab_to_half_sbs": "Half TAB → Half SBS",
    "half_sbs_to_full_sbs": "Half SBS → Full SBS",
    "full_sbs_to_anaglyph": "Full SBS → Анаглиф",
    "half_sbs_to_anaglyph": "Half SBS → Анаглиф",
    "half_tab_to_anaglyph": "Half TAB → Анаглиф",
}

ANAGLYPH_MODE_LABELS = {
    "arcd": "Red-Cyan Dubois (рекомендуется)",
    "arcc": "Red-Cyan Color",
    "arch": "Red-Cyan Half-Color",
    "arcg": "Red-Cyan Gray",
    "agmd": "Green-Magenta Dubois",
    "agmc": "Green-Magenta Color",
    "agmh": "Green-Magenta Half-Color",
    "agmg": "Green-Magenta Gray",
}


def _validate_positive(value: Optional[float], label: str) -> float:
    if value is None or not math.isfinite(float(value)) or float(value) <= 0:
        raise ProfileError(f"Укажите положительное значение для параметра «{label}».")
    return float(value)


def _auto_quality_args(encoder: Encoder, source: SourceInfo) -> tuple[list[str], str, str]:
    """Return codec-specific auto-quality args, preset, and explanation.

    Thresholds and values mirror the AUTO_MAGIC branches in the source BATs.
    """
    high_source = source.height > 1080 or int(source.bitrate_bps / 1_000_000) >= 20
    if encoder == "nvenc":
        cq, preset = (19, "p6") if high_source else (21, "p5")
        reason = "высокое разрешение/битрейт" if high_source else "стандартный HD/Full HD"
        return ["-rc", "vbr", "-cq", str(cq), "-b:v", "0"], preset, f"CQ {cq}, preset {preset}; {reason}"

    global_quality = 15 if high_source else 16
    reason = "высокое разрешение/битрейт" if high_source else "стандартный HD/Full HD"
    return ["-global_quality", str(global_quality)], "slower", f"global_quality {global_quality}, preset slower; {reason}"


def _rate_control_args(encoder: Encoder, quality: QualitySettings, source: SourceInfo) -> tuple[list[str], str, str]:
    mode = quality.mode
    if mode == "auto":
        return _auto_quality_args(encoder, source)

    if mode == "quality":
        default = 21 if encoder == "nvenc" else 16
        value = int(round(_validate_positive(quality.value if quality.value is not None else default, "CQ / ICQ")))
        if encoder == "nvenc":
            if not 15 <= value <= 28:
                raise ProfileError("Для NVENC значение CQ должно быть от 15 до 28 (как в BAT-файле).")
            return ["-rc", "vbr", "-cq", str(value), "-b:v", "0"], quality.preset or "p5", f"NVENC CQ {value}"
        if not 1 <= value <= 51:
            raise ProfileError("Для Intel QSV значение global_quality должно быть от 1 до 51.")
        return ["-global_quality", str(value)], quality.preset or "slower", f"QSV global_quality {value}"

    if mode == "vbr_mbps":
        mbps = _validate_positive(quality.value, "Mbps")
        bitrate_k = max(1, int(round(mbps * 1000)))
    elif mode == "vbr_mbytes":
        mbytes_per_second = _validate_positive(quality.value, "MB/s")
        bitrate_k = max(1, int(round(mbytes_per_second * 8 * 1000)))
    elif mode == "target_size":
        target_mb = _validate_positive(quality.value, "Размер файла (МБ)")
        if source.duration_seconds <= 0:
            raise ProfileError("Не удалось определить длительность для расчёта битрейта по размеру файла.")
        # This is the formula used in the BAT scripts: MB * 8192 / seconds.
        bitrate_k = max(1, int((target_mb * 8192) / source.duration_seconds))
    elif mode == "cbr_mbps":
        mbps = _validate_positive(quality.value, "CBR Mbps")
        bitrate_k = max(1, int(round(mbps * 1000)))
    else:
        raise ProfileError(f"Неизвестный режим качества: {mode}")

    if mode == "cbr_mbps":
        args = ["-b:v", f"{bitrate_k}k", "-maxrate", f"{bitrate_k}k",
                "-minrate", f"{bitrate_k}k", "-bufsize", f"{bitrate_k}k"]
        if encoder == "nvenc":
            args = ["-rc", "cbr", *args]
        return args, quality.preset or ("p5" if encoder == "nvenc" else "slower"), f"CBR {bitrate_k} kbit/s"

    maxrate_k = bitrate_k + bitrate_k // 2
    bufsize_k = maxrate_k * 2
    args = ["-b:v", f"{bitrate_k}k", "-maxrate", f"{maxrate_k}k", "-bufsize", f"{bufsize_k}k"]
    if encoder == "nvenc":
        args = ["-rc", "vbr", *args]
    else:
        # The Intel BAT uses extbrc=1 for its dynamic VBR/target-size mode.
        args.append("-extbrc")
        args.append("1")
    return args, quality.preset or ("p5" if encoder == "nvenc" else "slower"), f"VBR {bitrate_k} kbit/s (max {maxrate_k} kbit/s)"


def _validate_preset(encoder: Encoder, preset: str) -> str:
    value = preset.strip().lower()
    if encoder == "nvenc":
        allowed = {f"p{i}" for i in range(1, 8)}
    else:
        allowed = {"veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"}
    if value not in allowed:
        raise ProfileError(
            "Неверный пресет. Для NVENC доступны p1–p7; для QSV: "
            "veryfast, faster, fast, medium, slow, slower, veryslow."
        )
    return value


def _filter_for(
    operation: Operation,
    encoder: Encoder,
    *,
    use_cuda_scale: bool = False,
    use_qsv_scale: bool = False,
    source_width: int = 0,
    source_height: int = 0,
) -> str:
    if operation == "full_sbs_to_half_sbs":
        # Full SBS -> Half SBS downsizes the packed frame horizontally.
        input_width = int(source_width or 3840)
        input_height = int(source_height or 1080)
        output_width = max(2, input_width // 2)
        output_height = max(2, input_height)

        if encoder == "qsv":
            if use_qsv_scale:
                # Intel VPP keeps decoded frames on QSV surfaces.
                return f"vpp_qsv=w={output_width}:h={output_height}:format=nv12"
            return f"scale={output_width}:{output_height}:flags=lanczos,format=nv12"
        if use_cuda_scale:
            # NVIDIA CUDA path: CUDA decode -> scale_cuda -> NVENC.
            return f"scale_cuda={output_width}:{output_height}:interp_algo=lanczos:format=nv12"
        return f"scale={output_width}:{output_height}:flags=lanczos,format=yuv420p"

    if operation == "half_tab_to_half_sbs":
        pixel_format = "yuv420p" if encoder == "nvenc" else "nv12"
        # Compatibility / explicitly software geometry graph.
        return (
            "split[top][bottom];"
            "[top]crop=iw:ih/2:0:0,scale=960:1080:flags=lanczos[left];"
            "[bottom]crop=iw:ih/2:0:ih/2,scale=960:1080:flags=lanczos[right];"
            f"[left][right]hstack,setsar=1:1,format={pixel_format}"
        )
    raise ProfileError(f"Для операции {operation} фильтр видео не требуется или не поддерживается.")


def _cuda_half_tab_filter_graph() -> str:
    """Crop/scale both OU views and join them without downloading CUDA frames."""
    return (
        "[0:v]split=3[base_src][top_src][bottom_src];"
        "[base_src]scale_cuda=1920:1080:format=nv12[canvas];"
        "[top_src]crop=iw:ih/2:0:0,"
        "scale_cuda=960:1080:interp_algo=lanczos:format=nv12[top_eye];"
        "[bottom_src]crop=iw:ih/2:0:ih/2,"
        "scale_cuda=960:1080:interp_algo=lanczos:format=nv12[bottom_eye];"
        "[canvas][top_eye]overlay_cuda=x=0:y=0[tmp];"
        "[tmp][bottom_eye]overlay_cuda=x=960:y=0[vout]"
    )


def _qsv_half_tab_filter_graph() -> str:
    """Crop/scale both OU views with Intel VPP and join QSV surfaces."""
    return (
        "[0:v]split=2[top_src][bottom_src];"
        "[top_src]vpp_qsv=cw=iw:ch=ih/2:cx=0:cy=0:"
        "w=960:h=1080:format=nv12[top_eye];"
        "[bottom_src]vpp_qsv=cw=iw:ch=ih/2:cx=0:cy=ih/2:"
        "w=960:h=1080:format=nv12[bottom_eye];"
        "[top_eye][bottom_eye]hstack_qsv=inputs=2:height=1080[vout]"
    )


def _cuda_half_sbs_to_full_filter_graph(source_width: int, source_height: int) -> str:
    """Upscale each SBS eye independently and join CUDA surfaces without eye bleed."""
    eye_width = max(2, int(source_width))
    eye_height = max(2, int(source_height))
    output_width = eye_width * 2
    return (
        "[0:v]split=3[base_src][left_src][right_src];"
        f"[base_src]scale_cuda={output_width}:{eye_height}:format=nv12[canvas];"
        "[left_src]crop=iw/2:ih:0:0,"
        f"scale_cuda={eye_width}:{eye_height}:interp_algo=lanczos:format=nv12[left_eye];"
        "[right_src]crop=iw/2:ih:iw/2:0,"
        f"scale_cuda={eye_width}:{eye_height}:interp_algo=lanczos:format=nv12[right_eye];"
        "[canvas][left_eye]overlay_cuda=x=0:y=0[tmp];"
        f"[tmp][right_eye]overlay_cuda=x={eye_width}:y=0[vout]"
    )


def _qsv_half_sbs_to_full_filter_graph(source_width: int, source_height: int) -> str:
    """Crop and upscale both SBS eyes with Intel VPP, then join QSV surfaces."""
    eye_width = max(2, int(source_width))
    eye_height = max(2, int(source_height))
    return (
        "[0:v]split=2[left_src][right_src];"
        "[left_src]vpp_qsv=cw=iw/2:ch=ih:cx=0:cy=0:"
        f"w={eye_width}:h={eye_height}:format=nv12[left_eye];"
        "[right_src]vpp_qsv=cw=iw/2:ch=ih:cx=iw/2:cy=0:"
        f"w={eye_width}:h={eye_height}:format=nv12[right_eye];"
        f"[left_eye][right_eye]hstack_qsv=inputs=2:height={eye_height}[vout]"
    )


def _cpu_half_sbs_to_full_filter_graph(
    source_width: int, source_height: int, pixel_format: str
) -> str:
    """Upscale left and right eyes separately to prevent Lanczos bleed across the seam."""
    eye_width = max(2, int(source_width))
    eye_height = max(2, int(source_height))
    return (
        "[0:v]split=2[left_src][right_src];"
        "[left_src]crop=iw/2:ih:0:0,"
        f"scale={eye_width}:{eye_height}:flags=lanczos[left_eye];"
        "[right_src]crop=iw/2:ih:iw/2:0,"
        f"scale={eye_width}:{eye_height}:flags=lanczos[right_eye];"
        f"[left_eye][right_eye]hstack=inputs=2,setsar=1:1,format={pixel_format}[vout]"
    )


def _output_stem_for_sbs(source: Path) -> str:
    """Remove a trailing source-layout marker before adding the target layout.

    Examples:
      video_Full_SBS.mkv -> video_Half_SBS.ts
      movie_Half_SBS.mkv -> movie_Full_SBS.ts
      movie-HalfTAB.mkv  -> movie_Half_SBS.ts

    Descriptive names where the layout marker is not a trailing token are kept
    intact, avoiding accidental removal of meaningful title text.
    """
    stem = source.stem
    layout_suffix = re.compile(
        r"(?i)(?:[_ .-]+(?:3d[_ .-]+)?(?:full|half)[_ .-]*(?:sbs|tab|ou|tb))$"
    )
    cleaned = layout_suffix.sub("", stem).rstrip(" _.-")
    return cleaned or stem


def _default_output_path(settings: ConversionSettings) -> str:
    source = Path(settings.input_path)
    if settings.operation == "remux_2d_to_ts":
        ext = (settings.container or "ts").lower()
        if ext not in ("mp4", "ts"):
            ext = "ts"
        return str(source.with_name(f"{source.stem}_Remux.{ext}"))

    ext = settings.container.lower()
    if settings.operation in ("full_sbs_to_half_sbs", "half_tab_to_half_sbs"):
        # Output naming describes the resulting stereoscopic layout only;
        # encoder choice (NVENC/QSV) must not alter the filename.
        output_stem = _output_stem_for_sbs(source)
        return str(source.with_name(f"{output_stem}_Half_SBS.{ext}"))

    if settings.operation == "half_sbs_to_full_sbs":
        output_stem = _output_stem_for_sbs(source)
        return str(source.with_name(f"{output_stem}_Full_SBS.{ext}"))

    if settings.operation in (
        "full_sbs_to_anaglyph", "half_sbs_to_anaglyph", "half_tab_to_anaglyph"
    ):
        output_stem = _output_stem_for_sbs(source)
        return str(source.with_name(f"{output_stem}_Anaglyph.{ext}"))

    raise ProfileError(f"Неизвестная операция для формирования имени файла: {settings.operation}")


def build_conversion_plan(settings: ConversionSettings, source: SourceInfo) -> ConversionPlan:
    """Build a safely-quoted argv list for FFmpeg. No shell is used."""
    ffmpeg = settings.ffmpeg_path or shutil.which("ffmpeg")
    if not ffmpeg:
        raise ProfileError("FFmpeg не найден в PATH.")

    input_path = str(Path(settings.input_path))
    if not Path(input_path).is_file():
        raise ProfileError(f"Исходный файл не найден: {input_path}")

    # 2D path: pure remux (video copy) OR hardware re-encode to TS/MP4.
    # - encoder is None  -> stream copy (no quality/preset applied)
    # - encoder nvenc/qsv -> full rate-control path, no stereo geometry filters
    if settings.operation == "remux_2d_to_ts":
        container = (settings.container or "ts").lower()
        if container not in ("mp4", "ts"):
            raise ProfileError("Для 2D доступны только контейнеры MP4 и MPEG-TS.")
        if settings.audio_mode not in ("ac3", "copy"):
            raise ProfileError("Неизвестный режим аудио. Используйте AC3 448k или Copy.")

        output = settings.output_path or _default_output_path(settings)
        command = [ffmpeg, "-hide_banner", "-loglevel", "error"]
        if settings.test_start_seconds is not None:
            if settings.test_start_seconds < 0:
                raise ProfileError("Время начала тестового фрагмента не может быть отрицательным.")
            if settings.test_start_seconds:
                command += ["-ss", str(int(settings.test_start_seconds))]

        # ---- Pure remux (no video re-encode) ----
        if settings.encoder is None:
            command += [
                "-i", input_path,
                "-map", "0:v:0",
                "-map", "0:a?",
                "-map", "0:s?",
                "-c:v", "copy",
                "-map_metadata", "0",
                "-map_chapters", "0",
            ]
            if settings.audio_mode == "ac3":
                command += ["-c:a", "ac3", "-b:a", "448k"]
            else:
                command += ["-c:a", "copy"]
            if container == "mp4":
                command += ["-c:s", "mov_text", "-brand", "mp42", "-movflags", "+faststart"]
            else:
                command += ["-c:s", "copy"]
            if settings.test_duration_seconds is not None:
                if settings.test_duration_seconds <= 0:
                    raise ProfileError("Длительность тестового фрагмента должна быть больше нуля.")
                command += ["-t", str(int(settings.test_duration_seconds))]
            command += ["-progress", "pipe:1", "-nostats", "-y", output]
            if _normalize_fps(settings.fps) is not None:
                raise ProfileError(
                    "Смена FPS невозможна при stream copy. Выберите режим качества "
                    "VBR/CQ/CBR (не «Авто Magic»), чтобы включить перекодирование."
                )
            audio_summary = "audio AC3 448 kbps" if settings.audio_mode == "ac3" else "audio copy"
            return ConversionPlan(
                command, output, settings.operation, "copy",
                f"Video copy; {audio_summary}; {container.upper()} remux; {_fps_summary(settings.fps)}",
            )

        # ---- Hardware re-encode (NVENC / QSV), plain 2D, no stereo filters ----
        if settings.encoder not in ("nvenc", "qsv"):
            raise ProfileError("Для перекодирования 2D выберите NVIDIA NVENC или Intel QSV.")

        quality_args, default_preset, quality_description = _rate_control_args(
            settings.encoder, settings.quality, source
        )
        preset = _validate_preset(settings.encoder, settings.quality.preset or default_preset)

        if settings.encoder == "nvenc":
            command += ["-hwaccel", "nvdec"]
        # QSV: let the encoder pull system memory frames; geometry is identity.

        command += ["-i", input_path]
        command += [
            "-map", "0:v:0",
            "-map", "0:a?",
            "-map", "0:s?",
        ]
        if settings.encoder == "nvenc":
            command += ["-c:v", "h264_nvenc", "-preset", preset, "-tune", "hq"]
        else:
            command += ["-c:v", "h264_qsv", "-preset", preset]
        command += quality_args
        command += ["-profile:v", "high"]

        if settings.audio_mode == "ac3":
            command += ["-c:a", "ac3", "-b:a", "448k"]
        else:
            command += ["-c:a", "copy"]

        if container == "mp4":
            command += ["-c:s", "mov_text", "-brand", "mp42", "-movflags", "+faststart"]
        else:
            command += ["-c:s", "copy"]

        if settings.test_duration_seconds is not None:
            if settings.test_duration_seconds <= 0:
                raise ProfileError("Длительность тестового фрагмента должна быть больше нуля.")
            command += ["-t", str(int(settings.test_duration_seconds))]

        command += ["-progress", "pipe:1", "-nostats", "-y", output]
        command = _append_output_fps(command, settings.fps)
        encoder_name = "NVIDIA NVENC" if settings.encoder == "nvenc" else "Intel Quick Sync Video (QSV)"
        audio_summary = "audio AC3 448 kbps" if settings.audio_mode == "ac3" else "audio copy"
        return ConversionPlan(
            command, output, settings.operation, encoder_name,
            f"2D re-encode; {encoder_name}; {quality_description}; "
            f"{audio_summary}; {container.upper()}; {_fps_summary(settings.fps)}",
        )

    is_anaglyph = settings.operation in (
        "full_sbs_to_anaglyph", "half_sbs_to_anaglyph", "half_tab_to_anaglyph"
    )
    if settings.operation not in (
        "full_sbs_to_half_sbs", "half_tab_to_half_sbs", "half_sbs_to_full_sbs",
        "full_sbs_to_anaglyph", "half_sbs_to_anaglyph", "half_tab_to_anaglyph",
    ):
        raise ProfileError(f"Неизвестная операция: {settings.operation}")
    if settings.encoder not in ("nvenc", "qsv"):
        raise ProfileError("Для этих профилей выберите проверенный NVIDIA NVENC или Intel QSV.")
    container = settings.container.lower()
    if container not in ("mp4", "ts"):
        raise ProfileError("Доступны только контейнеры MP4 и MPEG-TS.")
    if settings.audio_mode not in ("ac3", "copy"):
        raise ProfileError("Неизвестный режим аудио. Используйте AC3 448k или Copy.")

    quality_args, default_preset, quality_description = _rate_control_args(settings.encoder, settings.quality, source)
    preset = _validate_preset(settings.encoder, settings.quality.preset or default_preset)
    output = settings.output_path or _default_output_path(settings)

    command = [ffmpeg, "-hide_banner", "-loglevel", "error"]
    is_full_sbs = settings.operation == "full_sbs_to_half_sbs"
    is_half_tab = settings.operation == "half_tab_to_half_sbs"
    is_half_sbs = settings.operation == "half_sbs_to_full_sbs"

    # ---- Anaglyph path: stereo3d on system memory, then NVENC/QSV encode ----
    if is_anaglyph:
        if settings.encoder == "nvenc":
            command += ["-hwaccel", "nvdec"]
        # QSV: decode in system memory, stereo3d is a pure software filter.
        if settings.test_start_seconds is not None:
            if settings.test_start_seconds < 0:
                raise ProfileError("Время начала тестового фрагмента не может быть отрицательным.")
            if settings.test_start_seconds:
                command += ["-ss", str(int(settings.test_start_seconds))]
        pixel_format = "yuv420p" if settings.encoder == "nvenc" else "nv12"
        vf = _anaglyph_filter(settings.operation, settings.anaglyph_mode, pixel_format)
        command += [
            "-i", input_path,
            "-map", "0:v:0", "-map", "0:a?", "-map", "0:s?",
            "-vf", vf,
        ]
        if settings.encoder == "nvenc":
            command += ["-c:v", "h264_nvenc", "-preset", preset, "-tune", "hq"]
        else:
            command += ["-c:v", "h264_qsv", "-preset", preset]
        command += quality_args
        command += ["-profile:v", "high"]
        # Anaglyph is monoscopic 2D — no stereo_mode metadata.
        if settings.audio_mode == "ac3":
            command += ["-c:a", "ac3", "-b:a", "448k"]
        else:
            command += ["-c:a", "copy"]
        if container == "mp4":
            command += ["-c:s", "mov_text", "-brand", "mp42", "-movflags", "+faststart"]
        else:
            command += ["-c:s", "copy"]
        if settings.test_duration_seconds is not None:
            if settings.test_duration_seconds <= 0:
                raise ProfileError("Длительность тестового фрагмента должна быть больше нуля.")
            command += ["-t", str(int(settings.test_duration_seconds))]
        command += ["-progress", "pipe:1", "-nostats", "-y", output]
        command = _append_output_fps(command, settings.fps)
        encoder_name = "NVIDIA NVENC" if settings.encoder == "nvenc" else "Intel Quick Sync Video (QSV)"
        mode_label = ANAGLYPH_MODE_LABELS.get(settings.anaglyph_mode, settings.anaglyph_mode)
        return ConversionPlan(
            command, output, settings.operation, encoder_name,
            f"{OPERATION_LABELS[settings.operation]}; {encoder_name}; "
            f"stereo3d → {mode_label}; {quality_description}; {container.upper()}; "
            f"{_fps_summary(settings.fps)}",
        )


    scaling_mode = str(settings.scaling_mode or "auto").strip().lower()
    if scaling_mode not in {"auto", "gpu", "cpu"}:
        raise ProfileError("Неизвестный режим масштабирования. Выберите Авто (GPU), GPU или CPU.")

    wants_gpu_scaling = scaling_mode in {"auto", "gpu"}
    use_cuda_scale = (
        wants_gpu_scaling and settings.encoder == "nvenc" and is_full_sbs
        and _ffmpeg_supports_filter(ffmpeg, "scale_cuda")
    )
    use_cuda_tab = (
        wants_gpu_scaling and settings.encoder == "nvenc" and is_half_tab
        and _ffmpeg_supports_filter(ffmpeg, "scale_cuda")
        and _ffmpeg_supports_filter(ffmpeg, "overlay_cuda")
    )
    use_qsv_scale = (
        wants_gpu_scaling and settings.encoder == "qsv" and is_full_sbs
        and _ffmpeg_supports_filter(ffmpeg, "vpp_qsv")
    )
    use_qsv_tab = (
        wants_gpu_scaling and settings.encoder == "qsv" and is_half_tab
        and _ffmpeg_supports_filter(ffmpeg, "vpp_qsv")
        and _ffmpeg_supports_filter(ffmpeg, "hstack_qsv")
    )
    # Half SBS -> Full SBS deliberately uses one shared software geometry path.
    # CUDA crop/overlay and QSV VPP paths produced wrong eye packing on many
    # FFmpeg builds (classic symptom: four panels L|R|L|R). Keep hardware
    # encode (NVENC/QSV) + NVDEC/QSV decode where possible, but always crop,
    # upscale and hstack on CPU with Lanczos for this operation.
    use_cuda_upscale = False
    use_qsv_upscale = False
    hardware_scaling_available = any((
        use_cuda_scale, use_cuda_tab, use_qsv_scale, use_qsv_tab,
        use_cuda_upscale, use_qsv_upscale,
    ))

    # Forced GPU must not block Half SBS -> Full SBS: geometry is intentionally
    # software, while NVENC/QSV still does the heavy encode work on the GPU.
    if scaling_mode == "gpu" and not hardware_scaling_available and not is_half_sbs:
        if settings.encoder == "nvenc":
            required_filters = "scale_cuda и overlay_cuda" if is_half_tab else "scale_cuda"
        else:
            required_filters = "vpp_qsv и hstack_qsv" if is_half_tab else "vpp_qsv"
        raise ProfileError(
            "Принудительное GPU-масштабирование недоступно для выбранной операции. "
            f"В установленной сборке FFmpeg необходимы фильтры: {required_filters}. "
            "Выберите «Авто (GPU)» для автоматического перехода на CPU или «CPU» вручную."
        )

    if use_cuda_scale or use_cuda_tab or use_cuda_upscale:
        # Keep NVDEC output in CUDA memory through scaling and composition.
        command += ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
    elif settings.encoder == "nvenc":
        # NVDEC may still decode in hardware; only scaling is forced to CPU.
        command += ["-hwaccel", "nvdec"]
    elif use_qsv_scale or use_qsv_tab or use_qsv_upscale:
        # QSV decode -> Intel VPP -> QSV encode; keep frames on QSV surfaces.
        command += ["-hwaccel", "qsv", "-hwaccel_output_format", "qsv"]
    # CPU mode (or Auto fallback) keeps frames in system memory for Lanczos.

    if settings.test_start_seconds is not None:
        if settings.test_start_seconds < 0:
            raise ProfileError("Время начала тестового фрагмента не может быть отрицательным.")
        if settings.test_start_seconds:
            command += ["-ss", str(int(settings.test_start_seconds))]
    command += ["-i", input_path]
    if use_cuda_tab:
        command += [
            "-filter_complex", _cuda_half_tab_filter_graph(),
            "-map", "[vout]", "-map", "0:a?", "-map", "0:s?",
        ]
    elif use_qsv_tab:
        command += [
            "-filter_complex", _qsv_half_tab_filter_graph(),
            "-map", "[vout]", "-map", "0:a?", "-map", "0:s?",
        ]
    elif is_half_sbs:
        source_width = int(source.width or 1920)
        source_height = int(source.height or 1080)
        if use_cuda_upscale:
            video_graph = _cuda_half_sbs_to_full_filter_graph(source_width, source_height)
        elif use_qsv_upscale:
            video_graph = _qsv_half_sbs_to_full_filter_graph(source_width, source_height)
        else:
            pixel_format = "yuv420p" if settings.encoder == "nvenc" else "nv12"
            video_graph = _cpu_half_sbs_to_full_filter_graph(
                source_width, source_height, pixel_format
            )
        command += [
            "-filter_complex", video_graph,
            "-map", "[vout]", "-map", "0:a?", "-map", "0:s?",
        ]
    else:
        command += [
            "-map", "0:v:0", "-map", "0:a?", "-map", "0:s?",
            "-vf", _filter_for(
                settings.operation, settings.encoder,
                use_cuda_scale=use_cuda_scale, use_qsv_scale=use_qsv_scale,
                source_width=source.width, source_height=source.height,
            ),
        ]

    if settings.encoder == "nvenc":
        command += ["-c:v", "h264_nvenc", "-preset", preset, "-tune", "hq"]
    else:
        command += ["-c:v", "h264_qsv", "-preset", preset]
    command += quality_args
    output_aspect = "32:9" if is_half_sbs else "16:9"
    command += ["-profile:v", "high", "-aspect", output_aspect,
                "-metadata:s:v:0", "stereo_mode=left_right"]
    # Do not force H.264 Level 4.1 for NVENC. It can constrain higher-frame-rate
    # 1080p sources (for example 50/60 fps). FFmpeg/NVENC defaults to automatic
    # level selection, based on the actual output dimensions and frame rate.
    # QSV also selects a compatible H.264 level automatically.

    if settings.audio_mode == "ac3":
        command += ["-c:a", "ac3", "-b:a", "448k"]
    else:
        command += ["-c:a", "copy"]

    if container == "mp4":
        command += ["-c:s", "mov_text", "-brand", "mp42", "-movflags", "+faststart"]
    else:
        command += ["-c:s", "copy"]

    if settings.test_duration_seconds is not None:
        if settings.test_duration_seconds <= 0:
            raise ProfileError("Длительность тестового фрагмента должна быть больше нуля.")
        command += ["-t", str(int(settings.test_duration_seconds))]

    command += ["-progress", "pipe:1", "-nostats", "-y", output]
    command = _append_output_fps(command, settings.fps)
    encoder_name = "NVIDIA NVENC" if settings.encoder == "nvenc" else "Intel Quick Sync Video (QSV)"
    if use_cuda_upscale:
        processing_path = "NVIDIA CUDA per-eye upscale + overlay_cuda"
    elif use_qsv_upscale:
        processing_path = "Intel VPP per-eye upscale + hstack_qsv"
    elif use_cuda_scale:
        processing_path = "NVIDIA CUDA hardware scaling"
    elif use_cuda_tab:
        processing_path = "NVIDIA CUDA crop + scaling + composition"
    elif use_qsv_scale:
        processing_path = "Intel VPP hardware scaling"
    elif use_qsv_tab:
        processing_path = "Intel VPP crop/scale + hstack_qsv"
    elif is_half_sbs:
        processing_path = (
            "CPU Lanczos per-eye crop/scale/hstack + hardware encode "
            "(GPU filter upscale disabled for correct Full SBS)"
        )
    elif scaling_mode == "cpu":
        processing_path = "software Lanczos scaling (user-selected CPU)"
    else:
        processing_path = "software Lanczos fallback (GPU scaling unavailable)"
    return ConversionPlan(
        command, output, settings.operation, encoder_name,
        f"{OPERATION_LABELS[settings.operation]}; {encoder_name}; "
        f"{processing_path}; {quality_description}; {container.upper()}; "
        f"{_fps_summary(settings.fps)}"
    )
