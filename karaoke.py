"""Karaoke .ASS generation and FFmpeg burn-in for Captify shorts.

Word shape matches `/api/transcribe`:

    {"id": "w1", "text": "Stop", "start": 0.12, "end": 0.38}

The frontend preview (`public/captify/app.js`) shows a sliding window of three
words and highlights the active one. This module emits the same window so a
later `/api/render` burn-in matches the studio preview.

Each studio preset has a matching style here, including the four Pro fonts
(Permanent Marker, Caveat, Pacifico and Bangers), so the same payload the
studio sends can be rendered without a second mapping table.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

PLAY_RES_X = 1080
PLAY_RES_Y = 1920
WORDS_PER_CUE = 3
FONTS_DIR = Path(__file__).with_name("fonts")
FONT_NAME = "Archivo Black"  # fallback when a style has no font mapping

# ASS colours are &HAABBGGRR. Primary is the resting word colour (white).
# Secondary is the karaoke fill colour (the preset highlight).
# `font` is the ASS family name; `font_file` is the matching file in fonts/.
STYLES: dict[str, dict[str, Any]] = {
    "hormozi": {
        "label": "Hormozi Classic",
        "font": "Montserrat Black",
        "font_file": "Montserrat-Black.ttf",
        "highlight": "#ffde00",
        "font_size": 78,
        "uppercase": True,
        "outline": 8,
        "shadow": 4,
        "spacing": 2,
        "margin_v": 520,
        "bold": -1,
    },
    "beast": {
        "label": "Beast Neon",
        "font": "Anton",
        "font_file": "Anton-Regular.ttf",
        "highlight": "#00ff66",
        "font_size": 82,
        "uppercase": True,
        "outline": 6,
        "shadow": 0,
        "spacing": 3,
        "margin_v": 500,
        "bold": -1,
    },
    "cyber": {
        "label": "Cyber Minimal",
        "font": "Poppins",
        "font_file": "Poppins-Bold.ttf",
        "highlight": "#00e5ff",
        "font_size": 74,
        "uppercase": False,
        "outline": 3,
        "shadow": 0,
        "spacing": 1,
        "margin_v": 480,
        "bold": 0,
    },
    "corporate": {
        "label": "Clean Corporate",
        "font": "Cinzel",
        "font_file": "Cinzel-Bold.ttf",
        "highlight": "#4d8bff",
        "font_size": 78,
        "uppercase": True,
        "outline": 5,
        "shadow": 2,
        "spacing": 1,
        "margin_v": 520,
        "bold": -1,
    },
    "permanent_marker": {
        "label": "Permanent Marker",
        "font": "Permanent Marker",
        "font_file": "PermanentMarker-Regular.ttf",
        "highlight": "#ff2e88",
        "font_size": 80,
        "uppercase": False,
        "outline": 6,
        "shadow": 2,
        "spacing": 2,
        "margin_v": 510,
        "bold": 0,
    },
    "caveat": {
        "label": "Caveat",
        "font": "Caveat",
        "font_file": "Caveat-Bold.ttf",
        "highlight": "#a855f7",
        "font_size": 86,
        "uppercase": False,
        "outline": 5,
        "shadow": 2,
        "spacing": 2,
        "margin_v": 500,
        "bold": 0,
    },
    "pacifico": {
        "label": "Pacifico",
        "font": "Pacifico",
        "font_file": "Pacifico-Regular.ttf",
        "highlight": "#00c2a8",
        "font_size": 78,
        "uppercase": False,
        "outline": 6,
        "shadow": 3,
        "spacing": 1,
        "margin_v": 520,
        "bold": 0,
    },
    "bangers": {
        "label": "Bangers",
        "font": "Bangers",
        "font_file": "Bangers-Regular.ttf",
        "highlight": "#ff7a00",
        "font_size": 88,
        "uppercase": True,
        "outline": 8,
        "shadow": 3,
        "spacing": 2,
        "margin_v": 500,
        "bold": 0,
    },
}

DEFAULT_STYLE = "hormozi"


def normalize_words(words: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep only timed words and clamp inverted timestamps."""

    cleaned: list[dict[str, Any]] = []
    for index, item in enumerate(words, start=1):
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or item.get("word") or "").strip()
        if not text:
            continue
        try:
            start = float(item.get("start", 0) or 0)
        except (TypeError, ValueError):
            start = 0.0
        try:
            end = float(item.get("end", start) or start)
        except (TypeError, ValueError):
            end = start
        if start < 0:
            start = 0.0
        if end < start:
            end = start
        cleaned.append(
            {
                "id": str(item.get("id") or f"w{index}"),
                "text": text,
                "start": round(start, 3),
                "end": round(end, 3),
            }
        )
    return cleaned


def resolve_style(name: str | None) -> tuple[str, dict[str, Any]]:
    key = str(name or DEFAULT_STYLE).strip().lower() or DEFAULT_STYLE
    if key not in STYLES:
        key = DEFAULT_STYLE
    return key, STYLES[key]


def hex_to_ass(hex_color: str) -> str:
    """Convert #RRGGBB (or #RGB) to ASS `&H00BBGGRR`."""

    clean = str(hex_color or "#ffffff").strip().lstrip("#")
    if len(clean) == 3:
        clean = "".join(char * 2 for char in clean)
    if len(clean) < 6:
        clean = "ffffff"
    try:
        red = int(clean[0:2], 16)
        green = int(clean[2:4], 16)
        blue = int(clean[4:6], 16)
    except ValueError:
        red, green, blue = 255, 255, 255
    return f"&H00{blue:02X}{green:02X}{red:02X}"


def ass_time(seconds: float) -> str:
    """ASS timestamp `H:MM:SS.cc` (centiseconds)."""

    if seconds < 0:
        seconds = 0.0
    total_cs = int(round(seconds * 100))
    hours, remainder = divmod(total_cs, 360_000)
    minutes, remainder = divmod(remainder, 6_000)
    secs, centiseconds = divmod(remainder, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{centiseconds:02d}"


def escape_ass(text: str) -> str:
    """Strip override-tag characters so transcript text cannot inject tags."""

    return (
        str(text)
        .replace("\\", "")
        .replace("{", "(")
        .replace("}", ")")
        .replace("\r\n", " ")
        .replace("\n", " ")
        .replace("\r", " ")
    )


def _karaoke_centiseconds(start: float, end: float) -> int:
    duration = max(0.0, end - start)
    # A zero-length word still needs a non-zero \\k or libass skips the fill.
    return max(1, int(round(duration * 100)))


def _window_start(index: int, count: int) -> int:
    """Mirror captionGroupAt(): the active word sits in the middle when it can."""

    if count <= WORDS_PER_CUE:
        return 0
    return max(0, min(index - 1, count - WORDS_PER_CUE))


def build_dialogue_lines(
    words: list[dict[str, Any]],
    style: dict[str, Any],
) -> list[str]:
    """One dialogue event per word, highlighting that word inside its window.

    Each word in the window carries a \\k tag so the cue is real karaoke, not
    a static colour swap. The active word also pops slightly (\\fscx/\\fscy)
    the way the studio preview scales the current word.
    """

    highlight = hex_to_ass(str(style["highlight"]))
    white = "&H00FFFFFF"
    uppercase = bool(style["uppercase"])
    lines: list[str] = []

    for index, word in enumerate(words):
        start_at = _window_start(index, len(words))
        window = words[start_at : start_at + WORDS_PER_CUE]
        cue_start = float(word["start"])
        cue_end = float(word["end"])
        if cue_end <= cue_start:
            cue_end = cue_start + 0.08

        pieces: list[str] = []
        for entry in window:
            text = str(entry["text"])
            if uppercase:
                text = text.upper()
            safe = escape_ass(text)
            fill = _karaoke_centiseconds(float(entry["start"]), float(entry["end"]))
            if entry["id"] == word["id"]:
                pieces.append(
                    f"{{\\k{fill}\\c{highlight}\\t(0,120,\\fscx115\\fscy115)}}{safe}"
                )
            else:
                pieces.append(f"{{\\k{fill}\\c{white}}}{safe}")

        lines.append(
            "Dialogue: 0,"
            f"{ass_time(cue_start)},{ass_time(cue_end)},"
            f"Captify,,0,0,0,,{' '.join(pieces)}"
        )
    return lines


def build_ass(
    words: list[dict[str, Any]],
    style_name: str | None = None,
    *,
    title: str = "Captify Karaoke Subtitles",
) -> str:
    """Return a complete ASS document for 1080x1920 vertical video."""

    cleaned = normalize_words(words)
    if not cleaned:
        raise ValueError("Cannot build subtitles: the transcript has no words.")

    resolved_name, style = resolve_style(style_name)
    white = "&H00FFFFFF"
    highlight = hex_to_ass(str(style["highlight"]))
    font_name = str(style.get("font") or FONT_NAME)
    style_line = (
        "Style: Captify,"
        f"{font_name},{int(style['font_size'])},"
        f"{white},{highlight},&H00000000,&H80000000,"
        f"{int(style['bold'])},0,0,0,100,100,{int(style['spacing'])},0,1,"
        f"{int(style['outline'])},{int(style['shadow'])},2,"
        f"60,60,{int(style['margin_v'])},1"
    )
    header = [
        "[Script Info]",
        f"Title: {escape_ass(title)}",
        "ScriptType: v4.00+",
        "WrapStyle: 0",
        f"PlayResX: {PLAY_RES_X}",
        f"PlayResY: {PLAY_RES_Y}",
        "ScaledBorderAndShadow: yes",
        f"Comment: style={resolved_name}, font={style.get('font_file', FONT_NAME)}",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        style_line,
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    return "\n".join(header + build_dialogue_lines(cleaned, style)) + "\n"


def write_ass(
    path: Path,
    words: list[dict[str, Any]],
    style_name: str | None = None,
) -> Path:
    document = build_ass(words, style_name)
    path.write_text(document, encoding="utf-8")
    return path


def burn_subtitles(
    ffmpeg: str,
    video_path: Path,
    ass_path: Path,
    output_path: Path,
    *,
    fonts_dir: Path | None = FONTS_DIR,
    preset: str = "veryfast",
    crf: int = 20,
    threads: int | None = None,
    watermark: bool = False,
) -> None:
    """Burn an ASS file into a vertical MP4. Caller owns the temp files.

    The subtitles filter needs a forward-slash path with escaped colons and
    quotes, otherwise Windows drive letters break the filter graph.
    """

    escaped = (
        ass_path.resolve()
        .as_posix()
        .replace("\\", "/")
        .replace(":", "\\:")
        .replace("'", "\\'")
    )
    subtitle_options = [f"subtitles='{escaped}'"]
    if fonts_dir is not None:
        fonts = fonts_dir.resolve().as_posix().replace(":", "\\:").replace("'", "\\'")
        subtitle_options.append(f"fontsdir='{fonts}'")
    filters = [":".join(subtitle_options)]
    if watermark:
        filters.append(
            "drawtext=text='Made with Captify':x=10:y=10:fontsize=24:fontcolor=white@0.5"
        )

    command = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(video_path),
        "-vf",
        ",".join(filters),
        "-c:v",
        "libx264",
        "-preset",
        preset,
        "-crf",
        str(crf),
    ]
    if threads is not None and threads > 0:
        command.extend(["-threads", str(threads)])
    command.extend(
        [
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            "-movflags",
            "+faststart",
            str(output_path),
        ]
    )
    try:
        completed = subprocess.run(
            command, capture_output=True, text=True, timeout=300
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            "FFmpeg timed out after 300 seconds while burning subtitles."
        ) from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise RuntimeError(f"FFmpeg could not burn subtitles: {detail}")
    if not output_path.exists() or output_path.stat().st_size == 0:
        raise RuntimeError("FFmpeg finished without writing an output video.")
