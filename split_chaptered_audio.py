#!/usr/bin/env python3

import argparse
import concurrent.futures
import csv
import json
import math
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from string import Formatter
from typing import Callable, Iterable, Optional, Sequence


ALL_MANIFEST_FORMATS = ("json", "csv", "m3u", "cue")
DEFAULT_OUTPUT_DIR = Path("split_chapters")
MIN_SPLIT_SECONDS = 1.0


class UserError(Exception):
    pass


@dataclass(frozen=True)
class Chapter:
    index: int
    title: str
    start: float
    end: float

    @property
    def duration(self) -> float:
        return self.end - self.start


@dataclass(frozen=True)
class SilenceInterval:
    start: float
    end: float


SilenceDetector = Callable[[float, float], list[SilenceInterval]]


@dataclass(frozen=True)
class SplitRange:
    start: float
    end: float
    end_reason: str


@dataclass(frozen=True)
class Segment:
    chapter_index: int
    part_index: int
    part_count: int
    title: str
    start: float
    end: float
    end_reason: str

    @property
    def duration(self) -> float:
        return self.end - self.start

    @property
    def metadata_title(self) -> str:
        if self.part_count == 1:
            return self.title
        return f"{self.title} (Part {self.part_index}/{self.part_count})"


@dataclass(frozen=True)
class PlannedFile:
    segment: Segment
    output_index: int
    total_outputs: int
    path: Path


@dataclass(frozen=True)
class CoverStream:
    stream_index: int
    codec_name: str


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Split a chaptered audiobook/audio file into per-chapter files.",
        epilog=(
            "Examples:\n"
            "  split-chaptered-audio book.m4b\n"
            "  split-chaptered-audio book.m4b out --max-minutes 30\n"
            "  split-chaptered-audio book.m4b out --codec mp3 --bitrate 128k\n"
            "  split-chaptered-audio help"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    parser.add_argument(
        "input",
        type=Path,
        help="Chaptered audio file to split, e.g. .m4b, .m4a, .mp3, .aac.",
    )
    parser.add_argument(
        "output_dir",
        nargs="?",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Directory for split chapter files. Default: split_chapters.",
    )

    output = parser.add_argument_group("output")
    output.add_argument(
        "--output-ext",
        help=(
            "Output file extension/container, e.g. m4a or mp3. Defaults to the "
            "input extension; .m4b defaults to .m4a; --codec mp3 defaults to .mp3."
        ),
    )
    output.add_argument(
        "--codec",
        choices=("copy", "aac", "mp3"),
        default="copy",
        help="Audio handling for output files. Default: copy.",
    )
    output.add_argument(
        "--bitrate",
        help="Audio bitrate for transcoding, e.g. 128k. Not used with --codec copy.",
    )
    output.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing output files. Without this, existing files abort the run.",
    )
    output.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the planned split, output files, and manifests without writing files.",
    )
    output.add_argument(
        "--name-template",
        help=(
            "Filename stem template. Extension is added automatically. Fields: "
            "{index}, {total}, {chapter}, {part}, {part_count}, {title}, {safe_title}."
        ),
    )
    output.add_argument(
        "--jobs",
        type=int,
        default=1,
        help=(
            "Number of ffmpeg output jobs to run in parallel. Default: 1. "
            "Useful when transcoding or splitting many chapters."
        ),
    )

    splitting = parser.add_argument_group("splitting")
    splitting.add_argument(
        "--max-minutes",
        type=float,
        help=(
            "Maximum length of each output file in minutes. Long chapters are split "
            "further, preferring nearby silence."
        ),
    )
    splitting.add_argument(
        "--no-balance-parts",
        dest="balance_parts",
        action="store_false",
        help=(
            "Disable balanced splitting. Long chapters then split greedily at the "
            "maximum length, which can leave a short final part."
        ),
    )
    splitting.set_defaults(balance_parts=True)
    splitting.add_argument(
        "--silence-search-seconds",
        type=float,
        default=30.0,
        help=(
            "How far around each preferred boundary to search for silence. "
            "Default: 30."
        ),
    )
    splitting.add_argument(
        "--silence-threshold",
        default="-40dB",
        help="Silence threshold passed to ffmpeg silencedetect. Default: -40dB.",
    )
    splitting.add_argument(
        "--min-silence-seconds",
        type=float,
        default=0.5,
        help="Minimum silence duration for a preferred split point. Default: 0.5.",
    )
    splitting.add_argument(
        "--chapter-range",
        help="Only split a 1-based inclusive chapter range, e.g. 5-12.",
    )
    splitting.add_argument(
        "--only",
        help="Only split selected 1-based chapters/ranges, e.g. 1,3,7-9.",
    )

    input_options = parser.add_argument_group("input")
    input_options.add_argument(
        "--audio-stream",
        type=int,
        default=0,
        help="0-based audio stream number to split. Default: 0.",
    )
    input_options.add_argument(
        "--chapters-file",
        type=Path,
        help=(
            "External chapter file to use instead of embedded chapters. Supports "
            "CUE sheets and ffmetadata."
        ),
    )

    artwork = parser.add_argument_group("artwork")
    artwork.add_argument(
        "--no-cover",
        action="store_true",
        help="Do not embed the input cover art in split output files.",
    )
    artwork.add_argument(
        "--extract-cover",
        action="store_true",
        help="Extract the embedded cover image into the output directory.",
    )
    artwork.add_argument(
        "--cover-output",
        type=Path,
        help="Cover image path to use with --extract-cover. Default: output_dir/cover.ext.",
    )

    manifests = parser.add_argument_group("manifests")
    manifests.add_argument(
        "--manifest",
        action="append",
        default=[],
        metavar="FORMAT",
        help=(
            "Write manifest(s): json, csv, m3u, cue, or all. May be repeated or "
            "comma-separated, e.g. --manifest json,csv."
        ),
    )

    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Reduce progress output. Errors and warnings are still printed.",
    )

    return parser


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = build_parser()
    argv = list(sys.argv[1:] if argv is None else argv)

    if argv and argv[0] == "help":
        parser.print_help()
        raise SystemExit(0)

    args = parser.parse_args(argv)

    if args.max_minutes is not None and args.max_minutes <= 0:
        parser.error("--max-minutes must be greater than 0")
    if args.silence_search_seconds < 0:
        parser.error("--silence-search-seconds must be 0 or greater")
    if args.min_silence_seconds <= 0:
        parser.error("--min-silence-seconds must be greater than 0")
    if args.audio_stream < 0:
        parser.error("--audio-stream must be 0 or greater")
    if args.jobs <= 0:
        parser.error("--jobs must be greater than 0")
    if args.bitrate and args.codec == "copy":
        parser.error("--bitrate requires --codec aac or --codec mp3")
    if args.cover_output and not args.extract_cover:
        parser.error("--cover-output requires --extract-cover")

    args.manifest = parse_manifest_formats(args.manifest, parser)
    validate_name_template(args.name_template, parser)

    return args


def parse_manifest_formats(
    values: Sequence[str], parser: argparse.ArgumentParser
) -> list[str]:
    if not values:
        return []

    requested: list[str] = []
    for value in values:
        for item in value.split(","):
            fmt = item.strip().lower()
            if not fmt:
                continue
            if fmt == "all":
                for known_fmt in ALL_MANIFEST_FORMATS:
                    if known_fmt not in requested:
                        requested.append(known_fmt)
                continue
            if fmt not in ALL_MANIFEST_FORMATS:
                parser.error(
                    f"unsupported manifest format {fmt!r}; choose from "
                    f"{', '.join(ALL_MANIFEST_FORMATS)} or all"
                )
            if fmt not in requested:
                requested.append(fmt)

    return requested


def validate_name_template(
    template: Optional[str], parser: argparse.ArgumentParser
) -> None:
    if not template:
        return

    allowed = {"index", "total", "chapter", "part", "part_count", "title", "safe_title"}
    for _, field_name, _, _ in Formatter().parse(template):
        if not field_name:
            continue
        base_name = field_name.split(".", 1)[0].split("[", 1)[0]
        if base_name not in allowed:
            parser.error(
                f"unknown --name-template field {base_name!r}; allowed fields are "
                f"{', '.join(sorted(allowed))}"
            )


def require_tool(name: str) -> None:
    if shutil.which(name) is None:
        raise UserError(
            f"Required tool not found: {name}. Install ffmpeg/ffprobe and make sure "
            "they are on PATH."
        )


def run_command(
    cmd: Sequence[str],
    *,
    action: str,
    capture_output: bool = False,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            list(cmd),
            text=True,
            capture_output=capture_output,
            check=False,
        )
    except FileNotFoundError as exc:
        raise UserError(
            f"Required tool not found: {cmd[0]}. Install ffmpeg/ffprobe and make "
            "sure they are on PATH."
        ) from exc

    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        if detail:
            raise UserError(f"{action} failed:\n{detail}")
        raise UserError(f"{action} failed with exit code {result.returncode}.")

    return result


def ffprobe_json(input_path: Path) -> dict:
    result = run_command(
        [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_chapters",
            "-show_streams",
            "-show_format",
            str(input_path),
        ],
        action=f"ffprobe {input_path}",
        capture_output=True,
    )

    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise UserError(f"ffprobe returned invalid JSON for {input_path}") from exc


def output_suffix(input_path: Path, requested_ext: Optional[str], codec: str = "copy") -> str:
    if requested_ext:
        suffix = requested_ext.strip().lower()
    elif codec == "mp3":
        suffix = ".mp3"
    else:
        suffix = input_path.suffix.lower()
        if suffix == ".m4b":
            suffix = ".m4a"

    if not suffix:
        raise UserError(
            "Cannot infer output format from an extensionless input file. "
            "Pass --output-ext, e.g. --output-ext m4a."
        )

    if not suffix.startswith("."):
        suffix = f".{suffix}"

    return suffix


def warn_for_codec_container(
    input_path: Path, suffix: str, requested_ext: Optional[str], codec: str
) -> None:
    input_suffix = input_path.suffix.lower()
    normalized_input_suffix = ".m4a" if input_suffix == ".m4b" else input_suffix

    if codec == "copy" and requested_ext and suffix != normalized_input_suffix:
        warn(
            "Changing the output extension while using --codec copy can fail if the "
            "source codec is not valid in that container. Use --codec aac or "
            "--codec mp3 to transcode."
        )
    elif codec == "aac" and suffix not in {".aac", ".m4a", ".m4b", ".mp4"}:
        warn(f"--codec aac is unusual with {suffix}; .m4a is usually safer.")
    elif codec == "mp3" and suffix != ".mp3":
        warn(f"--codec mp3 is unusual with {suffix}; .mp3 is usually safer.")


def safe_name(name: str) -> str:
    name = re.sub(r"[^\w\s.-]+", "", name, flags=re.UNICODE).strip()
    name = re.sub(r"\s+", " ", name)
    return name or "chapter"


def ffmpeg_time(seconds: float) -> str:
    return f"{max(0.0, seconds):.6f}"


def display_time(seconds: float) -> str:
    milliseconds = int(round(max(0.0, seconds) * 1000))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    whole_seconds, millis = divmod(remainder, 1000)
    if hours:
        return f"{hours:d}:{minutes:02d}:{whole_seconds:02d}.{millis:03d}"
    return f"{minutes:02d}:{whole_seconds:02d}.{millis:03d}"


def quote_cue(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def cue_time(seconds: float) -> str:
    total_frames = int(round(max(0.0, seconds) * 75))
    minutes, remainder = divmod(total_frames, 60 * 75)
    whole_seconds, frames = divmod(remainder, 75)
    return f"{minutes:02d}:{whole_seconds:02d}:{frames:02d}"


def warn(message: str) -> None:
    print(f"Warning: {message}", file=sys.stderr)


def embedded_chapters(data: dict) -> list[Chapter]:
    chapters = []
    for i, chapter in enumerate(data.get("chapters", []), 1):
        try:
            start = float(chapter["start_time"])
            end = float(chapter["end_time"])
        except (KeyError, TypeError, ValueError) as exc:
            raise UserError(f"Embedded chapter {i} has invalid start/end times.") from exc

        title = chapter.get("tags", {}).get("title") or f"Chapter {i}"
        if end <= start:
            warn(f"Skipping embedded chapter {i} because it has no positive duration.")
            continue
        chapters.append(Chapter(index=i, title=title, start=start, end=end))

    return chapters


def probe_duration(data: dict) -> Optional[float]:
    duration = data.get("format", {}).get("duration")
    if duration is not None:
        try:
            parsed = float(duration)
            if parsed > 0:
                return parsed
        except ValueError:
            pass

    durations = []
    for stream in data.get("streams", []):
        try:
            stream_duration = float(stream.get("duration"))
        except (TypeError, ValueError):
            continue
        if stream_duration > 0:
            durations.append(stream_duration)

    if durations:
        return max(durations)

    chapters = embedded_chapters(data)
    if chapters:
        return max(chapter.end for chapter in chapters)

    return None


def audio_streams(data: dict) -> list[dict]:
    return [stream for stream in data.get("streams", []) if stream.get("codec_type") == "audio"]


def cover_stream(data: dict) -> Optional[CoverStream]:
    for stream in data.get("streams", []):
        disposition = stream.get("disposition", {})
        if stream.get("codec_type") == "video" and int(disposition.get("attached_pic", 0)) == 1:
            try:
                stream_index = int(stream["index"])
            except (KeyError, TypeError, ValueError):
                continue
            return CoverStream(
                stream_index=stream_index,
                codec_name=str(stream.get("codec_name") or ""),
            )
    return None


def cover_suffix(codec_name: str) -> str:
    normalized = codec_name.lower()
    if normalized in {"mjpeg", "jpeg", "jpg"}:
        return ".jpg"
    if normalized in {"png", "bmp", "webp"}:
        return f".{normalized}"
    return ".jpg"


def find_sidecar_chapters(input_path: Path) -> Optional[Path]:
    candidates = [
        input_path.with_suffix(".ffmetadata"),
        input_path.with_suffix(".ffmeta"),
        input_path.with_suffix(".cue"),
    ]
    return next((path for path in candidates if path.is_file()), None)


def load_chapters(
    input_path: Path, data: dict, chapters_file: Optional[Path]
) -> tuple[list[Chapter], str]:
    duration = probe_duration(data)

    if chapters_file:
        if not chapters_file.is_file():
            raise UserError(f"External chapter file not found: {chapters_file}")
        return parse_external_chapters(chapters_file, duration), f"external file {chapters_file}"

    chapters = embedded_chapters(data)
    if chapters:
        return chapters, "embedded chapters"

    sidecar = find_sidecar_chapters(input_path)
    if sidecar:
        return parse_external_chapters(sidecar, duration), f"sidecar file {sidecar}"

    raise UserError(
        "No embedded chapters found, and no supported sidecar chapter file was found. "
        "Pass --chapters-file with a .cue or ffmetadata file."
    )


def parse_external_chapters(path: Path, duration: Optional[float]) -> list[Chapter]:
    text = path.read_text(encoding="utf-8-sig")
    suffix = path.suffix.lower()

    if suffix == ".cue" or re.search(r"^\s*TRACK\s+\d+\s+AUDIO\b", text, re.I | re.M):
        return parse_cue_chapters(text, duration)

    return parse_ffmetadata_chapters(text, duration)


def parse_cue_chapters(text: str, duration: Optional[float]) -> list[Chapter]:
    tracks: list[dict] = []
    current: Optional[dict] = None

    for line in text.splitlines():
        stripped = line.strip()
        track_match = re.match(r"TRACK\s+(\d+)\s+AUDIO\b", stripped, re.I)
        if track_match:
            current = {
                "number": int(track_match.group(1)),
                "title": None,
                "start": None,
            }
            tracks.append(current)
            continue

        if current is None:
            continue

        title_match = re.match(r'TITLE\s+"(.*)"\s*$', stripped, re.I)
        if title_match:
            current["title"] = title_match.group(1).replace('\\"', '"')
            continue

        index_match = re.match(r"INDEX\s+01\s+(\d+):(\d+):(\d+)\s*$", stripped, re.I)
        if index_match:
            minutes, seconds, frames = (int(part) for part in index_match.groups())
            current["start"] = minutes * 60 + seconds + frames / 75

    starts = [
        track for track in tracks if isinstance(track.get("start"), (int, float))
    ]
    if not starts:
        raise UserError("No CUE INDEX 01 chapter starts found.")

    if duration is None:
        raise UserError("Input duration is required to use CUE chapters.")

    chapters = []
    for i, track in enumerate(starts, 1):
        start = float(track["start"])
        end = float(starts[i]["start"]) if i < len(starts) else duration
        if end <= start:
            warn(f"Skipping CUE chapter {i} because it has no positive duration.")
            continue
        title = track.get("title") or f"Chapter {i}"
        chapters.append(Chapter(index=i, title=str(title), start=start, end=end))

    return chapters


def parse_ffmetadata_chapters(text: str, duration: Optional[float]) -> list[Chapter]:
    sections: list[dict[str, str]] = []
    current: Optional[dict[str, str]] = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(";") or line.startswith("#"):
            continue
        if line == "[CHAPTER]":
            current = {}
            sections.append(current)
            continue
        if current is None or "=" not in line:
            continue
        key, value = line.split("=", 1)
        current[key] = ffmetadata_unescape(value)

    if not sections:
        raise UserError("No [CHAPTER] sections found in ffmetadata file.")

    raw_chapters = []
    for i, section in enumerate(sections, 1):
        timebase = parse_timebase(section.get("TIMEBASE", "1/1000"))
        try:
            start = int(section["START"]) * timebase
        except (KeyError, TypeError, ValueError) as exc:
            raise UserError(f"ffmetadata chapter {i} is missing a valid START.") from exc

        end: Optional[float]
        try:
            end = int(section["END"]) * timebase
        except (KeyError, TypeError, ValueError):
            end = None

        title = section.get("title") or section.get("TITLE") or f"Chapter {i}"
        raw_chapters.append({"title": title, "start": start, "end": end})

    if duration is None and raw_chapters[-1]["end"] is None:
        raise UserError("Input duration is required because the final ffmetadata END is missing.")

    chapters = []
    for i, chapter in enumerate(raw_chapters, 1):
        start = float(chapter["start"])
        end_value = chapter["end"]
        if end_value is None:
            end = (
                float(raw_chapters[i]["start"])
                if i < len(raw_chapters)
                else float(duration)
            )
        else:
            end = float(end_value)
        if end <= start:
            warn(f"Skipping ffmetadata chapter {i} because it has no positive duration.")
            continue
        chapters.append(Chapter(index=i, title=str(chapter["title"]), start=start, end=end))

    return chapters


def parse_timebase(value: str) -> float:
    if "/" in value:
        numerator, denominator = value.split("/", 1)
        return float(numerator) / float(denominator)
    return float(value)


def ffmetadata_unescape(value: str) -> str:
    result = []
    escaped = False
    for char in value:
        if escaped:
            if char == "n":
                result.append("\n")
            else:
                result.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        else:
            result.append(char)
    if escaped:
        result.append("\\")
    return "".join(result)


def selected_chapters(
    chapters: Sequence[Chapter],
    chapter_range: Optional[str],
    only: Optional[str],
) -> list[Chapter]:
    if not chapter_range and not only:
        return list(chapters)

    requested: set[int] = set()
    if chapter_range:
        requested.update(parse_index_spec(chapter_range, allow_commas=False))
    if only:
        requested.update(parse_index_spec(only, allow_commas=True))

    available = {chapter.index for chapter in chapters}
    missing = sorted(requested - available)
    if missing:
        raise UserError(
            "Requested chapter(s) not found: "
            + ", ".join(str(index) for index in missing)
        )

    return [chapter for chapter in chapters if chapter.index in requested]


def parse_index_spec(value: str, *, allow_commas: bool) -> set[int]:
    parts = value.split(",") if allow_commas else [value]
    indexes: set[int] = set()

    for raw_part in parts:
        part = raw_part.strip()
        if not part:
            continue

        match = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if not match:
            raise UserError(f"Invalid chapter selection: {value!r}")

        start = int(match.group(1))
        end = int(match.group(2) or start)
        if start <= 0 or end <= 0:
            raise UserError("Chapter selections are 1-based and must be positive.")
        if end < start:
            raise UserError(f"Invalid descending chapter range: {part!r}")
        indexes.update(range(start, end + 1))

    if not indexes:
        raise UserError(f"Invalid empty chapter selection: {value!r}")
    return indexes


def normalize_detected_time(raw_time: float, search_start: float) -> float:
    if raw_time < search_start - 0.001:
        return raw_time + search_start
    return raw_time


def detect_silences(
    input_path: Path,
    search_start: float,
    search_end: float,
    audio_stream: int,
    silence_threshold: str,
    min_silence_seconds: float,
) -> list[SilenceInterval]:
    duration = search_end - search_start
    if duration <= 0:
        return []

    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-nostats",
        "-v",
        "info",
        "-ss",
        ffmpeg_time(search_start),
        "-t",
        ffmpeg_time(duration),
        "-i",
        str(input_path),
        "-map",
        f"0:a:{audio_stream}",
        "-af",
        f"silencedetect=noise={silence_threshold}:d={min_silence_seconds}",
        "-f",
        "null",
        "-",
    ]

    result = run_command(
        cmd,
        action=f"silence detection near {display_time(search_end)}",
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        warn(f"Silence detection failed near {display_time(search_end)}; using exact splits.")
        return []

    silences: list[SilenceInterval] = []
    current_start: Optional[float] = None

    for line in result.stderr.splitlines():
        start_match = re.search(r"silence_start:\s*(-?\d+(?:\.\d+)?)", line)
        if start_match:
            current_start = normalize_detected_time(
                float(start_match.group(1)), search_start
            )
            continue

        end_match = re.search(r"silence_end:\s*(-?\d+(?:\.\d+)?)", line)
        if end_match:
            silence_end = normalize_detected_time(float(end_match.group(1)), search_start)
            if current_start is None:
                current_start = search_start
            silences.append(SilenceInterval(current_start, silence_end))
            current_start = None

    if current_start is not None:
        silences.append(SilenceInterval(current_start, search_end))

    return silences


def split_min_seconds(max_seconds: float) -> float:
    return min(MIN_SPLIT_SECONDS, max_seconds / 10)


def clamp(value: float, lower: float, upper: float) -> float:
    return min(max(value, lower), upper)


def choose_silence_split(
    silences: Sequence[SilenceInterval],
    lower_bound: float,
    upper_bound: float,
    preferred: float,
) -> Optional[float]:
    best: Optional[float] = None
    best_distance: Optional[float] = None

    for silence in silences:
        start = max(silence.start, lower_bound)
        end = min(silence.end, upper_bound)
        if end < start:
            continue

        candidate = clamp(preferred, start, end)
        distance = abs(candidate - preferred)
        if best_distance is None or distance < best_distance:
            best = candidate
            best_distance = distance

    return best


def chapter_ranges(
    start: float,
    end: float,
    max_seconds: Optional[float],
    search_window_seconds: float,
    silences: Sequence[SilenceInterval],
    balance_parts: bool,
) -> list[SplitRange]:
    if max_seconds is None or end - start <= max_seconds:
        return [SplitRange(start, end, "chapter-end")]

    if balance_parts:
        return balanced_chapter_ranges(start, end, max_seconds, search_window_seconds, silences)

    return greedy_chapter_ranges(start, end, max_seconds, search_window_seconds, silences)


def greedy_chapter_ranges(
    start: float,
    end: float,
    max_seconds: float,
    search_window_seconds: float,
    silences: Sequence[SilenceInterval],
) -> list[SplitRange]:
    return greedy_chapter_ranges_with_detector(
        start,
        end,
        max_seconds,
        search_window_seconds,
        lambda _lower_bound, _upper_bound: list(silences),
    )


def greedy_chapter_ranges_with_detector(
    start: float,
    end: float,
    max_seconds: float,
    search_window_seconds: float,
    silence_detector: SilenceDetector,
) -> list[SplitRange]:
    ranges = []
    current_start = start
    min_seconds = split_min_seconds(max_seconds)

    while end - current_start > max_seconds:
        hard_limit = current_start + max_seconds
        search_start = max(current_start + min_seconds, hard_limit - search_window_seconds)
        silences = silence_detector(search_start, hard_limit)
        split_at = choose_silence_split(silences, search_start, hard_limit, hard_limit)
        end_reason = "silence"

        if split_at is None:
            split_at = hard_limit
            end_reason = "exact-limit"

        if split_at <= current_start:
            split_at = hard_limit
            end_reason = "exact-limit"

        ranges.append(SplitRange(current_start, split_at, end_reason))
        current_start = split_at

    ranges.append(SplitRange(current_start, end, "chapter-end"))
    return ranges


def balanced_chapter_ranges(
    start: float,
    end: float,
    max_seconds: float,
    search_window_seconds: float,
    silences: Sequence[SilenceInterval],
) -> list[SplitRange]:
    return balanced_chapter_ranges_with_detector(
        start,
        end,
        max_seconds,
        search_window_seconds,
        lambda _lower_bound, _upper_bound: list(silences),
    )


def balanced_chapter_ranges_with_detector(
    start: float,
    end: float,
    max_seconds: float,
    search_window_seconds: float,
    silence_detector: SilenceDetector,
) -> list[SplitRange]:
    duration = end - start
    part_count = math.ceil(duration / max_seconds)
    target_duration = duration / part_count
    min_seconds = split_min_seconds(max_seconds)

    ranges = []
    current_start = start

    for part_index in range(1, part_count):
        remaining_parts = part_count - part_index
        preferred = start + target_duration * part_index

        lower_bound = max(current_start + min_seconds, end - remaining_parts * max_seconds)
        upper_bound = min(current_start + max_seconds, end - remaining_parts * min_seconds)

        if lower_bound > upper_bound:
            lower_bound = current_start + min_seconds
            upper_bound = min(current_start + max_seconds, end)

        search_start = max(lower_bound, preferred - search_window_seconds)
        search_end = min(upper_bound, preferred + search_window_seconds)
        silences = silence_detector(search_start, search_end)
        split_at = choose_silence_split(silences, search_start, search_end, preferred)
        end_reason = "silence"

        if split_at is None:
            split_at = clamp(preferred, lower_bound, upper_bound)
            end_reason = "balanced"

        ranges.append(SplitRange(current_start, split_at, end_reason))
        current_start = split_at

    ranges.append(SplitRange(current_start, end, "chapter-end"))
    return ranges


def make_silence_detector(
    input_path: Path,
    chapter: Chapter,
    audio_stream: int,
    silence_threshold: str,
    min_silence_seconds: float,
    quiet: bool,
) -> SilenceDetector:
    def detector(lower_bound: float, upper_bound: float) -> list[SilenceInterval]:
        padding = min_silence_seconds
        scan_start = max(chapter.start, lower_bound - padding)
        scan_end = min(chapter.end, upper_bound + padding)
        if scan_end <= scan_start:
            return []

        if not quiet:
            center = lower_bound + (upper_bound - lower_bound) / 2
            print(
                f"Scanning silence for chapter {chapter.index}: "
                f"{chapter.title} near {display_time(center)} "
                f"({display_time(scan_end - scan_start)} scan)"
            )

        return detect_silences(
            input_path,
            scan_start,
            scan_end,
            audio_stream,
            silence_threshold,
            min_silence_seconds,
        )

    return detector


def build_segments(
    input_path: Path,
    chapters: Sequence[Chapter],
    max_seconds: Optional[float],
    search_window_seconds: float,
    audio_stream: int,
    silence_threshold: str,
    min_silence_seconds: float,
    balance_parts: bool,
    quiet: bool,
) -> list[Segment]:
    segments = []

    for chapter in chapters:
        should_scan_silence = (
            max_seconds is not None
            and chapter.duration > max_seconds
            and search_window_seconds > 0
        )
        if should_scan_silence:
            detector = make_silence_detector(
                input_path,
                chapter,
                audio_stream,
                silence_threshold,
                min_silence_seconds,
                quiet,
            )
            if balance_parts:
                ranges = balanced_chapter_ranges_with_detector(
                    chapter.start,
                    chapter.end,
                    max_seconds,
                    search_window_seconds,
                    detector,
                )
            else:
                ranges = greedy_chapter_ranges_with_detector(
                    chapter.start,
                    chapter.end,
                    max_seconds,
                    search_window_seconds,
                    detector,
                )
        else:
            ranges = chapter_ranges(
                chapter.start,
                chapter.end,
                max_seconds,
                search_window_seconds,
                [],
                balance_parts,
            )

        for part_index, split_range in enumerate(ranges, 1):
            segments.append(
                Segment(
                    chapter_index=chapter.index,
                    part_index=part_index,
                    part_count=len(ranges),
                    title=chapter.title,
                    start=split_range.start,
                    end=split_range.end,
                    end_reason=split_range.end_reason,
                )
            )

    return segments


def output_name(
    segment: Segment,
    suffix: str,
    output_index: int,
    total_outputs: int,
    template: Optional[str],
) -> str:
    if template:
        values = {
            "index": output_index,
            "total": total_outputs,
            "chapter": segment.chapter_index,
            "part": segment.part_index,
            "part_count": segment.part_count,
            "title": segment.title,
            "safe_title": safe_name(segment.title),
        }
        try:
            stem = template.format(**values)
        except (KeyError, IndexError, ValueError) as exc:
            raise UserError(f"Invalid --name-template: {exc}") from exc
        stem = safe_name(stem)
    else:
        title = safe_name(segment.title)
        if segment.part_count == 1:
            stem = f"{segment.chapter_index:03d} - {title}"
        else:
            stem = f"{segment.chapter_index:03d}-{segment.part_index:02d} - {title}"

    return f"{stem}{suffix}"


def plan_files(
    segments: Sequence[Segment],
    outdir: Path,
    suffix: str,
    template: Optional[str],
) -> list[PlannedFile]:
    planned = []
    total = len(segments)
    for output_index, segment in enumerate(segments, 1):
        path = outdir / output_name(segment, suffix, output_index, total, template)
        planned.append(
            PlannedFile(
                segment=segment,
                output_index=output_index,
                total_outputs=total,
                path=path,
            )
        )
    return planned


def ensure_unique_paths(paths: Iterable[Path]) -> None:
    seen: dict[Path, int] = {}
    duplicates = []
    for path in paths:
        normalized = path.resolve(strict=False)
        if normalized in seen:
            duplicates.append(path)
        else:
            seen[normalized] = 1

    if duplicates:
        raise UserError(
            "Output filename template produced duplicate paths:\n"
            + "\n".join(f"  {path}" for path in duplicates[:10])
        )


def check_existing_outputs(paths: Iterable[Path], force: bool) -> None:
    if force:
        return

    existing = [path for path in paths if path.exists()]
    if existing:
        preview = "\n".join(f"  {path}" for path in existing[:10])
        remaining = len(existing) - 10
        if remaining > 0:
            preview += f"\n  ... and {remaining} more"
        raise UserError(
            "Refusing to overwrite existing output file(s):\n"
            f"{preview}\nPass --force to overwrite them."
        )


def audio_codec_args(codec: str, bitrate: Optional[str]) -> list[str]:
    if codec == "copy":
        return ["-c:a", "copy"]
    if codec == "aac":
        args = ["-c:a", "aac"]
    elif codec == "mp3":
        args = ["-c:a", "libmp3lame"]
    else:
        raise UserError(f"Unsupported codec: {codec}")

    if bitrate:
        args += ["-b:a", bitrate]
    return args


def split_file(
    input_path: Path,
    planned: PlannedFile,
    audio_stream: int,
    codec: str,
    bitrate: Optional[str],
    cover: Optional[CoverStream],
    include_cover: bool,
    force: bool,
) -> None:
    segment = planned.segment
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y" if force else "-n",
        "-ss",
        ffmpeg_time(segment.start),
        "-i",
        str(input_path),
        "-t",
        ffmpeg_time(segment.duration),
        "-map",
        f"0:a:{audio_stream}",
        *audio_codec_args(codec, bitrate),
        "-map_metadata",
        "0",
        "-map_chapters",
        "-1",
        "-metadata",
        f"title={segment.metadata_title}",
        "-metadata",
        f"track={planned.output_index}/{planned.total_outputs}",
    ]

    if cover and include_cover:
        cmd += [
            "-map",
            f"0:{cover.stream_index}",
            "-c:v",
            "copy",
            "-disposition:v:0",
            "attached_pic",
            "-metadata:s:v:0",
            "title=Cover",
            "-metadata:s:v:0",
            "comment=Cover (front)",
        ]

    cmd.append(str(planned.path))

    run_command(cmd, action=f"creating {planned.path}", capture_output=True)


def split_files(
    input_path: Path,
    planned: Sequence[PlannedFile],
    audio_stream: int,
    codec: str,
    bitrate: Optional[str],
    cover: Optional[CoverStream],
    include_cover: bool,
    force: bool,
    jobs: int,
    quiet: bool,
) -> None:
    if jobs == 1 or len(planned) <= 1:
        for item in planned:
            if not quiet:
                print(f"[{item.output_index}/{item.total_outputs}] Creating: {item.path}")
            split_file(
                input_path,
                item,
                audio_stream,
                codec,
                bitrate,
                cover,
                include_cover,
                force,
            )
        return

    workers = min(jobs, len(planned))
    if not quiet:
        print(f"Creating {len(planned)} audio file(s) with {workers} parallel jobs...")

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        future_to_item = {
            executor.submit(
                split_file,
                input_path,
                item,
                audio_stream,
                codec,
                bitrate,
                cover,
                include_cover,
                force,
            ): item
            for item in planned
        }

        try:
            for completed, future in enumerate(
                concurrent.futures.as_completed(future_to_item),
                1,
            ):
                item = future_to_item[future]
                future.result()
                if not quiet:
                    print(f"[{completed}/{len(planned)}] Created: {item.path}")
        except Exception:
            for future in future_to_item:
                future.cancel()
            raise


def default_cover_path(outdir: Path, cover: Optional[CoverStream]) -> Path:
    return outdir / f"cover{cover_suffix(cover.codec_name if cover else '')}"


def extract_cover(
    input_path: Path,
    cover: CoverStream,
    output_path: Path,
    force: bool,
) -> None:
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y" if force else "-n",
        "-i",
        str(input_path),
        "-map",
        f"0:{cover.stream_index}",
        "-c",
        "copy",
        str(output_path),
    ]
    run_command(cmd, action=f"extracting cover art to {output_path}", capture_output=True)


def manifest_paths(outdir: Path, input_path: Path, formats: Sequence[str]) -> dict[str, Path]:
    stem = safe_name(input_path.stem)
    return {fmt: outdir / f"{stem}.{fmt}" for fmt in formats}


def write_manifests(paths: dict[str, Path], planned: Sequence[PlannedFile]) -> None:
    for fmt, path in paths.items():
        if fmt == "json":
            write_json_manifest(path, planned)
        elif fmt == "csv":
            write_csv_manifest(path, planned)
        elif fmt == "m3u":
            write_m3u_manifest(path, planned)
        elif fmt == "cue":
            write_cue_manifest(path, planned)
        else:
            raise UserError(f"Unsupported manifest format: {fmt}")


def manifest_rows(planned: Sequence[PlannedFile]) -> list[dict[str, object]]:
    rows = []
    for item in planned:
        segment = item.segment
        rows.append(
            {
                "index": item.output_index,
                "total": item.total_outputs,
                "file": str(item.path.name),
                "chapter": segment.chapter_index,
                "part": segment.part_index,
                "part_count": segment.part_count,
                "title": segment.title,
                "metadata_title": segment.metadata_title,
                "start": round(segment.start, 6),
                "end": round(segment.end, 6),
                "duration": round(segment.duration, 6),
                "end_reason": segment.end_reason,
            }
        )
    return rows


def write_json_manifest(path: Path, planned: Sequence[PlannedFile]) -> None:
    path.write_text(
        json.dumps({"files": manifest_rows(planned)}, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def write_csv_manifest(path: Path, planned: Sequence[PlannedFile]) -> None:
    rows = manifest_rows(planned)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()) if rows else [])
        writer.writeheader()
        writer.writerows(rows)


def write_m3u_manifest(path: Path, planned: Sequence[PlannedFile]) -> None:
    lines = ["#EXTM3U"]
    for item in planned:
        segment = item.segment
        lines.append(f"#EXTINF:{int(round(segment.duration))},{segment.metadata_title}")
        lines.append(item.path.name)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_cue_manifest(path: Path, planned: Sequence[PlannedFile]) -> None:
    lines = []
    for item in planned:
        segment = item.segment
        lines.append(f'FILE "{quote_cue(item.path.name)}" WAVE')
        lines.append(f"  TRACK {item.output_index:02d} AUDIO")
        lines.append(f'    TITLE "{quote_cue(segment.metadata_title)}"')
        lines.append("    INDEX 01 00:00:00")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def print_plan(
    planned: Sequence[PlannedFile],
    manifest_outputs: dict[str, Path],
    cover_output: Optional[Path],
) -> None:
    for item in planned:
        segment = item.segment
        print(
            f"[{item.output_index}/{item.total_outputs}] "
            f"{display_time(segment.start)} -> {display_time(segment.end)} "
            f"({display_time(segment.duration)}, {segment.end_reason}) "
            f"{item.path}"
        )

    for fmt, path in manifest_outputs.items():
        print(f"Manifest ({fmt}): {path}")
    if cover_output:
        print(f"Cover: {cover_output}")


def total_duration(segments: Sequence[Segment]) -> float:
    return sum(segment.duration for segment in segments)


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        args = parse_args(argv)
        if not args.input.is_file():
            raise UserError(f"Input file not found: {args.input}")

        require_tool("ffprobe")
        require_tool("ffmpeg")

        data = ffprobe_json(args.input)
        available_audio_streams = audio_streams(data)
        if args.audio_stream >= len(available_audio_streams):
            raise UserError(
                f"Audio stream {args.audio_stream} was requested, but only "
                f"{len(available_audio_streams)} audio stream(s) were found."
            )

        chapters, chapter_source = load_chapters(args.input, data, args.chapters_file)
        chapters = selected_chapters(chapters, args.chapter_range, args.only)
        if not chapters:
            raise UserError("No chapters selected.")

        suffix = output_suffix(args.input, args.output_ext, args.codec)
        warn_for_codec_container(args.input, suffix, args.output_ext, args.codec)

        max_seconds = args.max_minutes * 60 if args.max_minutes is not None else None
        cover = cover_stream(data)
        include_cover = cover is not None and not args.no_cover
        cover_output = None
        if args.extract_cover:
            if cover is None:
                warn("No embedded cover image found; nothing will be extracted.")
            else:
                cover_output = args.cover_output or default_cover_path(args.output_dir, cover)

        if not args.quiet:
            print(
                f"Loaded {len(chapters)} chapter(s) from {chapter_source}; "
                f"planning output..."
            )

        segments = build_segments(
            args.input,
            chapters,
            max_seconds,
            args.silence_search_seconds,
            args.audio_stream,
            args.silence_threshold,
            args.min_silence_seconds,
            args.balance_parts,
            args.quiet,
        )
        planned = plan_files(segments, args.output_dir, suffix, args.name_template)
        manifest_outputs = manifest_paths(args.output_dir, args.input, args.manifest)

        all_outputs = [item.path for item in planned] + list(manifest_outputs.values())
        if cover_output:
            all_outputs.append(cover_output)
        ensure_unique_paths(all_outputs)

        if args.dry_run:
            print_plan(planned, manifest_outputs, cover_output)
            print(
                f"Dry run: would create {len(planned)} audio file(s), "
                f"{len(manifest_outputs)} manifest(s), total duration "
                f"{display_time(total_duration(segments))}."
            )
            return 0

        check_existing_outputs(all_outputs, args.force)
        args.output_dir.mkdir(parents=True, exist_ok=True)
        if cover_output:
            cover_output.parent.mkdir(parents=True, exist_ok=True)

        split_files(
            args.input,
            planned,
            args.audio_stream,
            args.codec,
            args.bitrate,
            cover,
            include_cover,
            args.force,
            args.jobs,
            args.quiet,
        )

        if cover_output and cover:
            if not args.quiet:
                print(f"Extracting cover: {cover_output}")
            extract_cover(args.input, cover, cover_output, args.force)

        if manifest_outputs:
            if not args.quiet:
                for fmt, path in manifest_outputs.items():
                    print(f"Writing {fmt} manifest: {path}")
            write_manifests(manifest_outputs, planned)

        if not args.quiet:
            print(
                f"Done: created {len(planned)} audio file(s), "
                f"{len(manifest_outputs)} manifest(s), total duration "
                f"{display_time(total_duration(segments))}."
            )

        return 0
    except UserError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
