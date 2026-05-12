import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import split_chaptered_audio as sca


class SplitChapteredAudioTests(unittest.TestCase):
    def test_help_command_prints_help_and_exits(self) -> None:
        output = io.StringIO()
        with self.assertRaises(SystemExit) as raised, redirect_stdout(output):
            sca.parse_args(["help"])

        self.assertEqual(raised.exception.code, 0)
        self.assertIn("Split a chaptered audiobook", output.getvalue())

    def test_output_suffix_defaults(self) -> None:
        self.assertEqual(sca.output_suffix(Path("book.m4b"), None), ".m4a")
        self.assertEqual(sca.output_suffix(Path("book.m4b"), None, "mp3"), ".mp3")
        self.assertEqual(sca.output_suffix(Path("book.wav"), "mp3"), ".mp3")

    def test_manifest_formats_accept_repeated_and_comma_values(self) -> None:
        parser = sca.build_parser()

        self.assertEqual(
            sca.parse_manifest_formats(["json,csv", "m3u"], parser),
            ["json", "csv", "m3u"],
        )
        self.assertEqual(
            sca.parse_manifest_formats(["all"], parser),
            ["json", "csv", "m3u", "cue"],
        )

    def test_jobs_argument_is_parsed(self) -> None:
        args = sca.parse_args(["book.m4b", "--jobs", "3"])

        self.assertEqual(args.jobs, 3)

    def test_balanced_ranges_avoid_tiny_final_part(self) -> None:
        ranges = sca.chapter_ranges(
            start=0,
            end=61 * 60,
            max_seconds=30 * 60,
            search_window_seconds=30,
            silences=[],
            balance_parts=True,
        )

        durations = [split.end - split.start for split in ranges]
        self.assertEqual(len(durations), 3)
        self.assertTrue(all(duration <= 30 * 60 for duration in durations))
        self.assertTrue(all(duration > 20 * 60 for duration in durations))

    def test_no_balance_ranges_can_leave_tiny_final_part(self) -> None:
        ranges = sca.chapter_ranges(
            start=0,
            end=61 * 60,
            max_seconds=30 * 60,
            search_window_seconds=30,
            silences=[],
            balance_parts=False,
        )

        durations = [round(split.end - split.start) for split in ranges]
        self.assertEqual(durations, [1800, 1800, 60])

    def test_balanced_ranges_prefer_nearby_silence(self) -> None:
        ranges = sca.chapter_ranges(
            start=0,
            end=60 * 60,
            max_seconds=30 * 60,
            search_window_seconds=30,
            silences=[sca.SilenceInterval(1790, 1810)],
            balance_parts=True,
        )

        self.assertEqual(len(ranges), 2)
        self.assertEqual(ranges[0].end, 1800)
        self.assertEqual(ranges[0].end_reason, "silence")

    def test_build_segments_scans_only_boundary_window(self) -> None:
        calls = []

        def fake_detect_silences(
            input_path: Path,
            search_start: float,
            search_end: float,
            audio_stream: int,
            silence_threshold: str,
            min_silence_seconds: float,
        ) -> list[sca.SilenceInterval]:
            calls.append((search_start, search_end))
            return [sca.SilenceInterval(1790, 1810)]

        with patch.object(sca, "detect_silences", side_effect=fake_detect_silences):
            segments = sca.build_segments(
                Path("book.m4b"),
                [sca.Chapter(index=1, title="Long", start=0, end=3600)],
                max_seconds=1800,
                search_window_seconds=30,
                audio_stream=0,
                silence_threshold="-40dB",
                min_silence_seconds=0.5,
                balance_parts=True,
                quiet=True,
            )

        self.assertEqual(
            [(segment.start, segment.end) for segment in segments],
            [(0, 1800), (1800, 3600)],
        )
        self.assertEqual(calls, [(1799.5, 1800.5)])

    def test_parse_cue_chapters(self) -> None:
        chapters = sca.parse_cue_chapters(
            """
FILE "book.m4b" WAVE
  TRACK 01 AUDIO
    TITLE "Opening"
    INDEX 01 00:00:00
  TRACK 02 AUDIO
    TITLE "Second"
    INDEX 01 01:02:00
""",
            duration=180,
        )

        self.assertEqual([chapter.title for chapter in chapters], ["Opening", "Second"])
        self.assertEqual(chapters[0].start, 0)
        self.assertEqual(chapters[0].end, 62)
        self.assertEqual(chapters[1].end, 180)

    def test_parse_ffmetadata_chapters(self) -> None:
        chapters = sca.parse_ffmetadata_chapters(
            r"""
;FFMETADATA1
[CHAPTER]
TIMEBASE=1/1000
START=0
END=60000
title=Intro\=One
[CHAPTER]
TIMEBASE=1/1000
START=60000
END=120000
title=Two
""",
            duration=None,
        )

        self.assertEqual(chapters[0].title, "Intro=One")
        self.assertEqual(chapters[0].end, 60)
        self.assertEqual(chapters[1].start, 60)

    def test_selected_chapters_supports_ranges_and_lists(self) -> None:
        chapters = [
            sca.Chapter(index=i, title=f"Chapter {i}", start=i * 10, end=i * 10 + 10)
            for i in range(1, 6)
        ]

        selected = sca.selected_chapters(chapters, "2-3", "5")
        self.assertEqual([chapter.index for chapter in selected], [2, 3, 5])

    def test_name_template_is_sanitized(self) -> None:
        segment = sca.Segment(
            chapter_index=7,
            part_index=2,
            part_count=3,
            title="Bad/Name: Test",
            start=0,
            end=10,
            end_reason="balanced",
        )

        self.assertEqual(
            sca.output_name(segment, ".m4a", 4, 9, "{index:02d} - {safe_title}"),
            "04 - BadName Test.m4a",
        )


if __name__ == "__main__":
    unittest.main()
