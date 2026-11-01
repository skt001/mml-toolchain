#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""score2mml -- Convert a score string back to monophonic MML.

Interpret the score according to its format:
  - 0x21-0x7E are notes (character code = MIDI note number), 0x20 is a rest, and
    0x00-0x1F and 0x7F-0xFF are control codes.
  - A backslash followed by $ and two hex digits is one \\$HH escape. Other backslashes are ignored.
    The same rule applies to binary input.
  - STX (\\$02) enables connection mode and ETX (\\$03) disables it. This is a boolean state;
    repeated markers are not paired. While enabled, each note connects to the previous one
    (same pitch = tie, different pitch = legato).
  - CR (\\$0D) loops to the beginning. NUL (\\$00) ends the score. Reserved controls are ignored.

MML conversion:
  - Preserve pitch, order, duration (in units), ties/legato (&), and looping (leading L).
  - Scores have no intrinsic unit length. Use --unit N to write one unit as a 1/N whole note;
    relative durations are the same for any N.
  - By default, stop and request confirmation for scores that MML cannot represent
    (a rest connected to another event, or a loop while connection mode is active).
    Use --lossy to accept and remove those connections.

Stdout contains only MML; diagnostics go to stderr.
Exit codes: 0=success / 1=processing or I/O failure / 2=invalid usage /
3=conversion needs user input (no MML output).
"""
from __future__ import annotations

import argparse
import os
import sys
from collections import Counter
from dataclasses import dataclass

# --- spec:begin (generated from the English documentation; do not edit by hand) ---
SPEC_TEXTS = {
    "mml": r"""MML notation used by this toolchain

MML represents pitches and durations as text. It consists of one or more monophonic tracks (one note
at a time), separated by `;`.

■ 1. Common notation

| Notation        | Meaning                                                       | Example        |
|-----------------|---------------------------------------------------------------|----------------|
| `c d e f g a b` | Notes; case-insensitive                                       | `c` `C`        |
| `+`             | Place after a note to raise it by one semitone                | `c+`           |
| Number          | Duration as a denominator of a whole note; any integer >= 1   | `c8` `c3`      |
| `.`             | Dotted duration; can be repeated                              | `c4.` `c8..`   |
| `r`             | Rest; case-insensitive and may have a duration                | `r4` `R`       |
| `l`             | Set the default duration for following notes; requires a      | `l8` `l8.`     |
|                 | number and can be dotted. Initial default: `l4`               |                |
| `o`             | Set the octave for following notes; non-negative integer.     | `o5`           |
|                 | Initial octave: `o4`                                          |                |
| `&`             | Connect to the previous note: same pitch is a tie, different  | `c&c` `c&d`    |
|                 | pitch is legato                                               |                |
| `L`             | Loop from the beginning of the song; place before the first   | `L c d`        |
|                 | note or rest                                                  |                |
| `//`            | Comment through the end of the line                           | `c // comment` |
| `;`             | Separate tracks                                               | `c d ; e f`    |

・If a note omits its duration, the default duration is used. A dot without a duration adds a dot to
  the default duration. With `l4`, `c.` is a dotted quarter note; with `l4.`, `c.` is double-dotted.
・`o4c` is middle C (MIDI note 60).
・Place `&` between notes. Whitespace or an octave command may occur between `&` and the next note (
  `c & d`, `c&o5c`).
・Whitespace and line breaks are ignored.

■ 2. Notation produced by score2mml

The output uses the common notation as follows:

・The most common duration is set at the beginning with `l` (for example, `l16`). It is omitted when
  it is `l4`; notes matching the default omit their duration.
・Looping scores start with `L`.
・Dotted durations are used (for example, `f8.`); other durations are split and tied (for example,
  `f&f16`).
・`o` is emitted only when the octave changes.
・Sharps use `+`.
・`;` and comments are not emitted.

| Score           | MML output     |
|-----------------|----------------|
| `\$02AAA\$03BC` | `l16 f8. f+ g` |
| `\$02ABC\$03`   | `l16 f&f+&g`   |
| `A\$0D`         | `L l16 f`      |

See the score specification for the score notation.
""",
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

NOTE_MIN, NOTE_MAX = 0x21, 0x7E
REST = 0x20
STX, ETX, CR, NUL = 0x02, 0x03, 0x0D, 0x00
EXIT_OK, EXIT_FAILURE, EXIT_USAGE, EXIT_DECISION = 0, 1, 2, 3
NAMES = ("c", "c+", "d", "d+", "e", "f", "f+", "g", "g+", "a", "a+", "b")
MAX_DOTS = 2
WIDTH = 80


# --------------------------------------------------------------------------
# Diagnostics
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Finding:
    level: str  # "decide" | "warn"
    pos: int | None  # 1-based byte offset from the beginning of the input
    message: str


class Diag:
    def __init__(self) -> None:
        self.items: list[Finding] = []

    def decide(self, pos: int | None, message: str) -> None:
        self.items.append(Finding("decide", pos, message))

    def warn(self, pos: int | None, message: str) -> None:
        self.items.append(Finding("warn", pos, message))

    def decisions(self) -> list[Finding]:
        return [f for f in self.items if f.level == "decide"]

    def accept_decisions(self) -> None:
        self.items = [Finding("warn", f.pos, f.message) if f.level == "decide" else f for f in self.items]


# --------------------------------------------------------------------------
# Character decoding (resolve \$HH escapes)
# --------------------------------------------------------------------------
HEX = b"0123456789abcdefABCDEF"


def resolve_codes(data: bytes, diag: Diag) -> list[tuple[int, int]]:
    """Convert input to (code, start offset) pairs, resolving each \\$HH as one character."""
    codes: list[tuple[int, int]] = []
    i, n = 0, len(data)
    while i < n:
        b = data[i]
        if b == 0x5C:
            if i + 3 < n and data[i + 1] == 0x24 and data[i + 2] in HEX and data[i + 3] in HEX:
                codes.append((int(data[i + 2 : i + 4], 16), i + 1))
                i += 4
            else:
                diag.warn(i + 1, "Ignored a backslash that does not begin a valid \\$HH escape.")
                i += 1
        else:
            codes.append((b, i + 1))
            i += 1
    return codes


# --------------------------------------------------------------------------
# Score interpretation (score rules only; independent of MML)
# --------------------------------------------------------------------------
@dataclass
class Event:
    pitch: int | None  # None = rest
    units: int
    link: bool  # Connected to the next event


def interpret(codes: list[tuple[int, int]], diag: Diag) -> tuple[list[Event], bool]:
    events: list[Event] = []
    connect = False
    prev: int | None = None  # Previous note (including rests); None means undefined
    loop = False
    ignored: Counter = Counter()

    for idx, (code, pos) in enumerate(codes):
        if code == NUL:
            rest = len(codes) - idx - 1
            if rest:
                diag.warn(pos, f"Ignored {rest} character(s) after NUL.")
            break
        if code == CR:
            loop = True
            if connect:
                diag.decide(pos, "Looping while connection mode is active links the first note of each loop to the last. MML cannot represent this; remove the connection.")
            rest = len(codes) - idx - 1
            if rest:
                diag.warn(pos, f"Ignored {rest} character(s) after CR because they are unreachable.")
            break
        if code == STX:
            if not connect:
                connect, prev = True, None  # The previous note is undefined when connection mode starts.
        elif code == ETX:
            connect = False
        elif NOTE_MIN <= code <= NOTE_MAX or code == REST:
            pitch = None if code == REST else code
            if connect and prev is not None:
                if code == prev:  # Same pitch is a tie.
                    events[-1].units += 1
                else:  # Different pitches are legato.
                    if code == REST or prev == REST:
                        diag.decide(pos, "A connection to or from a rest cannot be represented in MML; remove the connection.")
                    else:
                        events[-1].link = True
                    events.append(Event(pitch, 1, False))
            else:
                events.append(Event(pitch, 1, False))
            prev = code
        else:
            ignored[code] += 1  # Reserved control codes, including values >= 0x80, are ignored.
            if ignored[code] == 1:
                diag.warn(pos, f"Ignored reserved control code ${code:02X}.")

    for code, count in ignored.items():
        if count > 1:
            diag.warn(None, f"Ignored all {count} occurrences of reserved control code ${code:02X}.")

    merged: list[Event] = []  # Merge adjacent rests.
    for e in events:
        if merged and e.pitch is None and merged[-1].pitch is None and not merged[-1].link:
            merged[-1].units += e.units
        else:
            merged.append(e)
    return merged, loop


# --------------------------------------------------------------------------
# MML output (MML syntax is handled only in this section)
# --------------------------------------------------------------------------
def piece_of(units: int, n_unit: int) -> tuple[int, int] | None:
    """Return one (denominator, dot count) duration for units, if representable."""
    for dots in range(MAX_DOTS + 1):
        num = n_unit * (2 ** (dots + 1) - 1)
        den = units * (2**dots)
        if num % den == 0 and num // den >= 1:
            return (num // den, dots)
    return None


def split_units(units: int, n_unit: int) -> list[tuple[int, int]]:
    """Split units into representable durations, taking the largest values first."""
    pieces: list[tuple[int, int]] = []
    remaining = units
    biggest = max(1, (n_unit * (2 ** (MAX_DOTS + 1) - 1)) // (2**MAX_DOTS))  # Largest dotted duration for n=1.
    while remaining > 0:
        for c in range(min(remaining, biggest), 0, -1):
            p = piece_of(c, n_unit)
            if p is not None:
                pieces.append(p)
                remaining -= c
                break
    return pieces


def pitch_name(pitch: int, middle_c: int) -> tuple[int, str]:
    semitone = pitch % 12
    octave = (pitch - semitone) // 12 + middle_c - 5
    return octave, NAMES[semitone]


def render_mml(events: list[Event], loop: bool, n_unit: int, middle_c: int) -> str:
    plan = [(e, split_units(e.units, n_unit)) for e in events]
    freq = Counter(p for _, pieces in plan for p in pieces)
    default = max(freq, key=lambda k: (freq[k], -k[1], -k[0])) if freq else (4, 0)

    def length(p: tuple[int, int]) -> str:
        return "" if p == default else f"{p[0]}{'.' * p[1]}"

    words: list[str] = []
    if default != (4, 0):
        words.append(f"l{default[0]}{'.' * default[1]}")
    if loop:
        words.insert(0, "L")
    octave = 4  # Default octave.
    word = ""
    for e, pieces in plan:
        if e.pitch is None:
            words.extend(f"r{length(p)}" for p in pieces)
            continue
        octv, name = pitch_name(e.pitch, middle_c)
        head = ""
        if octv != octave:
            head, octave = f"o{octv}", octv
        body = "&".join(f"{name}{length(p)}" for p in pieces)
        word += head + body
        if e.link:
            word += "&"
        else:
            words.append(word)
            word = ""
    if word:
        words.append(word.rstrip("&"))

    lines: list[str] = []
    line = ""
    for w in words:
        if line and len(line) + 1 + len(w) > WIDTH:
            lines.append(line)
            line = w
        else:
            line = f"{line} {w}" if line else w
    if line:
        lines.append(line)
    return "\n".join(lines)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def _fmt_pos(pos: int | None) -> str:
    return f"Position {pos}: " if pos else ""


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="score2mml.py",
        description=(
            "Convert a score string back to monophonic MML.\n"
            "Write only MML to stdout (or -o); warnings, reports, and errors go to stderr.\n"
            "\n"
            "Use --spec mml and --spec score to display the MML and score notation."
        ),
        epilog=(
            "Scores have no intrinsic unit length. Use --unit N to write one unit as a 1/N whole note.\n"
            "Relative durations are the same for any N; only the notation changes.\n"
            "By default, conversion stops and identifies scores MML cannot represent\n"
            "(a rest connected to another event, or a loop while connection mode is active; exit code 3).\n"
            "Use --lossy to accept and remove those connections.\n"
            "\n"
            "Exit codes: 0=success / 1=processing failure / 2=invalid usage / 3=conversion needs user input (no MML output)\n"
            "\nExamples:\n"
            "  score2mml.py -e '\\$02AAA\\$03BC'\n"
            "  score2mml.py -i song.txt -o song.mml --unit 48"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    src = p.add_argument_group("Input (choose one)")
    src.add_argument("-i", "--input", dest="input_file", metavar="FILE", help="Input score file (read as bytes); use - for stdin")
    src.add_argument("-e", "--expr", metavar="TEXT", help="Score supplied directly on the command line")
    p.add_argument("-o", "--output", metavar="FILE", help="Output file (overwrites existing files); stdout by default")
    p.add_argument("--unit", type=int, default=16, metavar="N", help="Write one unit as a 1/N whole note (default: 16)")
    p.add_argument("--middle-c", type=int, default=4, metavar="N", help="MML octave number for MIDI note 60 (middle C; default: 4)")
    p.add_argument("--lossy", action="store_true", help="Remove connections MML cannot represent and continue")
    p.add_argument("--spec", choices=sorted(SPEC_TEXTS), metavar="TOPIC",
                   help="Show the specification and exit (mml: MML notation / score: score notation)")
    return p


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(errors="replace")
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.spec:
        sys.stdout.write(SPEC_TEXTS[args.spec])
        return EXIT_OK
    if (args.input_file is None) == (args.expr is None):
        parser.error("Specify exactly one input: -i FILE or -e TEXT.")
    if args.unit < 1:
        parser.error("--unit must be a positive integer.")

    try:
        if args.expr is not None:
            data = os.fsencode(args.expr)
        elif args.input_file == "-":
            data = sys.stdin.buffer.read()
        else:
            with open(args.input_file, "rb") as f:
                data = f.read()
    except OSError as e:
        sys.stderr.write(f"Error: Could not read input: {e}\n")
        return EXIT_FAILURE

    diag = Diag()
    events, loop = interpret(resolve_codes(data, diag), diag)

    decisions = diag.decisions()
    if decisions and not args.lossy:
        for f in decisions:
            sys.stderr.write(f"{_fmt_pos(f.pos)}Needs confirmation: {f.message}\n")
        sys.stderr.write(f"Stopped: {len(decisions)} connection(s) cannot be represented in MML. No MML was written.\n")
        sys.stderr.write("  - Use --lossy to remove those connections and continue.\n")
        return EXIT_DECISION
    if args.lossy:
        diag.accept_decisions()

    for f in diag.items:
        sys.stderr.write(f"{_fmt_pos(f.pos)}Warning: {f.message}\n")
    if not events:
        sys.stderr.write("Warning: No notes or rests found; MML output is empty.\n")
    else:
        total = sum(e.units for e in events)
        sys.stderr.write(f"Info: {total} total units, {len(events)} events, loop = {'yes' if loop else 'no'}\n")
        sys.stderr.write(f"Info: Wrote one unit as a 1/{args.unit} whole note.\n")

    mml = render_mml(events, loop, args.unit, args.middle_c)
    try:
        if args.output:
            with open(args.output, "w", encoding="utf-8", newline="") as f:
                f.write(mml + "\n")
        else:
            sys.stdout.write(mml + "\n")
            sys.stdout.flush()
    except OSError as e:
        sys.stderr.write(f"Error: Could not write output: {e}\n")
        return EXIT_FAILURE
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
