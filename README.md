# MML Toolchain

A collection of command-line tools for converting MIDI, monophonic MML, and compact ASCII score strings.

[日本語版 README](README.ja.md)

## Tools

| Tool | Description |
| --- | --- |
| `midi2mml.py` | Convert MIDI files to monophonic MML, one part per channel. |
| `mml2score.py` | Convert monophonic MML to a compact ASCII score. |
| `score2mml.py` | Convert a score string back to monophonic MML. |
| `scoreplay.py` | Play score strings or render them to audio files. |

The tools are standalone Python scripts. They declare their dependencies inline and can be run with [uv](https://docs.astral.sh/uv/).

## Requirements

- Python 3.10 or later
- [uv](https://docs.astral.sh/uv/)
- Audio output dependencies for `scoreplay.py` are installed automatically by uv. Direct playback also requires a working audio device; use `-o` to render a file instead.

## Quick start

Convert a MIDI channel to MML:

```sh
uv run midi2mml.py song.mid -c 1 > channel1.mml
```

Convert MML to a score, then back to MML:

```sh
uv run mml2score.py -e 'l8 o4 cdef' -o score.txt
uv run score2mml.py -i score.txt --unit 16 -o converted.mml
```

Render a score to a WAV file:

```sh
uv run scoreplay.py -i score.txt -o output.wav
```

Run any tool with `--help` for options. Use `--spec mml` or `--spec score` to display the notation specifications supported by that tool.

## Conversion notes

- The default MIDI-to-MML conversion preserves note timing by choosing a primary unit from note boundaries. `--correct` enables best-effort timing corrections that may change or remove notes; `--inspect` reports diagnostics and possible options.
- For inputs that need no semantic changes, MML-to-score conversion preserves durations exactly with the default `--unit auto`. Conversions that would change note content stop for confirmation unless `--lossy` is supplied.
- Score-to-MML conversion stops when a score contains connections that MML cannot represent. `--lossy` accepts removing those connections.
- A score unit has no fixed real-time duration. `scoreplay.py` controls playback timing with `--tick` and `--speed`.

## Specifications

- [MML notation](doc/mml_dialect_en.md) ([日本語](doc/mml_dialect_ja.md))
- [Score format](doc/score_format_en.md) ([日本語](doc/score_format_ja.md))

## License

MIT. See [LICENSE](LICENSE).
