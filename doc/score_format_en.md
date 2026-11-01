# Score notation

A score is a sequence of characters representing notes. Each character represents one unit of duration, the smallest score duration.

## 1. Common notation

### 1.1 Representations

Two representations encode the same score:

- Text: printable characters (`!` through `~`) and spaces. Write control codes as `\$HH` (a backslash, dollar sign, and two hexadecimal digits).
- Binary: write control codes as their raw bytes.

### 1.2 Character meanings

| Item | Representation | Example |
|---|---|---|
| Note | Character `!` through `~` (0x21-0x7E); its byte value is the MIDI note number (60 is middle C) | `<` (60, middle C), `A` (65) |
| Rest | Space (0x20) | |
| Control code | 0x00-0x1F and 0x7F-0xFF; in text, write as `\$HH` | `\$0D` |

### 1.3 Control codes

Control codes are not normally visible or convenient to enter as text.

| Text form | Name | Meaning |
|---|---|---|
| `\$00` | NUL | Stop here |
| `\$0D` | CR | Return to the beginning (loop) |
| `\$02` | STX | Begin a connection |
| `\$03` | ETX | End a connection |
| Other values | Reserved | Ignore and continue, including values 0x80-0xFF |

### 1.4 Connections (ties and legato)

A tie joins notes of the same pitch into one longer note. Legato smoothly connects notes of different pitches.

Between `\$02` (STX) and `\$03` (ETX), each note connects to the previous note.

- A space (rest) can also be connected.
- Connection starts with the note after STX; it does not connect to a note before STX.

### 1.5 Special handling of `\`

Backslash is special as the start of a `\$HH` escape.

- It is interpreted as `\$HH` only when followed by `$` and two hexadecimal digits. Hex digits are case-insensitive (`\$0D` and `\$0d` are equivalent).
- The note represented by backslash (0x5C) must be written as `\$5C` in either representation.
- A backslash that does not begin a valid escape is ignored, and parsing continues with the next character.
- Other notes can also be written as `\$HH`; `A` and `\$41` are equivalent.

### 1.6 Loops and end of score

- CR returns to the beginning. If a connection is active, it remains active across the loop, connecting the first note of the next iteration to the previous note. Put ETX before CR to end the connection.
- Playback ends at NUL or at the end of the score.

### 1.7 Not specified by the score

The score does not define the duration of a unit, tempo, note frequencies, instrument sounds, or how legato transitions sound.

## 2. Score output by mml2score

- Consecutive notes of the same pitch (ties) or notes joined by `&` are enclosed by STX and ETX. A single-unit note is not enclosed. Rests remain outside connections.
- MML `L` (loop) becomes a trailing CR. `--nul` adds a trailing NUL when not looping.
- Choose an output representation with `--encode`.

| `--encode` | Representation | Rest | Control codes | Backslash note |
|---|---|---|---|---|
| `escaped` (default) | Text | `\$20` | `\$HH` | `\$5C` |
| `spaces` | Text | Space | `\$HH` | `\$5C` |
| `binary` | Binary | Space | Raw byte | `\$5C` |

- A newline is added only when writing to a terminal, to keep the next prompt on a separate line. Files and pipes do not receive a trailing newline.

Example (`escaped`):

| MML | Score |
|---|---|
| `l8 o4 cdef g4 r4 c2.` | `<>@A\$02CC\$03\$20\$20\$02<<<<<<\$03` |

`c d e f` map to `<` `>` `@` `A`; `g4` (2 units) becomes `\$02CC\$03`; `r4` becomes `\$20\$20`; and `c2.` (6 units) becomes `\$02<<<<<<\$03`.

## 3. Score input accepted by score2mml and scoreplay

- Provide a score as a file (`-i FILE`), standard input (`-i -`), or a command-line expression (`-e TEXT`). Text and binary representations are both supported.
- The following are ignored:
  - A backslash that does not form a `\$HH` escape.
  - Reserved control codes.
  - Data after NUL.
  - Data after CR.
- Every byte is either ignored or interpreted as a note, rest, or control code; malformed bytes do not cause an error.

### scoreplay input

- Multiple tracks (one score per input) can play simultaneously. Number tracks with `-i`, `-i2`, `-i3`, ... or `-e`, `-e2`, `-e3`, .... Standard input can be used for only one track.
- CR loops are limited by `--max-loops` and `--max-sec`.
- Playback options set the unit duration (`--tick`), speed (`--speed`), and volume (`--gain` per track, `--vol` overall).

## 4. Examples

Text scores:

| Score | Meaning |
|---|---|
| `AAA` | Play `A` three times |
| `\$02AAA\$03` | Play `A` once for three units |
| `\$02ABC\$03` | Play `A`; connect `B` and `C` to the preceding note |
| `\$02A B\$03` | Play `A`, then connect a rest and `B` |
| `A\$02A\$0D` | Play the first `A`, then begin a connection with the next `A`; on subsequent loops, each `A` connects to the preceding note |
