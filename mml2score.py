#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""mml2score -- Convert monophonic MML to a one-line ASCII score.

Score format (summary):
  One character represents one unit. 0x21-0x7E are notes (character code = MIDI note number);
  0x20 is a rest. Text between STX (\\$02) and ETX (\\$03) is connected: repeated pitches are
  tied and different pitches are legato. CR (\\$0D) loops to the beginning; NUL (\\$00) ends.
  Write control characters and the backslash note (0x5C) as \\$HH escapes with --encode escaped.
  With --encode binary, control characters are raw bytes, but the backslash note is still \\$5C
  because a raw backslash that does not start a valid \\$HH escape is ignored.

Layered design (each stage is independent):
  Scanner (lexing) -> expand (repeat expansion) -> interpret (MML semantics)
  -> unit selection -> encode (score encoding) -> render (text representation)
  - interpret does not know the score format; encode does not know MML.
  - Only interpret converts pitches to MIDI note numbers.
  - Only render handles note characters and \\$HH escapes.

Conversion policy:
  - Performance commands not represented in the score (t, v, q, @, etc.) are ignored and reported.
  - By default, stop and request confirmation for transformations that change note content
    (chord reduction, out-of-range notes becoming rests, selecting one of multiple tracks,
    or ignoring L commands after the first). Use --lossy to accept and continue.
  - --unit auto (default) is lossless and uses the GCD of all durations as the unit.

Stdout contains only the score; diagnostics go to stderr.
Exit codes: 0=success / 1=processing failure / 2=invalid usage / 3=conversion needs user input (no score output).
"""
from __future__ import annotations

import argparse
import math
import sys
from bisect import bisect_right
from dataclasses import dataclass, field
from fractions import Fraction
from functools import reduce

Pos = tuple[int, int]  # (line, column), both 1-based

NOTE_MIN, NOTE_MAX = 33, 126  # 0x21..0x7E
SEMITONE = {"c": 0, "d": 2, "e": 4, "f": 5, "g": 7, "a": 9, "b": 11}
CTRL = {"STX": 0x02, "ETX": 0x03, "CR": 0x0D, "NUL": 0x00}
EXIT_OK, EXIT_FAILURE, EXIT_USAGE, EXIT_DECISION = 0, 1, 2, 3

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

■ 2. Notation accepted by mml2score

`mml2score` accepts all common notation, plus the following.

▼ 2.1 Additional notation

| Notation | Meaning                                                            | Example          |
|----------|--------------------------------------------------------------------|------------------|
| `#` `-`  | After a note, `#` raises by one semitone (`+` is equivalent) and   | `c#` `b-` `c++`  |
|          | `-` lowers by one semitone; may be repeated                        |                  |
| `<` `>`  | Lower or raise the octave by one                                   | `<c`             |
| `[` `]N` | Repeat the contents N times; N must be >= 1. Nesting is supported  | `[cd]2`          |
| `/* */`  | Comment                                                            | `c /* note */ d` |
| `'...'`  | Chord                                                              | `'ceg'4`         |

Chord rules:

・Place notes between `'` delimiters and put the duration after the closing delimiter.
・Inside a chord, only notes (with `+`, `#`, or `-`), octave numbers after `o`, `<`, `>`, and
  whitespace are allowed.
・The chord is represented by its highest note; other notes are discarded.
・Octave commands inside a chord affect following notes outside it (`o4 'c o5 e' c`: the final `c`
  is in octave 5).
・A one-note chord (`'c'4`) is equivalent to a regular note.

▼ 2.2 Informational commands

・`t` (tempo): `t120` means 120 quarter notes per minute. Tempo is not encoded in the score, but the
  equivalent rate for the selected score unit is reported.

▼ 2.3 Ignored commands

・Lowercase `v`, `q`, `@`, `s`, `m`, or `w` followed by optional comma-separated numbers
  (performance settings such as `v10`, `v10,20`, `@1`).
・Ineffective `&` commands: after a rest, at the beginning, or at the end.
・`L` after a note or rest.
・All but the highest note in a chord.

▼ 2.4 Invalid input

・Any other character, such as `x`, `h`, or `!`. Uppercase `O`, `T`, `V`, `Q`, `S`, `M`, and `W` are
  also invalid; commands are lowercase except notes `A`-`G`, rest `R`, and loop `L`.
・Zero note or rest duration (`c0`, `r0`).
・Missing duration after `l` (`l`, `l.`).
・Missing or negative octave after `o` (`o`, `o-1`).
・Missing or zero repeat count (`[cd]`, `[cd]0`).
・Unmatched `[` or `]`.
・Unterminated `'` or `/*`.
・Invalid chord contents (such as `r` or a duration number), or an empty chord (`''`).

■ 3. Examples

  l8 o4 cdef g4 r4 c2.
  L l16 o5 c&d&e r8 f4
  [cd]2 e
  o4 c d // two notes
  e
  o4 c > c < < c

・Line 1 sets the default to eighth notes, plays `c d e f`, then a quarter-note `g`, a quarter rest,
  and a dotted half-note `c`.
・Line 2 loops; legato-connects sixteenth notes `c d e`, then plays an eighth rest and a
  quarter-note `f`.
・Line 3 repeats `c d` twice, then plays `e`.
・Lines 4-5: comments run to the end of the line; `e` continues on the next line.
・Line 6 plays `c` in octave 4, `c` one octave higher, then `c` two octaves lower.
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

■ 2. Score output by mml2score

・Consecutive notes of the same pitch (ties) or notes joined by `&` are enclosed by STX and ETX. A
  single-unit note is not enclosed. Rests remain outside connections.
・MML `L` (loop) becomes a trailing CR. `--nul` adds a trailing NUL when not looping.
・Choose an output representation with `--encode`.

| `--encode`          | Representation | Rest   | Control codes | Backslash note |
|---------------------|----------------|--------|---------------|----------------|
| `escaped` (default) | Text           | `\$20` | `\$HH`        | `\$5C`         |
| `spaces`            | Text           | Space  | `\$HH`        | `\$5C`         |
| `binary`            | Binary         | Space  | Raw byte      | `\$5C`         |

・A newline is added only when writing to a terminal, to keep the next prompt on a separate line.
  Files and pipes do not receive a trailing newline.

Example (`escaped`):

| MML                    | Score                                  |
|------------------------|----------------------------------------|
| `l8 o4 cdef g4 r4 c2.` | `<>@A\$02CC\$03\$20\$20\$02<<<<<<\$03` |

`c d e f` map to `<` `>` `@` `A`; `g4` (2 units) becomes `\$02CC\$03`; `r4` becomes `\$20\$20`; and
`c2.` (6 units) becomes `\$02<<<<<<\$03`.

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

USAGE_TEXT = """Usage:
  uv run mml2score.py -e 'l8 o4 cdef'            Convert an MML expression
  uv run mml2score.py -i song.mml -o song.txt    Convert a file and write the result
  uv run mml2score.py -i song.mml --track 2      Convert the second track
  uv run mml2score.py -i song.mml --loop         Create a looping score
  uv run mml2score.py --spec mml                 Show MML notation
  uv run mml2score.py --spec score               Show score notation
See -h for details and more examples."""


# --------------------------------------------------------------------------
# Diagnostics
# --------------------------------------------------------------------------
class MmlError(Exception):
    """Fatal conversion error, such as invalid syntax (exit code 1)."""

    def __init__(self, message: str, pos: Pos | None = None):
        super().__init__(message)
        self.message = message
        self.pos = pos


@dataclass(frozen=True)
class Finding:
    level: str  # "decide" (requires user confirmation) | "warn" | "info"
    category: str
    pos: Pos | None
    message: str


class Diag:
    """Collect diagnostics, recording each position and message only once to deduplicate expansions."""

    def __init__(self) -> None:
        self.items: list[Finding] = []
        self._seen: set[Finding] = set()

    def _add(self, level: str, category: str, pos: Pos | None, message: str) -> None:
        f = Finding(level, category, pos, message)
        if f not in self._seen:
            self._seen.add(f)
            self.items.append(f)

    def decide(self, category: str, pos: Pos | None, message: str) -> None:
        self._add("decide", category, pos, message)

    def warn(self, category: str, pos: Pos | None, message: str) -> None:
        self._add("warn", category, pos, message)

    def info(self, category: str, pos: Pos | None, message: str) -> None:
        self._add("info", category, pos, message)

    def decisions(self) -> list[Finding]:
        return [f for f in self.items if f.level == "decide"]

    def accept_decisions(self) -> None:
        """With --lossy, accept transformations requiring confirmation and treat them as warnings."""
        self.items = [
            Finding("warn", f.category, f.pos, f.message) if f.level == "decide" else f
            for f in self.items
        ]


class Source:
    """Convert character offsets to (line, column)."""

    def __init__(self, text: str) -> None:
        self.starts = [0] + [i + 1 for i, c in enumerate(text) if c == "\n"]

    def pos(self, index: int) -> Pos:
        line = bisect_right(self.starts, index)
        return (line, index - self.starts[line - 1] + 1)


# --------------------------------------------------------------------------
# Lexing
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Length:
    """Duration specification: n is the optional denominator; dots is the dot count."""

    n: int | None
    dots: int


@dataclass(frozen=True)
class Token:
    kind: str
    pos: Pos
    v: object = None


def strip_comments(text: str, src: Source) -> str:
    """Replace comments with spaces while preserving newlines and source positions."""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        if text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            out.append(" " * (j - i))
            i = j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j < 0:
                raise MmlError("Unterminated block comment.", src.pos(i))
            out.append("".join("\n" if c == "\n" else " " for c in text[i : j + 2]))
            i = j + 2
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def _is_digit(c: str) -> bool:
    return "0" <= c <= "9"


class Scanner:
    def __init__(self, text: str, src: Source) -> None:
        self.text, self.src = text, src
        self.n = len(text)
        self.i = 0

    def err(self, msg: str, index: int | None = None) -> MmlError:
        return MmlError(msg, self.src.pos(self.i if index is None else index))

    def peek(self) -> str:
        return self.text[self.i] if self.i < self.n else ""

    def digits(self) -> int | None:
        j = self.i
        while j < self.n and _is_digit(self.text[j]):
            j += 1
        if j == self.i:
            return None
        value = int(self.text[self.i : j])
        self.i = j
        return value

    def accidentals(self) -> int:
        acc = 0
        while self.peek() and self.peek() in "+#-":
            acc += -1 if self.peek() == "-" else 1
            self.i += 1
        return acc

    def length(self) -> Length:
        start = self.i
        num = self.digits()
        if num == 0:
            raise self.err("Duration cannot be zero.", start)
        dots = 0
        while self.peek() == ".":
            dots += 1
            self.i += 1
        return Length(num, dots)

    def chord(self) -> list[tuple]:
        start = self.i
        self.i += 1  # Opening quote.
        members: list[tuple] = []
        while True:
            if self.i >= self.n:
                raise self.err("Unterminated chord quote.", start)
            c = self.text[self.i]
            if c == "'":
                self.i += 1
                break
            if c.isspace():
                self.i += 1
            elif c.lower() in SEMITONE:
                self.i += 1
                members.append(("n", c.lower(), self.accidentals()))
            elif c == "o":
                self.i += 1
                num = self.digits()
                if num is None:
                    raise self.err("Expected an octave number after 'o'.")
                members.append(("o", num))
            elif c in "<>":
                self.i += 1
                members.append(("oct", c))
            else:
                raise self.err(f"Invalid character in chord: {c!r}")
        if not any(m[0] == "n" for m in members):
            raise self.err("Chord contains no notes.", start)
        return members

    def tokens(self) -> list[Token]:
        out: list[Token] = []
        while self.i < self.n:
            c = self.text[self.i]
            pos = self.src.pos(self.i)
            if c.isspace():
                self.i += 1
            elif c.lower() in SEMITONE:  # Note names are case-insensitive.
                self.i += 1
                acc = self.accidentals()
                out.append(Token("note", pos, (c.lower(), acc, self.length())))
            elif c in "rR":  # Rests are also case-insensitive.
                self.i += 1
                out.append(Token("rest", pos, self.length()))
            elif c == "'":
                members = self.chord()
                out.append(Token("chord", pos, (members, self.length())))
            elif c == "l":
                self.i += 1
                ln = self.length()
                if ln.n is None:
                    raise self.err("Expected a duration after 'l'.", self.i - 1)
                out.append(Token("l", pos, ln))
            elif c == "o":
                self.i += 1
                num = self.digits()
                if num is None:
                    raise self.err("Expected an octave number after 'o'.", self.i - 1)
                out.append(Token("o", pos, num))
            elif c in "<>":
                self.i += 1
                out.append(Token("oct", pos, c))
            elif c == "&":
                self.i += 1
                out.append(Token("tie", pos))
            elif c == "[":
                self.i += 1
                out.append(Token("open", pos))
            elif c == "]":
                self.i += 1
                num = self.digits()
                if num is None:
                    raise self.err("Expected a repeat count after ']'.", self.i - 1)
                if num < 1:
                    raise self.err("Repeat count must be at least 1.", self.i - 1)
                out.append(Token("close", pos, num))
            elif c == "L":
                self.i += 1
                out.append(Token("L", pos))
            elif c in "tvq@smw":
                self.i += 1
                nums: list[int] = []
                while True:
                    num = self.digits()
                    if num is None:
                        break
                    nums.append(num)
                    if self.peek() == ",":
                        self.i += 1
                    else:
                        break
                out.append(Token("cmd", pos, (c, nums)))
            else:
                raise self.err(f"Unknown character: {c!r}")
        return out


MAX_EXPANDED_TOKENS = 1_000_000


def expand(tokens: list[Token]) -> list[Token]:
    """Expand [ ... ]N at the token stage so state changes are repeated too."""
    stack: list[list[Token]] = [[]]
    opens: list[Pos] = []
    for t in tokens:
        if t.kind == "open":
            stack.append([])
            opens.append(t.pos)
        elif t.kind == "close":
            if len(stack) == 1:
                raise MmlError("']' has no matching '['.", t.pos)
            body = stack.pop()
            opens.pop()
            if len(stack[-1]) + len(body) * t.v > MAX_EXPANDED_TOKENS:  # type: ignore[operator]
                raise MmlError(f"Repeat expansion exceeds {MAX_EXPANDED_TOKENS} tokens.", t.pos)
            stack[-1].extend(body * t.v)  # type: ignore[operator]
        else:
            stack[-1].append(t)
    if len(stack) > 1:
        raise MmlError("Unclosed '['.", opens[-1])
    return stack[0]


# --------------------------------------------------------------------------
# Track selection (select one track from semicolon-separated MML)
# --------------------------------------------------------------------------
class TrackError(Exception):
    """Raised when --track refers to a track not present in the input (exit code 1)."""


def select_track(body: str, src: Source, track: int | None, diag: Diag) -> str:
    """Replace unselected tracks with spaces while preserving line and column positions."""
    bounds = [-1] + [i for i, c in enumerate(body) if c == ";"] + [len(body)]
    segs = [(bounds[k] + 1, bounds[k + 1]) for k in range(len(bounds) - 1)]
    nonempty = [(a, b) for a, b in segs if body[a:b].strip()]
    count = len(nonempty)
    if count == 0:
        return body
    if track is not None:
        if not 1 <= track <= count:
            raise TrackError(f"Track {track} does not exist (input has {count} track(s)).")
        a, b = nonempty[track - 1]
    else:
        a, b = nonempty[0]
        if count > 1:
            second = nonempty[1][0] + (len(body[nonempty[1][0] : nonempty[1][1]]) - len(body[nonempty[1][0] : nonempty[1][1]].lstrip()))
            diag.decide(
                "track", src.pos(second),
                f"MML input has {count} tracks. Select one; otherwise only the first track is used.",
            )
    return "".join(c if (a <= i < b or c == "\n") else " " for i, c in enumerate(body))


# --------------------------------------------------------------------------
# MML interpretation
# --------------------------------------------------------------------------
@dataclass
class Event:
    kind: str  # "note" | "rest"
    pitch: int | None
    dur: Fraction  # Fraction of a whole note
    pos: Pos
    link: bool = False  # Connected to the next event with &
    link_pos: Pos | None = None


@dataclass
class Parsed:
    events: list[Event]
    loop: bool
    tempos: list[tuple[Pos, int]] = field(default_factory=list)


def interpret(tokens: list[Token], diag: Diag, middle_c: int, invert: bool) -> Parsed:
    events: list[Event] = []
    octave = 4
    default = Length(4, 0)
    loop = False
    tempos: list[tuple[Pos, int]] = []
    tempo_seen: set[Pos] = set()
    cmds: dict[str, list[Pos]] = {}

    def duration(ln: Length) -> Fraction:
        if ln.n is not None:
            n, dots = ln.n, ln.dots
        else:  # Use the default duration (including its dots), then add any explicit dots.
            n, dots = default.n, default.dots + ln.dots
        return Fraction(1, n) * (2 - Fraction(1, 2**dots))  # type: ignore[operator]

    def pitch_of(letter: str, acc: int, octv: int) -> int:
        return 12 * (octv - middle_c + 5) + SEMITONE[letter] + acc

    def add(kind: str, pitch: int | None, dur: Fraction, pos: Pos) -> None:
        if kind == "rest" and events and events[-1].link:
            diag.warn("tie", events[-1].link_pos, "Ignored '&' after a rest.")
            events[-1].link = False
        events.append(Event(kind, pitch, dur, pos))

    def add_rest(pos: Pos, dur: Fraction, why: str) -> None:
        diag.decide("range", pos, why)
        add("rest", None, dur, pos)

    def octave_delta(sym: str) -> int:
        delta = 1 if sym == ">" else -1
        return -delta if invert else delta

    for t in tokens:
        k = t.kind
        if k == "note":
            letter, acc, ln = t.v  # type: ignore[misc]
            dur = duration(ln)
            p = pitch_of(letter, acc, octave)
            if NOTE_MIN <= p <= NOTE_MAX:
                add("note", p, dur, t.pos)
            else:
                add_rest(t.pos, dur, f"Pitch {p} is out of range ({NOTE_MIN}-{NOTE_MAX}); replaced with a rest.")
        elif k == "rest":
            add("rest", None, duration(t.v), t.pos)  # type: ignore[arg-type]
        elif k == "chord":
            members, ln = t.v  # type: ignore[misc]
            dur = duration(ln)
            valid: list[int] = []
            total = 0
            for m in members:
                if m[0] == "o":
                    octave = m[1]
                elif m[0] == "oct":
                    octave += octave_delta(m[1])
                else:
                    total += 1
                    p = pitch_of(m[1], m[2], octave)
                    if NOTE_MIN <= p <= NOTE_MAX:
                        valid.append(p)
                    else:
                        diag.decide("range", t.pos, f"Out-of-range pitch {p} in chord will be omitted.")
            if not valid:
                add_rest(t.pos, dur, "Chord has no valid notes; replaced with a rest.")
            else:
                if total >= 2:
                    diag.decide("chord", t.pos, f"Chord has {total} notes; only the highest note will be kept.")
                add("note", max(valid), dur, t.pos)
        elif k == "l":
            default = t.v  # type: ignore[assignment]
        elif k == "o":
            octave = t.v  # type: ignore[assignment]
        elif k == "oct":
            octave += octave_delta(t.v)  # type: ignore[arg-type]
        elif k == "tie":
            if not events:
                diag.warn("tie", t.pos, "Ignored '&' because there is no preceding note.")
            elif events[-1].kind == "rest":
                diag.warn("tie", t.pos, "Ignored '&' after a rest.")
            else:
                events[-1].link = True
                events[-1].link_pos = t.pos
        elif k == "L":
            if events:
                diag.decide("loop", t.pos, "The score cannot represent L anywhere but the beginning; this L will be ignored.")
            else:
                loop = True
        elif k == "cmd":
            ch, nums = t.v  # type: ignore[misc]
            cmds.setdefault(ch, [])
            if t.pos not in cmds[ch]:
                cmds[ch].append(t.pos)
            if ch == "t" and nums and t.pos not in tempo_seen:
                tempo_seen.add(t.pos)
                tempos.append((t.pos, nums[0]))
    if events and events[-1].link:
        diag.warn("tie", events[-1].link_pos, "Ignored '&' because it has no following note.")
        events[-1].link = False
    # Performance commands not represented in the score are discarded by definition and reported once per command.
    for ch, positions in cmds.items():
        diag.info(
            "ignored", positions[0],
            f"Ignored command {ch}, which is not represented in the score ({len(positions)} occurrence(s)).",
        )
    if len(tempos) > 1:
        diag.warn("tempo", tempos[1][0], f"Multiple tempo commands found; using the first (t{tempos[0][1]}).")
    return Parsed(events, loop, tempos)


# --------------------------------------------------------------------------
# Unit selection
# --------------------------------------------------------------------------
@dataclass
class Item:
    """Input to the encoder: events with durations converted to units."""

    kind: str
    pitch: int | None
    units: int
    link: bool


def decide_unit(events: list[Event], unit_opt: str | int) -> Fraction | None:
    if not events:
        return None
    if unit_opt == "auto":
        g = reduce(math.gcd, (e.dur.numerator for e in events))
        l = reduce(math.lcm, (e.dur.denominator for e in events))
        return Fraction(g, l)
    return Fraction(1, int(unit_opt))


MAX_ROUNDING_REPORTS = 5


def to_items(events: list[Event], unit: Fraction | None, diag: Diag) -> list[Item]:
    items: list[Item] = []
    rounded: list[Event] = []
    for e in events:
        assert unit is not None
        q = e.dur / unit
        if q.denominator == 1:
            units = int(q)
        else:
            units = max(1, math.floor(q + Fraction(1, 2)))
            rounded.append(e)
            if len(rounded) <= MAX_ROUNDING_REPORTS:
                diag.warn("round", e.pos, f"Duration {e.dur} is not divisible by unit {unit}; rounded to {units} unit(s).")
        items.append(Item(e.kind, e.pitch, units, e.link))
    if len(rounded) > MAX_ROUNDING_REPORTS:
        diag.warn("round", rounded[MAX_ROUNDING_REPORTS].pos, f"{len(rounded) - MAX_ROUNDING_REPORTS} additional duration(s) were rounded.")
    return items


# --------------------------------------------------------------------------
# Encoding (score rules only; independent of MML)
# --------------------------------------------------------------------------
def encode(items: list[Item], loop: bool, nul: bool) -> list[tuple]:
    toks: list[tuple] = []
    chain: list[tuple[int, int]] = []

    def flush() -> None:
        nonlocal chain
        if not chain:
            return
        segs: list[list[int]] = []
        for p, u in chain:  # E0: Adjacent notes of the same pitch are tied (durations are added).
            if segs and segs[-1][0] == p:
                segs[-1][1] += u
            else:
                segs.append([p, u])
        if len(segs) == 1 and segs[0][1] == 1:  # E2
            toks.append(("NOTE", segs[0][0]))
        else:  # E3
            toks.append(("STX",))
            for p, u in segs:
                toks.extend([("NOTE", p)] * u)
            toks.append(("ETX",))
        chain = []

    for it in items:
        if it.kind == "rest":  # E1: Rests are not connected.
            flush()
            toks.extend([("REST",)] * it.units)
        else:
            chain.append((it.pitch, it.units))  # type: ignore[arg-type]
            if not it.link:  # E4: Always close the chain.
                flush()
    flush()
    if loop:  # E5
        toks.append(("CR",))
    elif nul:  # E6
        toks.append(("NUL",))
    return toks


# --------------------------------------------------------------------------
# Rendering (score text representation is handled only here)
# --------------------------------------------------------------------------
def hex_escape(code: int) -> str:
    return "\\$%02X" % code


def render_text(tokens: list[tuple], literal_rest: bool) -> str:
    """Render as ASCII using escaped (literal_rest=False) or spaces (literal_rest=True)."""
    parts: list[str] = []
    for t in tokens:
        k = t[0]
        if k == "NOTE":
            n = t[1]
            assert NOTE_MIN <= n <= NOTE_MAX
            parts.append(hex_escape(n) if n == 0x5C else chr(n))
        elif k == "REST":
            parts.append(" " if literal_rest else hex_escape(0x20))
        else:
            parts.append(hex_escape(CTRL[k]))
    return "".join(parts)


def render_binary(tokens: list[tuple]) -> bytes:
    """Render notes and control codes as bytes; encode note 0x5C as \\$5C as specified."""
    out = bytearray()
    for t in tokens:
        k = t[0]
        if k == "NOTE":
            assert NOTE_MIN <= t[1] <= NOTE_MAX
            if t[1] == 0x5C:  # A raw backslash is ignored unless it begins a valid \$HH escape.
                out += hex_escape(0x5C).encode("ascii")
            else:
                out.append(t[1])
        elif k == "REST":
            out.append(0x20)
        else:
            out.append(CTRL[k])
    return bytes(out)


# --------------------------------------------------------------------------
# Conversion orchestration
# --------------------------------------------------------------------------
@dataclass
class Options:
    unit: str | int = "auto"
    middle_c: int = 4
    invert_octave: bool = False
    nul: bool = False
    track: int | None = None
    loop: bool = False


@dataclass
class Result:
    tokens: list[tuple]
    items: list[Item]
    unit: Fraction | None
    loop: bool
    info: list[str]


def _fmt_fraction(f: Fraction) -> str:
    return str(f.numerator) if f.denominator == 1 else f"{f.numerator}/{f.denominator}"


def convert(text: str, opts: Options, diag: Diag) -> Result:
    src = Source(text)
    body = strip_comments(text, src)
    body = select_track(body, src, opts.track, diag)
    tokens = expand(Scanner(body, src).tokens())
    parsed = interpret(tokens, diag, opts.middle_c, opts.invert_octave)

    unit = decide_unit(parsed.events, opts.unit)
    items = to_items(parsed.events, unit, diag)
    loop = parsed.loop or opts.loop  # A leading MML L and --loop have the same effect.
    toks = encode(items, loop, opts.nul)

    info: list[str] = []
    if unit is None:
        diag.warn("empty", None, "No notes or rests found; score output will be empty.")
    else:
        total = sum(i.units for i in items)
        info.append(f"Unit length = {_fmt_fraction(unit)} whole note; total units = {total}")
        if parsed.tempos:
            t = parsed.tempos[0][1]
            per_minute = Fraction(t) / (4 * unit)  # t is quarter notes per minute; one unit is 4*unit quarter notes.
            shown = _fmt_fraction(per_minute)
            if per_minute.denominator != 1:
                shown += f" (approximately {float(per_minute):.3f})"
            info.append(f"MML t{t} corresponds to {shown} unit(s) per minute at this unit length.")
    if loop and opts.nul:
        info.append("NUL was not appended because the score loops (data after CR is unreachable).")
    return Result(toks, items, unit, loop, info)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def _unit_arg(s: str) -> str | int:
    if s == "auto":
        return "auto"
    try:
        n = int(s)
    except ValueError:
        raise argparse.ArgumentTypeError("Must be 'auto' or a positive integer.") from None
    if n < 1:
        raise argparse.ArgumentTypeError("Must be 'auto' or a positive integer.")
    return n


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="mml2score.py",
        description=(
            "Convert monophonic MML to a one-line ASCII score.\n"
            "Write only the score to stdout (or -o); warnings, reports, and errors go to stderr.\n"
            "\n"
            "Use --spec mml and --spec score to display the MML and score notation."
        ),
        epilog=(
            "Performance commands not represented in the score (t, v, q, @, etc.) are ignored and reported.\n"
            "By default, conversion stops and asks for confirmation if note content would change\n"
            "(chord reduction, out-of-range notes becoming rests, selecting one of multiple tracks,\n"
            "or ignoring L commands after the first). Use --lossy to accept and continue.\n"
            "\n"
            "Exit codes: 0=success / 1=processing failure / 2=invalid usage / 3=conversion needs user input (no score output)\n"
            "\nExamples:\n"
            "  mml2score.py -e 'l8 o4 cdef'\n"
            "  mml2score.py -i song.mml -o song.txt --encode spaces\n"
            "  mml2score.py -i song.mml --track 2 --unit 48"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    src = p.add_argument_group("Input (choose one)")
    src.add_argument("-i", "--input", dest="input_file", metavar="FILE", help="Input MML file (UTF-8); use - for stdin")
    src.add_argument("-e", "--expr", metavar="TEXT", help="MML expression supplied on the command line")
    p.add_argument("-o", "--output", metavar="FILE", help="Output file (overwrites existing files); stdout by default")
    p.add_argument(
        "--track", type=int, metavar="N",
        help="Track to convert (1-based) from input separated by ;. Required when input has multiple tracks.",
    )
    p.add_argument(
        "--unit", metavar="auto|N", type=_unit_arg, default="auto",
        help="Score unit. auto (default) uses the GCD of all durations and is lossless; N fixes one unit to 1/N note (inexact durations are rounded).",
    )
    p.add_argument(
        "--middle-c", type=int, metavar="N", default=4,
        help="MML octave number for middle C (MIDI note 60; default: 4). Can shift all notes into range.",
    )
    p.add_argument("--invert-octave", action="store_true", help="Reverse the direction of < and >")
    p.add_argument(
        "--encode", choices=("escaped", "spaces", "binary"), default="escaped",
        help="Score representation: escaped writes rests and control codes as \\$HH (default); spaces uses literal spaces for rests; binary writes notes and controls as raw bytes (backslash note remains \\$5C).",
    )
    p.add_argument("--loop", action="store_true", help="Append CR (\\$0D) to loop to the beginning, equivalent to leading MML L")
    p.add_argument("--nul", action="store_true", help="Append NUL (\\$00) as an explicit end marker; not added when looping")
    p.add_argument("--lossy", action="store_true", help="Accept transformations that change note content and continue")
    p.add_argument("--usage", action="store_true", help="Show brief usage and exit")
    p.add_argument("--spec", choices=sorted(SPEC_TEXTS), metavar="TOPIC",
                   help="Show the specification and exit (mml: MML notation / score: score notation)")
    return p


def _fmt_pos(pos: Pos | None) -> str:
    return f"{pos[0]}:{pos[1]} " if pos else ""


REMEDIES = {
    "track": "Use --track N to select one track.",
    "range": "Use --middle-c N to shift all notes by octaves.",
}


def _read_input(args: argparse.Namespace) -> str:
    if args.expr is not None:
        return args.expr
    if args.input_file == "-":
        return sys.stdin.buffer.read().decode("utf-8-sig")
    with open(args.input_file, encoding="utf-8-sig") as f:
        return f.read()


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(errors="replace")
    parser = build_parser()
    args = parser.parse_args(argv)  # argparse exits with code 2 for invalid usage.
    if args.spec:
        sys.stdout.write(SPEC_TEXTS[args.spec])
        return EXIT_OK
    if args.usage:
        print(USAGE_TEXT)
        return EXIT_OK

    if (args.input_file is None) == (args.expr is None):
        parser.error("Specify exactly one input: -i FILE or -e TEXT.")
    if args.track is not None and args.track < 1:
        parser.error("--track must be a positive integer.")

    try:
        text = _read_input(args)
    except (OSError, UnicodeDecodeError) as e:
        sys.stderr.write(f"Error: Could not read input: {e}\n")
        return EXIT_FAILURE

    opts = Options(args.unit, args.middle_c, args.invert_octave, args.nul, args.track, args.loop)
    diag = Diag()
    try:
        result = convert(text, opts, diag)
    except MmlError as e:
        sys.stderr.write(f"{_fmt_pos(e.pos)}Error: {e.message}\n")
        return EXIT_FAILURE
    except TrackError as e:
        sys.stderr.write(f"Error: {e}\n")
        return EXIT_FAILURE

    decisions = diag.decisions()
    if decisions and not args.lossy:
        for f in sorted(decisions, key=lambda x: x.pos or (0, 0)):
            sys.stderr.write(f"{_fmt_pos(f.pos)}Needs confirmation: {f.message}\n")
        sys.stderr.write(f"Stopped: {len(decisions)} transformation(s) would change note content. No score was written.\n")
        for category in sorted({f.category for f in decisions}):
            if category in REMEDIES:
                sys.stderr.write(f"  - {REMEDIES[category]}\n")
        sys.stderr.write("  - Use --lossy to accept the transformations above and continue.\n")
        return EXIT_DECISION
    if args.lossy:
        diag.accept_decisions()

    for f in sorted((x for x in diag.items if x.level == "warn"), key=lambda x: x.pos or (0, 0)):
        sys.stderr.write(f"{_fmt_pos(f.pos)}Warning: {f.message}\n")
    for f in sorted((x for x in diag.items if x.level == "info"), key=lambda x: x.pos or (0, 0)):
        sys.stderr.write(f"{_fmt_pos(f.pos)}Info: {f.message}\n")
    for line in result.info:
        sys.stderr.write(f"Info: {line}\n")

    try:
        if args.encode == "binary":
            data = render_binary(result.tokens)
            if args.output:
                with open(args.output, "wb") as f:
                    f.write(data)
            else:
                sys.stdout.buffer.write(data)
                sys.stdout.buffer.flush()
        else:
            out = render_text(result.tokens, literal_rest=(args.encode == "spaces"))
            if args.output:
                with open(args.output, "w", encoding="ascii", newline="") as f:
                    f.write(out)
            else:
                # Keep stdout byte-for-byte equivalent to -o; add a newline only for readable terminal output.
                sys.stdout.write(out + ("\n" if sys.stdout.isatty() else ""))
                sys.stdout.flush()
    except OSError as e:
        sys.stderr.write(f"Error: Could not write output: {e}\n")
        return EXIT_FAILURE
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
