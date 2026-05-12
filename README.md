# Split Chaptered Audio

Split a chaptered audiobook or audio file into one file per chapter.

The tool reads embedded chapter metadata with `ffprobe`, creates output files with
`ffmpeg`, and can optionally split long chapters into shorter balanced parts.

## Features

- Reads embedded chapters from audio files such as `.m4b`, `.m4a`, `.mp3`, and `.aac`.
- Falls back to sidecar `.cue`, `.ffmetadata`, or `.ffmeta` files.
- Supports explicit chapter files with `--chapters-file`.
- Selects chapter ranges with `--chapter-range` or `--only`.
- Splits long chapters with `--max-minutes`, preferring nearby silence.
- Copies audio by default, or transcodes to AAC/MP3.
- Preserves embedded cover art by default and can extract it separately.
- Writes optional `json`, `csv`, `m3u`, and `cue` manifests.
- Supports dry runs and parallel output jobs.

## Requirements

- Python 3.9 or newer
- `ffmpeg` and `ffprobe` available on `PATH`

On Debian or Ubuntu:

```sh
sudo apt install ffmpeg
```

On macOS with Homebrew:

```sh
brew install ffmpeg
```

## Installation

From this checkout:

```sh
python3 -m pip install .
```

For development:

```sh
python3 -m pip install -e .
```

You can also install a symlink into `~/.local/bin`:

```sh
./install.sh
```

If the command is not found after using `install.sh`, add `~/.local/bin` to your
`PATH`.

## Usage

```sh
split-chaptered-audio INPUT [OUTPUT_DIR] [options]
```

By default, output is written to `split_chapters/`. Existing output files are not
overwritten unless `--force` is passed.

Basic split:

```sh
split-chaptered-audio book.m4b
```

Write to a specific directory:

```sh
split-chaptered-audio book.m4b split_book
```

Preview work without writing files:

```sh
split-chaptered-audio book.m4b --dry-run
```

Split long chapters into parts no longer than 30 minutes:

```sh
split-chaptered-audio book.m4b split_book --max-minutes 30
```

Transcode to MP3:

```sh
split-chaptered-audio book.m4b split_book --codec mp3 --bitrate 128k
```

Write manifests:

```sh
split-chaptered-audio book.m4b split_book --manifest json,csv --manifest m3u
```

Use an external chapter file:

```sh
split-chaptered-audio book.m4b split_book --chapters-file chapters.cue
```

Only split selected chapters:

```sh
split-chaptered-audio book.m4b split_book --only 1,3,7-9
```

## Output Naming

Default names use the chapter number and title:

```text
001 - Opening.m4a
002 - The Next Chapter.m4a
```

When a chapter is split into parts, the part number is included:

```text
003-01 - Long Chapter.m4a
003-02 - Long Chapter.m4a
```

Customize names with `--name-template`. The extension is added automatically.
Available fields are:

- `{index}`: 1-based output file index
- `{total}`: total output file count
- `{chapter}`: source chapter number
- `{part}`: part number within the source chapter
- `{part_count}`: number of parts for the source chapter
- `{title}`: original chapter title
- `{safe_title}`: filesystem-safe chapter title

Example:

```sh
split-chaptered-audio book.m4b out --name-template "{index:02d} - {safe_title}"
```

## Chapter Sources

The tool uses chapter sources in this order:

1. `--chapters-file`, when provided
2. Embedded chapters from the input file
3. Sidecar files next to the input, named like the input with `.ffmetadata`,
   `.ffmeta`, or `.cue`

CUE sheets require the input duration to be readable because the final chapter end
time is inferred from the source file.

## Development

Run tests with:

```sh
python3 -m unittest
```

The test suite uses the Python standard library only.

## Troubleshooting

If you see `Required tool not found`, install `ffmpeg` and make sure both
`ffmpeg` and `ffprobe` are on `PATH`.

If no chapters are found, pass a supported sidecar file with `--chapters-file` or
place a `.cue`, `.ffmetadata`, or `.ffmeta` file next to the input audio file.

If changing containers with `--codec copy` fails, transcode instead:

```sh
split-chaptered-audio book.m4b out --codec aac --output-ext m4a
```

## License

This project is licensed under the Apache License 2.0. See `LICENSE` for the
full license text.
