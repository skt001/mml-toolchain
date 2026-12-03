#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = ["numpy", "soundfile", "sounddevice"]
# ///
r"""scoreplay.py - Interpret a score string according to its format and play a sine wave or write it to a file.

Score format (summary):
  One character represents one unit. 0x21-0x7E are notes (character code = MIDI note number;
  A4 = 69 = 440 Hz); 0x20 is a rest.
  STX (\$02) enables connection mode and ETX (\$03) disables it. While enabled, each note connects
  to the previous note (same pitch = tie, different pitch = legato). CR (\$0D) loops to the start;
  NUL (\$00) ends playback.
  In text input, write control codes and notes that need escaping as \$HH. Binary input can contain
  raw byte values. Reserved controls are ignored.

Multiple tracks can be played and mixed simultaneously. Append a track number to option names
(-i / -i2 / -i3 ..., -e2, --tick2, --gain2, etc.). Stdout is unused; diagnostics go to stderr.
Exit codes: 0=success / 1=I/O or playback failure / 2=invalid usage.
"""
import argparse
import math
import os
import re
import sys

SR = 44100            # Sample rate.
TICK_SEC = 1.0 / 60   # One tick is 1/60 second.
RAMP_SEC = 0.005      # Ramp used to prevent clicks at note boundaries.
SILENT = 0x20         # Rest.
HEX = b"0123456789abcdefABCDEF"
FORMATS = {".wav": ("WAV", "PCM_16"), ".ogg": ("OGG", "VORBIS"), ".mp3": ("MP3", "MPEG_LAYER_III")}

# --- spec:begin (generated from the English documentation; do not edit by hand) ---
SPEC_TEXTS = {
    "score": r"""Score notation

A score is a sequence of characters representing notes. Each character represents one unit of
duration, the smallest score duration.

■ 1. Common notation

▼ 1.1 Representations

Two representations encode the same score:

・Text: printable characters (`!` through `~`) and spaces. Write control codes as `\$HH` (a
  backslash, dollar sign, and two hexadecimal digits).
・Binary: write control codes as their raw bytes.

▼ 1.2 Character meanings

| Item         | Representation                                     | Example                      |
|--------------|----------------------------------------------------|------------------------------|
| Note         | Character `!` through `~` (0x21-0x7E); its byte    | `<` (60, middle C), `A` (65) |
|              | value is the MIDI note number (60 is middle C)     |                              |
| Rest         | Space (0x20)                                       |                              |
| Control code | 0x00-0x1F and 0x7F-0xFF; in text, write as `\$HH`  | `\$0D`                       |

▼ 1.3 Control codes

Control codes are not normally visible or convenient to enter as text.

| Text form    | Name     | Meaning                                         |
|--------------|----------|-------------------------------------------------|
| `\$00`       | NUL      | Stop here                                       |
| `\$0D`       | CR       | Return to the beginning (loop)                  |
| `\$02`       | STX      | Begin a connection                              |
| `\$03`       | ETX      | End a connection                                |
| Other values | Reserved | Ignore and continue, including values 0x80-0xFF |

▼ 1.4 Connections (ties and legato)

A tie joins notes of the same pitch into one longer note. Legato smoothly connects notes of
different pitches.

Between `\$02` (STX) and `\$03` (ETX), each note connects to the previous note.

・A space (rest) can also be connected.
・Connection starts with the note after STX; it does not connect to a note before STX.

▼ 1.5 Special handling of `\`

Backslash is special as the start of a `\$HH` escape.

・It is interpreted as `\$HH` only when followed by `$` and two hexadecimal digits. Hex digits are
  case-insensitive (`\$0D` and `\$0d` are equivalent).
・The note represented by backslash (0x5C) must be written as `\$5C` in either representation.
・A backslash that does not begin a valid escape is ignored, and parsing continues with the next
  character.
・Other notes can also be written as `\$HH`; `A` and `\$41` are equivalent.

▼ 1.6 Loops and end of score

・CR returns to the beginning. If a connection is active, it remains active across the loop,
  connecting the first note of the next iteration to the previous note. Put ETX before CR to end the
  connection.
・Playback ends at NUL or at the end of the score.

▼ 1.7 Not specified by the score

The score does not define the duration of a unit, tempo, note frequencies, instrument sounds, or how
legato transitions sound.

■ 2. Score input accepted by score2mml and scoreplay

・Provide a score as a file (`-i FILE`), standard input (`-i -`), or a command-line expression (
  `-e TEXT`). Text and binary representations are both supported.
・The following are ignored:
  ・A backslash that does not form a `\$HH` escape.
  ・Reserved control codes.
  ・Data after NUL.
  ・Data after CR.
・Every byte is either ignored or interpreted as a note, rest, or control code; malformed bytes do
  not cause an error.

▼ 2.1 scoreplay input

・Multiple tracks (one score per input) can play simultaneously. Number tracks with `-i`, `-i2`,
  `-i3`, ... or `-e`, `-e2`, `-e3`, .... Standard input can be used for only one track.
・CR loops are limited by `--max-loops` and `--max-sec`.
・Playback options set the unit duration (`--tick`), speed (`--speed`), and volume (`--gain` per
  track, `--vol` overall).

■ 3. Examples

Text scores:

| Score         | Meaning                                                                          |
|---------------|----------------------------------------------------------------------------------|
| `AAA`         | Play `A` three times                                                             |
| `\$02AAA\$03` | Play `A` once for three units                                                    |
| `\$02ABC\$03` | Play `A`; connect `B` and `C` to the preceding note                              |
| `\$02A B\$03` | Play `A`, then connect a rest and `B`                                            |
| `A\$02A\$0D`  | Play the first `A`, then begin a connection with the next `A`; on subsequent     |
|               | loops, each `A` connects to the preceding note                                   |
""",
}
# --- spec:end ---

USAGE_TEXT = r"""Usage:
  uv run scoreplay.py -e 'score'                                 Play directly
  uv run scoreplay.py -i track1.txt -i2 track2.txt               Mix multiple files
  uv run scoreplay.py -i track1.txt --tick 16 --gain 80 -i2 track2.txt --tick2 16 --gain2 40 --vol 80 --speed 150
  uv run scoreplay.py --spec score                               Show score notation
See -h for details and more examples."""

EPILOG = r"""Use --spec score to display the score notation.

Tracks:
  For track 2 and later, append the track number to option names (-i2 -e2 --tick2 --gain2 ...).
  --tick (unit duration) and --gain (volume) are per-track; --speed and --vol apply globally.
  A larger --tick is slower, while a larger --speed is faster.

Examples:
  uv run scoreplay.py -e 'AAAA'                  Play directly (A four times)
  uv run scoreplay.py -i track1.txt -i2 track2.txt
  uv run scoreplay.py -i track1.txt --tick 16 --gain 80 -i2 track2.txt --tick2 16 --gain2 40
  uv run scoreplay.py -i input.txt --speed 50    Play at half speed (typical: 25 50 100 150 200)
  uv run scoreplay.py -i input.txt -o out.wav    Write a WAV file (.mp3 / .ogg also supported)
  cat track1.txt | uv run scoreplay.py -i -      Read from stdin (one track only)

Exit codes: 0=success / 1=I/O or playback failure / 2=invalid usage
"""


def tokenize(data):
    r"""Convert bytes to character codes, resolving \$HH escapes first."""
    codes = []
    bad = 0
    i = 0
    n = len(data)
    while i < n:
        b = data[i]
        if b == 0x5C:  # '\'
            m = data[i + 1:i + 4]
            if len(m) == 3 and m[0] == 0x24 and m[1] in HEX and m[2] in HEX:
                codes.append(int(m[1:].decode("ascii"), 16))
                i += 4
                continue
            bad += 1  # Ignore backslashes that do not begin a valid \$HH escape.
            i += 1
            continue
        codes.append(b)
        i += 1
    return codes, bad


def interpret(codes, max_loops, max_slots):
    """Interpret a score and return (note, type) pairs: A=attack, T=tie, L=legato."""
    n = len(codes)
    slots = []
    connected = False
    prev = None
    pos = 0
    loops = 0
    idle = 0       # Tokens processed since the last note.
    reserved = 0
    stop = "end of score"
    while pos < n:
        c = codes[pos]
        pos += 1
        idle += 1
        if idle > 2 * n + 2:
            stop = "loop with no notes"
            break
        if c == 0x00:
            stop = "NUL"
            break
        if c == 0x0D:
            if max_loops and loops >= max_loops:
                stop = "maximum loop count"
                break
            loops += 1
            pos = 0
            continue
        if c == 0x02:
            if not connected:
                connected = True
                prev = None
            continue
        if c == 0x03:
            connected = False
            continue
        if SILENT <= c <= 0x7E:
            if len(slots) >= max_slots:
                stop = "maximum duration"
                break
            if connected and prev is not None:
                kind = "T" if c == prev else "L"
            else:
                kind = "A"
            slots.append((c, kind))
            prev = c
            idle = 0
            continue
        reserved += 1  # Ignore reserved control codes.
    return slots, stop, reserved


def render(slots, unit_sec, amp):
    import numpy as np

    n = len(slots)
    if n == 0:
        return np.zeros(0, dtype=np.float32)

    bounds = np.round(np.arange(n + 1) * unit_sec * SR).astype(np.int64)
    lens = np.diff(bounds)
    notes = np.array([s[0] for s in slots], dtype=np.float64)
    silent = notes == SILENT
    freq = np.repeat(np.where(silent, 0.0, 440.0 * 2.0 ** ((notes - 69) / 12.0)), lens)
    gain = np.repeat((~silent).astype(np.float64), lens)

    ramp = max(1, int(RAMP_SEC * SR))
    for i in range(n + 1):
        if 0 < i < n and slots[i][1] != "A" and not silent[i] and not silent[i - 1]:
            continue
        b = bounds[i]
        r_out = min(ramp, int(lens[i - 1]) // 2) if i > 0 else 0
        r_in = min(ramp, int(lens[i]) // 2) if i < n else 0
        if r_out:
            gain[b - r_out:b] *= np.linspace(1.0, 0.0, r_out)
        if r_in:
            gain[b:b + r_in] *= np.linspace(0.0, 1.0, r_in)

    phase = np.cumsum(2.0 * np.pi * freq / SR)
    sig = np.sin(phase) * gain * amp
    return sig.astype(np.float32)


def write_file(path, data):
    import soundfile as sf

    fmt, sub = FORMATS[os.path.splitext(path)[1].lower()]
    if fmt not in sf.available_formats():
        raise RuntimeError(f"The installed libsndfile does not support {fmt} output. Use .wav or .ogg.")
    sf.write(path, data, SR, format=fmt, subtype=sub)


def play(data):
    try:
        import sounddevice as sd
    except Exception as e:
        raise RuntimeError(f"Could not initialize direct playback ({e}). Write to a file with -o instead.")
    try:
        sd.play(data, SR)
        sd.wait()
    except KeyboardInterrupt:
        sd.stop()
    except Exception as e:
        raise RuntimeError(f"Playback failed ({e}). Write to a file with -o instead.")


# Match a trailing track number in per-track options (-i -e --input --expr --tick --gain).
TRACK_OPTION = re.compile(r"^(?:-[ie]|--(?:input|expr|tick|gain))(\d+)(?:=.*)?$")


def build_parser(track_indices):
    p = argparse.ArgumentParser(
        prog="scoreplay.py",
        description="Interpret a score string according to its format and play it or write it to a file (multiple tracks supported).",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    p.add_argument("-o", "--output", metavar="FILE", help="Output file (.wav / .mp3 / .ogg; overwrites existing files); play directly by default")
    p.add_argument("--vol", type=float, default=100.0, metavar="N", help="Master volume, 0-100 (default: 100)")
    p.add_argument("--speed", type=int, default=100, metavar="PERCENT",
                   help="Speed for all tracks (percent, 1-1000, default: 100). 50=half speed, 200=double speed; opposite direction from --tick.")
    p.add_argument("--max-loops", type=int, default=3, metavar="N",
                   help="Maximum number of CR loops (default: 3; 0 means unlimited)")
    p.add_argument("--max-sec", type=float, default=600.0, metavar="S",
                   help="Maximum generated duration in seconds (default: 600; always enforced)")
    p.add_argument("--usage", action="store_true", help="Show brief usage and exit")
    p.add_argument("--spec", choices=sorted(SPEC_TEXTS), metavar="TOPIC",
                   help="Show the specification and exit (score: score notation)")

    for idx in sorted(track_indices):
        suffix = "" if idx == 1 else str(idx)
        first = idx == 1
        hide = argparse.SUPPRESS
        p.add_argument(f"-i{suffix}", f"--input{suffix}", dest=f"input{suffix}", default=None, metavar="FILE",
                       help="Input score file (read as bytes); use - for stdin (one track only)" if first else hide)
        p.add_argument(f"-e{suffix}", f"--expr{suffix}", dest=f"expr{suffix}", default=None, metavar="TEXT",
                       help="Score supplied directly on the command line" if first else hide)
        p.add_argument(f"--tick{suffix}", type=float, dest=f"tick{suffix}", default=30.0, metavar="N",
                       help="Duration of one unit in 1/60-second ticks (default: 30); larger is slower" if first else hide)
        p.add_argument(f"--gain{suffix}", type=float, dest=f"gain{suffix}", default=50.0, metavar="N",
                       help="Track volume, 0-100 (default: 50)" if first else hide)
    return p


def parse_args(argv):
    argv = sys.argv[1:] if argv is None else list(argv)
    track_indices = {1}
    for arg in argv:
        m = TRACK_OPTION.match(arg)
        if m and int(m.group(1)) >= 2:
            track_indices.add(int(m.group(1)))
    p = build_parser(track_indices)
    args = p.parse_args(argv)  # Unknown options and positional arguments are invalid usage (exit code 2).
    if args.spec:
        sys.stdout.write(SPEC_TEXTS[args.spec])
        sys.exit(0)

    if args.usage:
        print(USAGE_TEXT)
        sys.exit(0)

    tracks = []
    for idx in sorted(track_indices):
        suffix = "" if idx == 1 else str(idx)
        inp = getattr(args, f"input{suffix}")
        expr = getattr(args, f"expr{suffix}")
        tick = getattr(args, f"tick{suffix}")
        gain = getattr(args, f"gain{suffix}")
        if inp is None and expr is None:
            if idx == 1 and len(track_indices) == 1:
                continue
            p.error(f"Track {idx} has no input; specify -i{suffix} or -e{suffix}.")
        if inp is not None and expr is not None:
            p.error(f"Track {idx} has both file input (-i{suffix}) and score expression (-e{suffix}).")
        if not math.isfinite(tick) or tick <= 0:
            p.error(f"--tick{suffix} for track {idx} must be a finite number greater than 0.")
        if not 0 <= gain <= 100:
            p.error(f"--gain{suffix} for track {idx} must be between 0 and 100.")
        tracks.append({"id": idx, "input": inp, "expr": expr, "tick": tick, "gain": gain})

    if not tracks:
        p.error("No input specified; use -i FILE or -e TEXT.")
    if sum(1 for t in tracks if t["input"] == "-") > 1:
        p.error("Standard input (-i -) can be used for only one track.")
    if not 0 <= args.vol <= 100:
        p.error("--vol must be between 0 and 100.")
    if not 1 <= args.speed <= 1000:
        p.error("--speed must be between 1 and 1000.")
    if args.max_loops < 0 or not math.isfinite(args.max_sec) or args.max_sec <= 0:
        p.error("--max-loops must be non-negative and --max-sec must be a finite number greater than 0.")
    for track in tracks:
        unit_sec = track["tick"] * TICK_SEC * 100.0 / args.speed
        if not math.isfinite(unit_sec) or unit_sec <= 0:
            p.error(f"--tick for track {track['id']} results in an invalid unit duration.")
        if not math.isfinite(args.max_sec / unit_sec):
            p.error(f"--max-sec is too large relative to --tick for track {track['id']}.")
    if args.output and os.path.splitext(args.output)[1].lower() not in FORMATS:
        p.error("The -o extension must be .wav, .mp3, or .ogg.")
    return args, tracks


def main(argv=None):
    args, tracks = parse_args(argv)

    import numpy as np

    rendered_signals = []
    for t in tracks:
        if t["input"] is not None:
            try:
                if t["input"] == "-":
                    data = sys.stdin.buffer.read()
                else:
                    with open(t["input"], "rb") as f:
                        data = f.read()
            except OSError as e:
                print(f"scoreplay: Could not read input ({t['input']}): {e}", file=sys.stderr)
                return 1
        else:
            data = os.fsencode(t["expr"])

        unit_sec = t["tick"] * TICK_SEC * 100.0 / args.speed
        codes, bad = tokenize(data)
        slots, stop, reserved = interpret(codes, args.max_loops, int(args.max_sec / unit_sec))
        print(f"[scoreplay: Track {t['id']}] {len(slots)} notes / {len(slots) * unit_sec:.2f} seconds / stop: {stop}"
              f" / ignored backslashes: {bad} / ignored reserved controls: {reserved}", file=sys.stderr)

        if slots:
            rendered_signals.append(render(slots, unit_sec, t["gain"] / 100.0))

    if not rendered_signals:
        print("[scoreplay] No notes to play.", file=sys.stderr)
        return 0

    max_len = max(len(sig) for sig in rendered_signals)
    mixed_sig = np.zeros(max_len, dtype=np.float32)
    for sig in rendered_signals:
        mixed_sig[:len(sig)] += sig
    mixed_sig *= (args.vol / 100.0)
    np.clip(mixed_sig, -1.0, 1.0, out=mixed_sig)  # Clip summed signal at the supported amplitude limits.

    try:
        if args.output:
            write_file(args.output, mixed_sig)
            print(f"[scoreplay] Wrote output: {args.output}", file=sys.stderr)
        else:
            play(mixed_sig)
    except RuntimeError as e:
        print(f"scoreplay: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
