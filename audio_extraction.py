"""Helpers for extracting individual audio streams from a media file."""
from __future__ import annotations


_AUDIO_EXTENSIONS = {
    "aac": ".m4a",
    "alac": ".m4a",
    "ac3": ".ac3",
    "eac3": ".eac3",
    "mp2": ".mp2",
    "mp3": ".mp3",
    "flac": ".flac",
    "dts": ".dts",
    "truehd": ".thd",
    "opus": ".opus",
    "vorbis": ".ogg",
    "wavpack": ".wv",
    "wmalossless": ".wma",
    "wmav1": ".wma",
    "wmav2": ".wma",
    "ape": ".ape",
    "tta": ".tta",
    "alaw": ".wav",
    "mulaw": ".wav",
}


def audio_extension_for(codec: str, mode: str) -> str:
    """Return the output extension for copy, AC3, or WAV extraction."""
    if mode == "2":
        return ".ac3"
    if mode == "3":
        return ".wav"
    if mode != "1":
        raise ValueError("Неизвестный режим извлечения аудио.")

    codec_name = str(codec or "").strip().lower()
    if codec_name.startswith("pcm_"):
        return ".wav"
    return _AUDIO_EXTENSIONS.get(codec_name, ".mka")


def build_audio_extraction_command(
    ffmpeg_path: str,
    input_path: str,
    output_path: str,
    stream_index: int,
    mode: str,
    start_seconds: int | None = None,
    duration_seconds: int | None = None,
) -> list[str]:
    """Build an FFmpeg command for one audio stream and an optional time range.

    ``-ss`` and ``-t`` are output options (placed after ``-i``), so transcoding
    modes can decode/discard samples before the requested start. In stream-copy
    mode the cut is constrained by the source codec's audio packet boundaries.
    """
    if mode not in {"1", "2", "3"}:
        raise ValueError("Неизвестный режим извлечения аудио.")
    if int(stream_index) < 0:
        raise ValueError("Индекс аудиопотока не может быть отрицательным.")
    if start_seconds is not None and int(start_seconds) < 0:
        raise ValueError("Время начала не может быть отрицательным.")
    if duration_seconds is not None and int(duration_seconds) <= 0:
        raise ValueError("Длительность интервала должна быть больше нуля.")

    command = [
        str(ffmpeg_path), "-hide_banner", "-loglevel", "error",
        "-i", str(input_path),
    ]
    if start_seconds is not None:
        command += ["-ss", str(int(start_seconds))]
    if duration_seconds is not None:
        command += ["-t", str(int(duration_seconds))]

    command += ["-map", f"0:{int(stream_index)}", "-vn", "-sn", "-dn"]
    if mode == "1":
        command += ["-c:a", "copy"]
    elif mode == "2":
        command += ["-c:a", "ac3", "-b:a", "448k"]
    else:
        command += ["-c:a", "pcm_s16le"]

    command += ["-map_metadata", "0", "-y", str(output_path)]
    return command
