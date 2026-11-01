# MML notation used by this toolchain

MML represents pitches and durations as text. It consists of one or more monophonic tracks (one note at a time), separated by `;`.

## 1. Common notation

| Notation | Meaning | Example |
|---|---|---|
| `c d e f g a b` | Notes; case-insensitive | `c` `C` |
| `+` | Place after a note to raise it by one semitone | `c+` |
| Number | Duration as a denominator of a whole note; any integer >= 1 | `c8` `c3` |
| `.` | Dotted duration; can be repeated | `c4.` `c8..` |
| `r` | Rest; case-insensitive and may have a duration | `r4` `R` |
| `l` | Set the default duration for following notes; requires a number and can be dotted. Initial default: `l4` | `l8` `l8.` |
| `o` | Set the octave for following notes; non-negative integer. Initial octave: `o4` | `o5` |
| `&` | Connect to the previous note: same pitch is a tie, different pitch is legato | `c&c` `c&d` |
| `L` | Loop from the beginning of the song; place before the first note or rest | `L c d` |
| `//` | Comment through the end of the line | `c // comment` |
| `;` | Separate tracks | `c d ; e f` |

- If a note omits its duration, the default duration is used. A dot without a duration adds a dot to the default duration. With `l4`, `c.` is a dotted quarter note; with `l4.`, `c.` is double-dotted.
- `o4c` is middle C (MIDI note 60).
- Place `&` between notes. Whitespace or an octave command may occur between `&` and the next note (`c & d`, `c&o5c`).
- Whitespace and line breaks are ignored.

## 2. Notation produced by midi2mml

The output uses the common notation as follows:

- One track is produced for each MIDI channel.
- Sharps use `+` (for example, `c+`).
- Every note has an explicit octave (for example, `o4c8`).
- Durations are powers of two from 1 through 256; dotted notes are not used. Other durations are split and tied (for example, `o4c4&o4c8`).
- `l` and `L` are not emitted.
- A MIDI analysis header and channel headings are emitted as `//` comments.
- Multiple tracks are separated by a line containing only `;`.
- Rests are appended so that all tracks have the same total length.

Example (header omitted):

```text
// --- Channel 1 (Output Length: 2400 ticks) ---
r8 o4c4&o4c8 o4d8
;

// --- Channel 2 (Output Length: 2400 ticks) ---
o4e8 r2
```

Ticks are MIDI time units.

## 3. Notation produced by score2mml

The output uses the common notation as follows:

- The most common duration is set at the beginning with `l` (for example, `l16`). It is omitted when it is `l4`; notes matching the default omit their duration.
- Looping scores start with `L`.
- Dotted durations are used (for example, `f8.`); other durations are split and tied (for example, `f&f16`).
- `o` is emitted only when the octave changes.
- Sharps use `+`.
- `;` and comments are not emitted.

| Score | MML output |
|---|---|
| `\$02AAA\$03BC` | `l16 f8. f+ g` |
| `\$02ABC\$03` | `l16 f&f+&g` |
| `A\$0D` | `L l16 f` |

See the score specification for the score notation.

## 4. Notation accepted by mml2score

`mml2score` accepts all common notation, plus the following.

### 4.1 Additional notation

| Notation | Meaning | Example |
|---|---|---|
| `#` `-` | After a note, `#` raises by one semitone (`+` is equivalent) and `-` lowers by one semitone; may be repeated | `c#` `b-` `c++` |
| `<` `>` | Lower or raise the octave by one | `<c` |
| `[` `]N` | Repeat the contents N times; N must be >= 1. Nesting is supported | `[cd]2` |
| `/* */` | Comment | `c /* note */ d` |
| `'...'` | Chord | `'ceg'4` |

Chord rules:

- Place notes between `'` delimiters and put the duration after the closing delimiter.
- Inside a chord, only notes (with `+`, `#`, or `-`), octave numbers after `o`, `<`, `>`, and whitespace are allowed.
- The chord is represented by its highest note; other notes are discarded.
- Octave commands inside a chord affect following notes outside it (`o4 'c o5 e' c`: the final `c` is in octave 5).
- A one-note chord (`'c'4`) is equivalent to a regular note.

### 4.2 Informational commands

- `t` (tempo): `t120` means 120 quarter notes per minute. Tempo is not encoded in the score, but the equivalent rate for the selected score unit is reported.

### 4.3 Ignored commands

- Lowercase `v`, `q`, `@`, `s`, `m`, or `w` followed by optional comma-separated numbers (performance settings such as `v10`, `v10,20`, `@1`).
- Ineffective `&` commands: after a rest, at the beginning, or at the end.
- `L` after a note or rest.
- All but the highest note in a chord.

### 4.4 Invalid input

- Any other character, such as `x`, `h`, or `!`. Uppercase `O`, `T`, `V`, `Q`, `S`, `M`, and `W` are also invalid; commands are lowercase except notes `A`-`G`, rest `R`, and loop `L`.
- Zero note or rest duration (`c0`, `r0`).
- Missing duration after `l` (`l`, `l.`).
- Missing or negative octave after `o` (`o`, `o-1`).
- Missing or zero repeat count (`[cd]`, `[cd]0`).
- Unmatched `[` or `]`.
- Unterminated `'` or `/*`.
- Invalid chord contents (such as `r` or a duration number), or an empty chord (`''`).

## 5. Examples

```text
l8 o4 cdef g4 r4 c2.
L l16 o5 c&d&e r8 f4
[cd]2 e
o4 c d // two notes
e
o4 c > c < < c
```

- Line 1 sets the default to eighth notes, plays `c d e f`, then a quarter-note `g`, a quarter rest, and a dotted half-note `c`.
- Line 2 loops; legato-connects sixteenth notes `c d e`, then plays an eighth rest and a quarter-note `f`.
- Line 3 repeats `c d` twice, then plays `e`.
- Lines 4-5: comments run to the end of the line; `e` continues on the next line.
- Line 6 plays `c` in octave 4, `c` one octave higher, then `c` two octaves lower.
