#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "mido>=1.3",
# ]
# ///
"""
midi2mml -- Convert MIDI to per-channel monophonic MML (pitch and duration only).

Layered design (each layer is independent of the layers above it):
  Layer 0  Input       MidiSource   Read notes, meter, and programs from MIDI
  Layer 1  Reshape     monophonize  Make each channel a monophonic sequence (required by MML)
  Layer 2  Correct     normalize_*  Only with --correct; quantize timing, with possible information loss
  Layer 3  Notation    Notation     Encode notes as MML units and ties (unaware of correction)
  Layer 4  CLI         main         Handle input and output

The default lossless mode does not discard information. Its primary unit is the GCD of note
boundaries; durations can be represented exactly using note values from 1 to 256 and ties
(a finer unit only makes the score longer).
Correction (--correct) is best-effort and may discard information, for example by snapping
note positions and lengths, removing very short notes, or merging/rounding triplets. Each
correction is recorded by category in the header, comments, and stderr.

Stdout contains data for the next process (MML, or output file paths with --split); diagnostics
go to stderr. When multiple channels are written to stdout, each channel is one part and parts
are separated by a line containing only ";".
Exit codes: 0=success / 1=processing failure / 2=invalid usage / 3=correction stopped for user input.
"""

import argparse
import math
import statistics
import sys
import traceback
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from fractions import Fraction
from functools import reduce
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import mido

Note = Tuple[int, int, int, int]  # (start_tick, end_tick, pitch, velocity)

PERC_CHANNEL = 9  # Zero-based internally; displayed as 1-based (drums = channel 10)
MML_LENGTH_CHOICES = (1, 2, 4, 8, 16, 32, 64, 128, 256)
CORRECTION_CATEGORIES = ("drop", "triplet", "offgrid", "meter", "grid")
GM_FAMILIES = (
    "Piano", "Chromatic Percussion", "Organ", "Guitar", "Bass", "Strings",
    "Ensemble", "Brass", "Reed", "Pipe", "Synth Lead", "Synth Pad",
    "Synth Effects", "Ethnic", "Percussive", "Sound Effects",
)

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

■ 2. Notation produced by midi2mml

The output uses the common notation as follows:

・One track is produced for each MIDI channel.
・Sharps use `+` (for example, `c+`).
・Every note has an explicit octave (for example, `o4c8`).
・Durations are powers of two from 1 through 256; dotted notes are not used. Other durations are
  split and tied (for example, `o4c4&o4c8`).
・`l` and `L` are not emitted.
・A MIDI analysis header and channel headings are emitted as `//` comments.
・Multiple tracks are separated by a line containing only `;`.
・Rests are appended so that all tracks have the same total length.

Example (header omitted):

  // --- Channel 1 (Output Length: 2400 ticks) ---
  r8 o4c4&o4c8 o4d8
  ;

  // --- Channel 2 (Output Length: 2400 ticks) ---
  o4e8 r2

Ticks are MIDI time units.
""",
}
# --- spec:end ---

USAGE_TEXT = """Usage:
  uv run midi2mml.py input.mid                    Write all channels to stdout (separate with ;)
  uv run midi2mml.py input.mid -c 1               Write one channel (channels 1-16; drums = 10)
  uv run midi2mml.py input.mid --split -o out     Write one file per channel (paths to stdout)
  uv run midi2mml.py input.mid --correct          Correct timing variations during conversion
  uv run midi2mml.py input.mid --inspect          Report diagnostics and option suggestions
  uv run midi2mml.py --spec mml                   Show the MML notation
See -h for details and more examples."""


def _round_half_up(value: Fraction) -> int:
    return math.floor(value + Fraction(1, 2))


# ======================================================================
# Layer 0: Input
# ======================================================================
class MidiSource:
    def __init__(self, midi_path: str):
        self.midi = (
            midi_path
            if isinstance(midi_path, mido.MidiFile)
            else mido.MidiFile(midi_path)
        )
        self.tpqn = self.midi.ticks_per_beat

    def notes_by_channel(self) -> Dict[int, List[Note]]:
        """
        Return notes (start, end, pitch, velocity) per channel, sorted by start time.
        For overlapping (channel, note) pairs, match note_off events FIFO.
        If note_on and note_off counts differ, a retrigger acts as an implicit note_off.
        """
        result: Dict[int, List[Note]] = defaultdict(list)
        kinds = ("note_on", "note_off")

        for track in self.midi.tracks:
            on_count: Counter = Counter()
            off_count: Counter = Counter()
            for msg in track:
                if msg.is_meta or msg.type not in kinds or not hasattr(msg, "channel"):
                    continue
                key = (msg.channel, msg.note)
                if msg.type == "note_on" and msg.velocity > 0:
                    on_count[key] += 1
                else:
                    off_count[key] += 1
            fifo_keys = {k for k, v in on_count.items() if v == off_count.get(k, 0)}

            fifo_active: Dict[Tuple[int, int], deque] = defaultdict(deque)
            legacy_active: Dict[Tuple[int, int], Tuple[int, int]] = {}
            abs_tick = 0

            for msg in track:
                abs_tick += msg.time
                if msg.is_meta or msg.type not in kinds or not hasattr(msg, "channel"):
                    continue
                ch = msg.channel
                key = (ch, msg.note)
                is_on = msg.type == "note_on" and msg.velocity > 0

                if key in fifo_keys:
                    if is_on:
                        fifo_active[key].append((abs_tick, msg.velocity))
                    elif fifo_active[key]:
                        start, vel = fifo_active[key].popleft()
                        if abs_tick > start:
                            result[ch].append((start, abs_tick, msg.note, vel))
                    continue

                if is_on:
                    if key in legacy_active:
                        prev_start, prev_vel = legacy_active.pop(key)
                        if abs_tick > prev_start:
                            result[ch].append((prev_start, abs_tick, msg.note, prev_vel))
                    legacy_active[key] = (abs_tick, msg.velocity)
                elif key in legacy_active:
                    start, vel = legacy_active.pop(key)
                    if abs_tick > start:
                        result[ch].append((start, abs_tick, msg.note, vel))

            for (ch, note), queue in fifo_active.items():
                for start, vel in queue:
                    if abs_tick > start:
                        result[ch].append((start, abs_tick, note, vel))
            for (ch, note), (start, vel) in legacy_active.items():
                if abs_tick > start:
                    result[ch].append((start, abs_tick, note, vel))

        for notes in result.values():
            notes.sort(key=lambda x: (x[0], x[1], x[2]))
        return result

    def meter(self) -> Optional[Tuple[int, int]]:
        """Return the first time signature as (numerator, denominator), or None."""
        for track in self.midi.tracks:
            for msg in track:
                if msg.type == "time_signature":
                    return (msg.numerator, msg.denominator)
        return None

    def programs(self) -> Dict[int, int]:
        """Return the first program number found for each channel."""
        programs: Dict[int, int] = {}
        for track in self.midi.tracks:
            for msg in track:
                if msg.type == "program_change" and msg.channel not in programs:
                    programs[msg.channel] = msg.program
        return programs


# ======================================================================
# Layer 1: Normalize (MML represents one monophonic sequence per channel)
# ======================================================================
def same_start_highest(notes: List[Note]) -> List[Note]:
    """Keep only the highest pitch among notes that start on the same tick."""
    groups: Dict[int, List[Note]] = defaultdict(list)
    for note in notes:
        groups[note[0]].append(note)
    picked = [max(groups[t], key=lambda x: x[2]) for t in sorted(groups)]
    return sorted(picked, key=lambda x: (x[0], x[1], x[2]))


def truncate_overlaps(notes: List[Note]) -> List[Note]:
    """End a sounding note when the next note starts, removing notes with non-positive duration."""
    resolved: List[List[int]] = []
    for start, end, pitch, vel in notes:
        if resolved and start < resolved[-1][1]:
            resolved[-1][1] = start
            if resolved[-1][1] <= resolved[-1][0]:
                resolved.pop()
        resolved.append([start, end, pitch, vel])
    return [(n[0], n[1], n[2], n[3]) for n in resolved]


# ======================================================================
# Layer 2: Correction (only with --correct; lossy and best-effort)
# ======================================================================
class CorrectionError(Exception):
    """Correction stopped because user input is required (triplet detection or --error-on)."""

    def __init__(self, message: str, entries: List[Tuple[str, Optional[int], int, str]]):
        super().__init__(message)
        self.message = message
        self.entries = entries

    def __str__(self) -> str:
        lines = [self.message]
        for category, channel, tick, text in self.entries[:20]:
            where = f"ch{channel + 1} " if channel is not None else ""
            lines.append(f"  [{category}] {where}tick {tick}: {text}")
        if len(self.entries) > 20:
            lines.append(f"  ... and {len(self.entries) - 20} more")
        return "\n".join(lines)


class CorrectionLog:
    """Correction log and single source for header summaries, channel comments, and stderr output."""

    def __init__(self) -> None:
        self.entries: List[Tuple[str, Optional[int], int, str]] = []
        self.info: List[str] = []
        self.deviations: List[int] = []

    def add(self, category: str, channel: Optional[int], tick: int, message: str) -> None:
        self.entries.append((category, channel, tick, message))

    def counts(self) -> Dict[str, int]:
        result: Dict[str, int] = {}
        for category, _, _, _ in self.entries:
            result[category] = result.get(category, 0) + 1
        return result

    def for_channel(self, channel: int) -> List[Tuple[str, Optional[int], int, str]]:
        return [e for e in self.entries if e[1] == channel]


@dataclass
class CorrectOptions:
    grid: Optional[int] = None  # N divisions of a whole note (1/N); infer from data if None.
    meter: Optional[Tuple[int, int]] = None  # Use MIDI metadata, or 4/4 if unavailable.
    triplet: Optional[str] = None  # None=stop if detected; "merge" or "round".
    percussion: str = "exclude"  # Exclude/include drum channels in grid estimation.
    legato: float = 0.7  # Connect to the next note if duration / gap is at least this ratio.
    drop_shorter: Optional[int] = None  # Remove notes shorter than 1/N whole note; infer from data if None.
    error_on: Tuple[str, ...] = ()  # Correction categories to additionally promote to errors.


def _snap(tick: int, grid: Fraction) -> int:
    """Snap a tick to the nearest grid point, rounding .5 upward."""
    return _round_half_up(Fraction(_round_half_up(Fraction(tick) / grid)) * grid)


def _dist_to_lattice(f: float, step: float) -> float:
    return abs(f - round(f / step) * step)


def _is_ternary_like(f: float, ref_step: float) -> bool:
    """Return whether the within-beat position (0-1) is closer to a triplet grid than a binary grid."""
    return _dist_to_lattice(f, 1 / 3) + 1e-9 < _dist_to_lattice(f, ref_step)


def _nonconformity(onsets: List[int], grid: Fraction) -> float:
    g = float(grid)
    return sum(1 for t in onsets if abs(t / g - round(t / g)) > 0.25) / len(onsets)


def _estimate_grid(onsets: List[int], tpqn: int, log: CorrectionLog) -> Tuple[Fraction, str]:
    """
    Estimate binary grid resolution. Choose the coarsest candidate (beat, eighth, sixteenth, or
    thirty-second note) for which at least 95% of non-triplet-like starts are within one quarter
    of a grid interval from a grid point. If none qualifies, assume a sixteenth-note grid and log it.
    """
    T = Fraction(tpqn)
    base = [t for t in onsets if not _is_ternary_like((t / tpqn) % 1.0, 0.25)]
    if len(base) < 3:
        base = list(onsets)
    if base:
        for grid in (T, T / 2, T / 4, T / 8):
            if _nonconformity(base, grid) <= 0.05:
                return grid, "estimated"
    log.add("grid", None, 0, "Could not infer grid; assumed a sixteenth-note grid (1/16).")
    return T / 4, "fallback"


def _detect_triplet_beats(onsets: List[int], tpqn: int, ref_step: float) -> Set[int]:
    """Treat a beat as a triplet beat when triplet-like starts occur at both 1/3 and 2/3."""
    seen: Dict[int, Set[int]] = defaultdict(set)
    third = tpqn / 3
    for t in onsets:
        m = round(t / third)
        local = m % 3
        if local in (1, 2) and _is_ternary_like((t / tpqn) % 1.0, ref_step):
            seen[m // 3].add(local)
    return {beat for beat, s in seen.items() if s == {1, 2}}


def _normalize_channel(
    ch: int, notes: List[Note], grid: Fraction, tpqn: int, flagged: Set[int],
    policy: Optional[str], bar_ticks: int, legato: float, log: CorrectionLog,
) -> List[Note]:
    items = [dict(s=n[0], e=n[1], p=n[2], v=n[3]) for n in sorted(notes)]

    # Handle triplets.
    if flagged and policy == "round":
        for beat in sorted(flagged):
            log.add("triplet", ch, beat * tpqn, "Rounded triplet to binary grid (notes preserved).")
    elif flagged and policy == "merge":
        third = tpqn / 3
        groups: List[Tuple[Optional[int], List[dict]]] = []
        for it in items:
            beat = round(it["s"] / third) // 3
            if beat in flagged and groups and groups[-1][0] == beat:
                groups[-1][1].append(it)
            elif beat in flagged:
                groups.append((beat, [it]))
            else:
                groups.append((None, [it]))
        merged: List[dict] = []
        for beat, grp in groups:
            if beat is None:
                merged.extend(grp)
                continue
            subdivisions = {round(it["s"] / third) % 3 for it in grp}
            if len(grp) != 3 or subdivisions != {0, 1, 2}:
                log.add(
                    "triplet", ch, grp[0]["s"],
                    f"Did not merge incomplete triplet group ({len(grp)} notes); notes were preserved.",
                )
                merged.extend(grp)
                continue
            merged.append(dict(s=grp[0]["s"], e=max(x["e"] for x in grp), p=grp[0]["p"], v=grp[0]["v"]))
            log.add("triplet", ch, grp[0]["s"], f"Merged triplet: {len(grp)} notes -> 1 note (using the first pitch).")
        items = merged

    # Snap start positions; keep the longer note when multiple notes land on the same grid point.
    unique: Dict[int, dict] = {}
    for it in items:
        it["ss"] = _snap(it["s"], grid)
        if it["ss"] in unique:
            keep = unique[it["ss"]]
            if it["e"] - it["s"] > keep["e"] - keep["s"]:
                keep, it = it, keep
            unique[it["ss"]] = keep
            log.add("drop", ch, it["s"], "Removed note overlapping another at the same grid point.")
        else:
            unique[it["ss"]] = it
    items = [unique[k] for k in sorted(unique)]

    # Remove notes shorter than 0.4 grid intervals or reduced to zero by snapping before resolving
    # overlaps. This prevents a spurious note from truncating a valid note and leaving a gap.
    kept: List[dict] = []
    for it in items:
        if it["e"] - it["s"] < 0.4 * float(grid) or _snap(it["e"], grid) <= it["ss"]:
            log.add("drop", ch, it["s"], f"Removed note too short for the grid (duration {it['e'] - it['s']} ticks).")
        else:
            kept.append(it)
    items = kept

    # End position: extend to the next note or snap to the grid. If raw duration / snapped gap is at
    # least the legato threshold, treat the note as non-staccato and extend it to the next note.
    result: List[Note] = []
    for i, it in enumerate(items):
        dur = it["e"] - it["s"]
        if i + 1 < len(items):
            nxt = items[i + 1]
            snapped_end = _snap(it["e"], grid)
            ioi = nxt["ss"] - it["ss"]
            end = nxt["ss"] if (snapped_end >= nxt["ss"] or dur / ioi >= legato) else snapped_end
        else:
            end = _snap(it["e"], grid)
            if bar_ticks > 0:
                bar_end = (it["ss"] // bar_ticks + 1) * bar_ticks
                if it["e"] <= bar_end and dur / (bar_end - it["s"]) >= legato:
                    end = bar_end
        if end <= it["ss"]:
            log.add("drop", ch, it["s"], "Removed note with zero duration after snapping.")
            continue
        result.append((it["ss"], end, it["p"], it["v"]))
        log.deviations.append(abs(it["s"] - it["ss"]))

    if bar_ticks > 0 and result and result[-1][1] % bar_ticks != 0:
        log.add("meter", ch, result[-1][1], f"End does not land on a bar boundary (one bar = {bar_ticks} ticks).")
    return result


def _normalize_percussion(ch: int, notes: List[Note], grid: Fraction, log: CorrectionLog) -> List[Note]:
    """For percussion, snap only start positions and use one grid interval as duration."""
    unit = max(1, _round_half_up(grid))
    starts: Dict[int, Note] = {}
    for n in sorted(notes):
        ss = _snap(n[0], grid)
        if ss in starts:
            log.add("drop", ch, n[0], "Removed percussion note overlapping another at the same grid point.")
        else:
            starts[ss] = n
    keys = sorted(starts)
    result: List[Note] = []
    for i, ss in enumerate(keys):
        nxt = keys[i + 1] if i + 1 < len(keys) else ss + unit
        result.append((ss, min(nxt, ss + unit), starts[ss][2], starts[ss][3]))
    return result


def normalize_channels(
    raw: Dict[int, List[Note]], source: MidiSource, opts: CorrectOptions, log: CorrectionLog
) -> Dict[int, List[Note]]:
    tpqn = source.tpqn
    T = Fraction(tpqn)

    if opts.meter is not None:
        meter, meter_src = opts.meter, "specified"
    else:
        meta_meter = source.meter()
        meter, meter_src = (meta_meter, "MIDI meta") if meta_meter else ((4, 4), "default 4/4")
    bar_ticks = int(T * 4 * meter[0] / meter[1])

    perc = {PERC_CHANNEL} if (PERC_CHANNEL in raw and opts.percussion == "exclude") else set()
    mono = {ch: same_start_highest(notes) for ch, notes in raw.items()}

    # Remove notes shorter than the user threshold, or infer the threshold from the data.
    # Notes shorter than a quarter of the median whole-note duration are excluded only from grid
    # and triplet estimation; actual removal is based on zero duration after snapping.
    drop_src = "derived from data"
    if opts.drop_shorter is not None:
        thr = Fraction(4 * tpqn, opts.drop_shorter)
        drop_src = f"specified (1/{opts.drop_shorter})"
        for ch, notes in mono.items():
            if ch in perc:
                continue
            kept = []
            for n in notes:
                if n[1] - n[0] < thr:
                    log.add("drop", ch, n[0], f"Removed note shorter than threshold (duration {n[1] - n[0]} ticks < {float(thr):g}).")
                else:
                    kept.append(n)
            mono[ch] = kept
        core_thr = Fraction(0)
    else:
        durs = [n[1] - n[0] for ch, notes in mono.items() if ch not in perc for n in notes]
        core_thr = Fraction(statistics.median(durs)) / 4 if durs else Fraction(0)
    core = {
        ch: [n for n in notes if n[1] - n[0] >= core_thr]
        for ch, notes in mono.items() if ch not in perc
    }

    onsets = [n[0] for notes in core.values() for n in notes]
    if opts.grid is not None:
        grid, grid_src = Fraction(4 * tpqn, opts.grid), f"specified (1/{opts.grid})"
    elif onsets:
        grid, grid_src = _estimate_grid(onsets, tpqn, log)
    else:
        grid, grid_src = T / 4, "default"

    # Detect triplets per channel.
    flagged: Dict[int, Set[int]] = {}
    for ch, notes in core.items():
        beats = _detect_triplet_beats([n[0] for n in notes], tpqn, float(grid / T))
        if beats:
            flagged[ch] = beats
    triplet_entries = []
    for ch, beats in sorted(flagged.items()):
        for beat in sorted(beats):
            bar, in_bar = divmod(beat * tpqn, bar_ticks) if bar_ticks > 0 else (0, 0)
            triplet_entries.append((
                "triplet", ch, beat * tpqn,
                f"Triplet detected (bar {bar + 1}, beat {int(in_bar // tpqn) + 1}).",
            ))
    if triplet_entries and opts.triplet is None:
        raise CorrectionError(
            f"Triplets detected in {len(triplet_entries)} beat(s). To continue, specify "
            "--triplet merge (combine three notes into one) or --triplet round (snap to the binary grid).",
            triplet_entries,
        )

    out: Dict[int, List[Note]] = {}
    for ch, notes in mono.items():
        if ch in perc:
            out[ch] = _normalize_percussion(ch, notes, grid, log)
        else:
            out[ch] = _normalize_channel(
                ch, notes, grid, tpqn, flagged.get(ch, set()), opts.triplet,
                bar_ticks, opts.legato, log,
            )

    # Record analysis information.
    programs = source.programs()
    log.info.append("Mode: correct (best-effort)")
    grid_ticks = float(grid)
    log.info.append(f"Grid: {grid_ticks:g} ticks = 1/{4 * tpqn / grid_ticks:g} note ({grid_src})")
    log.info.append(f"Meter: {meter[0]}/{meter[1]} ({meter_src}), bar = {bar_ticks} ticks")
    log.info.append(f"Short-note threshold: {drop_src}")
    log.info.append(
        f"Percussion channel (ch{PERC_CHANNEL + 1}): "
        f"{'present' if PERC_CHANNEL in raw else 'absent'}, "
        f"excluded from grid estimation: {'yes' if perc else 'no'}"
    )
    for ch in sorted(raw):
        if ch == PERC_CHANNEL:
            kind = "percussion (GM ch10)"
        elif ch in programs:
            kind = f"GM program {programs[ch]} ({GM_FAMILIES[programs[ch] // 8]})"
        else:
            kind = "program unspecified"
        log.info.append(f"ch{ch + 1}: {kind}")
    log.info.append(f"Triplet policy: {opts.triplet or 'stop on detection'}")
    if log.deviations:
        mx, avg = max(log.deviations), sum(log.deviations) / len(log.deviations)
        log.info.append(f"Snap deviation (note starts): max {mx} ticks, mean {avg:.1f} ticks")
    off = sum(1 for d in log.deviations if d > 0.25 * grid_ticks)
    if off:
        log.add("offgrid", None, 0, f"{off} start position(s) moved by more than one quarter of a grid interval.")

    escalated = [e for e in log.entries if e[0] in opts.error_on]
    if escalated:
        raise CorrectionError(
            f"{len(escalated)} correction(s) matched --error-on: {', '.join(opts.error_on)}",
            escalated,
        )
    return out


# ======================================================================
# Layer 3: Notation (convert notes to MML using the primary unit and ties; unaware of corrections)
# ======================================================================
class Notation:
    NOTE_NAMES = ("c", "c+", "d", "d+", "e", "f", "f+", "g", "g+", "a", "a+", "b")

    def __init__(self, min_mml_length: int = 8):
        if min_mml_length not in MML_LENGTH_CHOICES:
            raise ValueError(f"min_mml_length must be one of {MML_LENGTH_CHOICES}.")
        self.min_mml_length = min_mml_length
        # (unit count, note value): one unit is min_mml_length; two units are the next larger value, up to a whole note.
        self._unit_counts: List[Tuple[int, int]] = []
        value, count = min_mml_length, 1
        while value >= 1:
            self._unit_counts.append((count, value))
            value, count = value // 2, count * 2
            if value == 0:
                break

    @staticmethod
    def primary_unit(channels: Dict[int, List[Note]], total_ticks: int, fallback: int) -> int:
        """Return the GCD of whole-note boundaries (starts and ends) and total duration."""
        positions = [x for notes in channels.values() for n in notes for x in (n[0], n[1])]
        positions.append(total_ticks)
        unit = reduce(math.gcd, positions)
        return unit if unit > 0 else fallback

    def lengths(self, units: int) -> List[int]:
        """Split an integer number of units into representable note values connected by ties."""
        remaining, result = units, []
        for count_units, length in reversed(self._unit_counts):
            n, remaining = divmod(remaining, count_units)
            result.extend([length] * n)
        if remaining:
            raise AssertionError(f"Could not decompose {units} unit(s).")
        return result

    def label(self, pitch: int) -> str:
        return f"o{pitch // 12 - 1}{self.NOTE_NAMES[pitch % 12]}"

    def render(self, notes: List[Note], unit: int, total_ticks: int) -> str:
        tokens: List[str] = []
        cursor = 0

        def rest(length_ticks: int) -> None:
            tokens.append(" ".join(f"r{l}" for l in self.lengths(length_ticks // unit)))

        for start, end, pitch, _ in notes:
            if start > cursor:
                rest(start - cursor)
            tokens.append("&".join(f"{self.label(pitch)}{l}" for l in self.lengths((end - start) // unit)))
            cursor = end
        if total_ticks > cursor:
            rest(total_ticks - cursor)
        return " ".join(tokens)


# ======================================================================
# Pipeline
# ======================================================================
def prepare(
    source: MidiSource, correct: Optional[CorrectOptions]
) -> Tuple[Dict[int, List[Note]], Optional[CorrectionLog]]:
    raw = source.notes_by_channel()
    if correct is not None:
        log = CorrectionLog()
        notes = normalize_channels(raw, source, correct, log)
        return {ch: n for ch, n in notes.items() if n}, log
    notes = {ch: truncate_overlaps(same_start_highest(n)) for ch, n in raw.items()}
    return {ch: n for ch, n in notes.items() if n}, None


def process_midi_to_mml(
    input_midi_path: str,
    min_mml_length: int = 8,
    correct: Optional[CorrectOptions] = None,
) -> Tuple[Dict[int, str], Dict[str, Any]]:
    source = MidiSource(input_midi_path)
    channels, log = prepare(source, correct)
    notation = Notation(min_mml_length)
    total = max((n[1] for notes in channels.values() for n in notes), default=0)
    unit = Notation.primary_unit(channels, total, source.tpqn)
    results = {ch: notation.render(notes, unit, total) for ch, notes in sorted(channels.items())}
    meta = {
        "tpqn": source.tpqn,
        "primary_unit_tick": unit,
        "min_mml_length": min_mml_length,
        "global_max_tick": total,
        "mode": "correct" if correct is not None else "lossless",
        "corrections": log,
        "note_counts": {ch: len(n) for ch, n in channels.items()},
    }
    return results, meta


# ======================================================================
# Diagnostics (--inspect): provide option-selection guidance and correction recommendations.
# ======================================================================
def inspect_midi(path: str) -> Tuple[List[str], List[str]]:
    """Return (report lines for stderr, recommended options for stdout)."""
    source = MidiSource(path)
    raw = source.notes_by_channel()
    lossless, _ = prepare(source, None)
    total = max((n[1] for ns in lossless.values() for n in ns), default=0)
    unit = Notation.primary_unit(lossless, total, source.tpqn)
    programs = source.programs()

    rep = [f"TPQN: {source.tpqn}", f"Total length: {total} ticks"]
    for ch in sorted(raw):
        if ch == PERC_CHANNEL:
            kind = "percussion (GM ch10)"
        elif ch in programs:
            kind = f"GM program {programs[ch]} ({GM_FAMILIES[programs[ch] // 8]})"
        else:
            kind = "program unspecified"
        rep.append(f"ch{ch + 1}: {len(raw[ch])} notes, {kind}")
    rep.append(f"Lossless primary unit: {unit} ticks = 1/{4 * source.tpqn / unit:g} note")

    # -m guidance: token and tie counts by note value for lossless notation.
    rep.append("-m choice (lossless notation size):")
    for m in (8, 16, 32, 64, 128, 256):
        results, _ = process_midi_to_mml(path, m)
        tokens = sum(len(s.split()) for s in results.values())
        ties = sum(s.count("&") for s in results.values())
        rep.append(f"  -m {m}: tokens={tokens}, ties={ties}")

    # Estimate corrections by trying the correction pipeline.
    suggest: List[str] = []
    triplet_found = False
    try:
        trial_log = process_midi_to_mml(path, 8, CorrectOptions())[1]["corrections"]
    except CorrectionError as exc:
        triplet_found = True
        trial_log = process_midi_to_mml(path, 8, CorrectOptions(triplet="round"))[1]["corrections"]
        rep.append(f"Triplets detected on {len(exc.entries)} beats (--triplet merge|round is required with --correct)")
    grid_line = next((l for l in trial_log.info if l.startswith("Grid:")), "")
    rep.append(f"Correction trial: {grid_line}")
    counts = trial_log.counts()
    rep.append("Correction trial counts: " + (", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "none"))
    grid_ticks = float(grid_line.split()[1]) if grid_line else float(unit)
    if unit < grid_ticks or counts.get("drop", 0) or triplet_found:
        suggest.append("--correct")
        rep.append("Suggestion: the lossless unit is finer than the estimated grid, or notes would be dropped: consider --correct")
    else:
        rep.append("Suggestion: lossless output is sufficient (no correction needed)")
    return rep, suggest


# ======================================================================
# Layer 4: CLI
# ======================================================================
def _positive_fraction_arg(parser: argparse.ArgumentParser, name: str, text: str) -> int:
    body = text[2:] if text.startswith("1/") else ""
    if not body.isdigit() or int(body) <= 0:
        parser.error(f"{name} must be 1/N (a subdivision of a whole note, e.g. 1/16).")
    return int(body)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=(
            "Convert MIDI to per-channel monophonic MML (pitch and duration only). "
            "The default is lossless; --correct normalizes performance timing and may discard information.\n"
            "When multiple tracks (one per channel) are written to stdout, separate them with a line containing only ;.\n"
            "(Single-channel output with -c and individual files with --split do not include separators.)\n"
            "\n"
            "Run with --spec mml to display the MML notation."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Exit codes: 0=success / 1=processing failure / 2=invalid usage / 3=correction needs user input (no MML output)",
    )
    p.add_argument("midi_file", nargs="?", help="Input MIDI file (.mid)")
    p.add_argument("-c", "--channel", type=int, metavar="N", help="Channel to output (1-16; drums are channel 10)")
    p.add_argument(
        "-m", "--min-mml-length", dest="min_mml_length", type=int, default=8,
        choices=MML_LENGTH_CHOICES, metavar="M",
        help="Note-value denominator for one unit (power of two, 1-256; default: 8). "
             "All values are lossless; only the number of ties and digits changes. Use --inspect for guidance.",
    )
    p.add_argument("--split", action="store_true",
                   help="Write <input>-chNN.mml for each channel to -o DIR; print each written path to stdout.")
    p.add_argument("-o", "--output", metavar="DIR",
                   help="Output directory for --split (created if missing; existing files are overwritten).")
    p.add_argument("--inspect", action="store_true",
                   help="Print diagnostics to stderr and suggested options (if needed) to stdout.")
    p.add_argument("--usage", action="store_true", help="Show brief usage and exit")
    p.add_argument("--spec", choices=sorted(SPEC_TEXTS), metavar="TOPIC",
                   help="Show the specification and exit (mml: MML notation)")
    p.add_argument("--debug", action="store_true", help="Show a traceback on error")

    g = p.add_argument_group(
        "Correction (requires --correct; best-effort and may discard information)"
    )
    g.add_argument("--correct", action="store_true",
                   help="Enable correction: snap note onsets and durations to a beat grid and remove very short notes.")
    g.add_argument("--grid", metavar="1/N", help="Grid resolution as a subdivision of a whole note (e.g. 1/16); inferred from data by default.")
    g.add_argument("--meter", metavar="N/D|auto", help="Meter (e.g. 4/4, 6/8); auto (default) uses MIDI metadata or 4/4.")
    g.add_argument("--triplet", choices=("merge", "round"),
                   help="How to handle triplets; if detected without a choice, stop (exit code 3). "
                        "merge=combine three notes into one (keep the first pitch); round=quantize to a binary grid (keep notes, alter rhythm).")
    g.add_argument("--percussion", choices=("exclude", "include"), default=None,
                   help="Exclude (default) or include the drum channel (10) when estimating the grid.")
    g.add_argument("--legato", type=float, metavar="RATIO",
                   help="Connect a note to the next when duration / onset interval is at least this ratio (staccato correction; default: 0.7).")
    g.add_argument("--drop-shorter", metavar="1/N", help="Remove notes shorter than 1/N of a whole note; inferred from data by default.")
    g.add_argument("--error-on", metavar="CATS",
                   help=f"Stop if any correction of the listed categories occurs (comma-separated: {', '.join(CORRECTION_CATEGORIES)}).")
    return p


def parse_options(parser: argparse.ArgumentParser, args: argparse.Namespace) -> Optional[CorrectOptions]:
    """Validate usage (exit code 2 on error) and build correction options."""
    if not args.midi_file:
        parser.error("Specify an input MIDI file.")
    if args.channel is not None and not 1 <= args.channel <= 16:
        parser.error("--channel must be between 1 and 16.")
    if args.split and not args.output:
        parser.error("--split requires an output directory with -o DIR.")
    if args.output and not args.split:
        parser.error("-o can only be used with --split.")
    if args.split and args.channel is not None:
        parser.error("--split and --channel cannot be used together.")

    sub = {
        "--grid": args.grid, "--meter": args.meter, "--triplet": args.triplet,
        "--percussion": args.percussion, "--legato": args.legato,
        "--drop-shorter": args.drop_shorter, "--error-on": args.error_on,
    }
    given = [k for k, v in sub.items() if v is not None]
    if args.inspect:
        if args.correct or given or args.split or args.channel is not None:
            parser.error("--inspect cannot be combined with conversion or correction options.")
        return None
    if given and not args.correct:
        parser.error(f"{', '.join(given)} require --correct.")
    if not args.correct:
        return None

    meter = None
    if args.meter not in (None, "auto"):
        num_s, _, den_s = args.meter.partition("/")
        if not (num_s.isdigit() and den_s.isdigit() and int(num_s) > 0 and int(den_s) > 0
                and int(den_s) & (int(den_s) - 1) == 0):
            parser.error("--meter must be N/D (D must be a power of two, e.g. 4/4 or 6/8) or auto.")
        meter = (int(num_s), int(den_s))
    error_on: Tuple[str, ...] = ()
    if args.error_on:
        error_on = tuple(s.strip() for s in args.error_on.split(",") if s.strip())
        bad = [s for s in error_on if s not in CORRECTION_CATEGORIES]
        if bad:
            parser.error(f"Invalid --error-on category: {', '.join(bad)} (valid: {', '.join(CORRECTION_CATEGORIES)}).")
    if args.legato is not None and not 0 < args.legato <= 1:
        parser.error("--legato must be greater than 0 and at most 1.")
    return CorrectOptions(
        grid=_positive_fraction_arg(parser, "--grid", args.grid) if args.grid else None,
        meter=meter,
        triplet=args.triplet,
        percussion=args.percussion or "exclude",
        legato=0.7 if args.legato is None else args.legato,
        drop_shorter=_positive_fraction_arg(parser, "--drop-shorter", args.drop_shorter) if args.drop_shorter else None,
        error_on=error_on,
    )


def analysis_header(meta: Dict[str, Any]) -> List[str]:
    # Output format: comment lines start with "//".
    lines = [
        "// ==================================================",
        "// [Analysis]",
        f"// Mode: {meta['mode']}",
        f"// TPQN: {meta['tpqn']}",
        f"// Primary Unit Tick (gcd of all note boundaries): {meta['primary_unit_tick']}",
        f"// MML length assigned to 1 unit (-m): {meta['min_mml_length']}",
        f"// Total MIDI Length: {meta['global_max_tick']} ticks",
        "// ==================================================",
    ]
    log: Optional[CorrectionLog] = meta["corrections"]
    if log is not None:
        lines.append("// [Corrections]")
        lines.extend(f"// {text}" for text in log.info)
        summary = ", ".join(f"{k}={v}" for k, v in sorted(log.counts().items())) or "none"
        lines.append(f"// Corrections: {summary}")
        lines.append("// ==================================================")
    return lines


def channel_block(ch: int, mml: str, meta: Dict[str, Any]) -> List[str]:
    lines = [f"// --- Channel {ch + 1} (Output Length: {meta['global_max_tick']} ticks) ---", mml]
    log: Optional[CorrectionLog] = meta["corrections"]
    if log is not None:
        shown: Dict[str, int] = {}
        for category, _, tick, text in log.for_channel(ch):
            shown[category] = shown.get(category, 0) + 1
            if shown[category] <= 20:
                lines.append(f"// Correction [{category}] tick {tick}: {text}")
        for category, count in sorted(shown.items()):
            if count > 20:
                lines.append(f"// Correction [{category}] ... {count - 20} more")
    return lines


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    if args.spec:
        sys.stdout.write(SPEC_TEXTS[args.spec])
        sys.exit(EXIT_OK)
    if args.usage:
        print(USAGE_TEXT)
        sys.exit(EXIT_OK)
    correct = parse_options(parser, args)

    try:
        if args.inspect:
            report, suggest = inspect_midi(args.midi_file)
            for line in report:
                print(line, file=sys.stderr)
            if suggest:
                print(" ".join(suggest))
            return

        results, meta = process_midi_to_mml(args.midi_file, args.min_mml_length, correct)
        if not results:
            if args.channel is not None:  # Requested channel is missing, so the request cannot be fulfilled.
                print(f"No data found for channel {args.channel}.", file=sys.stderr)
                sys.exit(EXIT_FAILURE)
            # Input was valid and conversion completed, but there is no content to output.
            print("Warning: No valid note data found; output is empty.", file=sys.stderr)
            return

        log: Optional[CorrectionLog] = meta["corrections"]
        if log is not None:
            for category, count in sorted(log.counts().items()):
                print(f"Warning: {count} correction(s) [{category}] (see output comments for details)", file=sys.stderr)
        elif PERC_CHANNEL in results:
            print(
                f"Warning: Note durations on channel {PERC_CHANNEL + 1} (drums) are not musically meaningful "
                "and can make the unit finer. Use --correct to exclude it from grid estimation.",
                file=sys.stderr,
            )

        header = analysis_header(meta)
        if args.split:
            out_dir = Path(args.output)
            out_dir.mkdir(parents=True, exist_ok=True)
            stem = Path(args.midi_file).stem
            for ch, mml in results.items():
                path = out_dir / f"{stem}-ch{ch + 1:02d}.mml"
                path.write_text("\n".join(header + [""] + channel_block(ch, mml, meta)) + "\n", encoding="utf-8")
                print(path)
            print(f"Wrote {len(results)} file(s) to {out_dir}.", file=sys.stderr)
            return

        selected = results
        if args.channel is not None:
            selected = {c: m for c, m in results.items() if c == args.channel - 1}
            if not selected:
                print(f"No data found for channel {args.channel}.", file=sys.stderr)
                sys.exit(EXIT_FAILURE)
        for line in header:
            print(line)
        print()
        last = list(selected)[-1]
        for ch, mml in selected.items():
            for line in channel_block(ch, mml, meta):
                print(line)
            if ch != last:
                print(";")  # Part separator, emitted only between channels.
            print()

    except CorrectionError as exc:
        print(f"Correction stopped: {exc}", file=sys.stderr)
        sys.exit(EXIT_DECISION)
    except SystemExit:
        raise
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        if args.debug:
            traceback.print_exc()
        else:
            print("(Use --debug to show details.)", file=sys.stderr)
        sys.exit(EXIT_FAILURE)


if __name__ == "__main__":
    main()
