"""
Lightweight pure-Python parser for .mid and .txt/.md tab files.
Maps melodies cleanly to the 7 keys: A S D F J K L (C D E F G A B).
"""

from collections import defaultdict
import random
import re
import struct

KEY_ORDER = ["A", "S", "D", "F", "J", "K", "L"]
SEMITONE_TO_KEY = {
    0: "A", 1: "A",
    2: "S",
    3: "D", 4: "D",
    5: "F", 6: "F",
    7: "J", 8: "J",
    9: "K",
    10: "L", 11: "L",
}
WHITE_SEMITONES = {0, 2, 4, 5, 7, 9, 11}


def _read_vlq(data: bytes, pos: int):
    val = 0
    while True:
        b = data[pos]
        pos += 1
        val = (val << 7) | (b & 0x7F)
        if not (b & 0x80):
            break
    return val, pos


def _shift_score(weighted_pitches: list[tuple[int, float]], sh: int) -> float:
    """Compute duration-weighted white-key match score for semitone shift `sh`."""
    score = 0.0
    for p, w in weighted_pitches:
        if ((p + sh) % 12) in WHITE_SEMITONES:
            score += w
    return score


def _best_shift_to_c_major(
    weighted_pitches: list[tuple[int, float]],
    prefer_shift: int = 0,
) -> int:
    """Find the semitone shift (-5..+6) that maximizes duration-weighted white-key matches."""
    if not weighted_pitches:
        return prefer_shift
    best_shift = prefer_shift
    best_score = -1.0
    for sh in range(-5, 7):
        score = _shift_score(weighted_pitches, sh)
        # Small bonus if final/cadence note lands on C (0) or G (7) or A (9)
        last_pc = (weighted_pitches[-1][0] + sh) % 12
        if last_pc in (0, 7, 9):
            score += 0.35
        if score > best_score + 1e-6:
            best_score = score
            best_shift = sh
        elif abs(score - best_score) <= 1e-6:
            # Prefer keeping current shift, then smaller transposition distance
            if sh == prefer_shift or (best_shift != prefer_shift and abs(sh) < abs(best_shift)):
                best_shift = sh
    return best_shift


def _snap_to_white_semitone(
    tp: int,
    prev_white_tp: int | None,
    next_raw_tp: int | None,
) -> int:
    """Map a transposed MIDI pitch to a white-key pitch while preserving melodic contour."""
    if (tp % 12) in WHITE_SEMITONES:
        return tp

    lo = tp - 1
    hi = tp + 1

    def _candidate_score(cand: int) -> float:
        s = 0.0
        if prev_white_tp is not None:
            # Avoid repeating the previous note when pitch actually moved
            if cand == prev_white_tp:
                s -= 2.0
            # Reward small, natural step motion
            dist = abs(cand - prev_white_tp)
            if 1 <= dist <= 4:
                s += 1.0
        if next_raw_tp is not None:
            # Preserve direction toward next note
            raw_dir = next_raw_tp - tp
            cand_dir = next_raw_tp - cand
            if raw_dir != 0 and (raw_dir > 0) == (cand_dir > 0) and cand != next_raw_tp:
                s += 1.2
        # Tie-breaker matching standard SEMITONE_TO_KEY preference
        if SEMITONE_TO_KEY[tp % 12] == SEMITONE_TO_KEY[cand % 12]:
            s += 0.2
        return s

    return lo if _candidate_score(lo) >= _candidate_score(hi) else hi


def inspect_midi_tracks(path: str) -> list[dict]:
    """Return metadata for each track with notes in a MIDI file."""
    with open(path, "rb") as f:
        data = f.read()

    if len(data) < 14 or data[:4] != b"MThd":
        raise ValueError("File không phải định dạng MIDI hợp lệ.")

    _, _, _, ntrks, div = struct.unpack(">4sIHHH", data[:14])
    pos = 14
    tracks = []

    for idx in range(ntrks):
        if pos + 8 > len(data):
            break
        _, tlen = struct.unpack(">4sI", data[pos:pos + 8])
        pos += 8
        tend = pos + tlen
        tick = 0
        running = 0
        name = ""
        note_count = 0
        pitches = []

        while pos < tend:
            delta, pos = _read_vlq(data, pos)
            tick += delta
            status = data[pos]
            if status < 0x80:
                status = running
            else:
                pos += 1
                if status < 0xF0:
                    running = status

            if status == 0xFF:
                mtype = data[pos]
                pos += 1
                mlen, pos = _read_vlq(data, pos)
                mdata = data[pos:pos + mlen]
                pos += mlen
                if mtype == 0x03 and not name:
                    name = mdata.decode("utf-8", errors="replace").strip()
            elif status in (0xF0, 0xF7):
                slen, pos = _read_vlq(data, pos)
                pos += slen
            else:
                ev = status & 0xF0
                if ev in (0xC0, 0xD0):
                    pos += 1
                else:
                    d1, d2 = data[pos], data[pos + 1]
                    pos += 2
                    if ev == 0x90 and d2 > 0:
                        note_count += 1
                        pitches.append(d1)

        if note_count > 0:
            avg_pitch = sum(pitches) / len(pitches)
            label = f"Track {idx + 1}" + (f" ({name})" if name else "") + f" — {note_count} nốt"
            tracks.append({
                "index": idx,
                "name": name,
                "label": label,
                "note_count": note_count,
                "avg_pitch": avg_pitch,
            })

    return tracks


def parse_midi(
    path: str,
    track_index: int | None = None,
    melody_only: bool = True,
    transpose_override: int | None = None,
    preserve_song_timing: bool = False,
) -> list[tuple[float, str, float]]:
    """
    Parse a MIDI file into a list of (time_seconds, key_letter, duration_seconds) events.
    Automatically handles tempo changes, per-section key changes, and melody extraction.
    When `preserve_song_timing=True`, timestamps are anchored to the earliest note across
    ALL tracks (preserving intro rests for multi-track duets) and transposition uses a
    shared song-wide shift per section so all tracks stay in the same key.
    """
    with open(path, "rb") as f:
        data = f.read()

    if len(data) < 14 or data[:4] != b"MThd":
        raise ValueError("File không phải định dạng MIDI hợp lệ.")

    _, _, _, ntrks, div = struct.unpack(">4sIHHH", data[:14])
    pos = 14

    all_tempos = [(0, 500000)]  # default 120 BPM
    all_keysigs = []
    tracks_events = []

    for idx in range(ntrks):
        if pos + 8 > len(data):
            break
        _, tlen = struct.unpack(">4sI", data[pos:pos + 8])
        pos += 8
        tend = pos + tlen
        tick = 0
        running = 0
        active = {}
        events = []

        while pos < tend:
            delta, pos = _read_vlq(data, pos)
            tick += delta
            status = data[pos]
            if status < 0x80:
                status = running
            else:
                pos += 1
                if status < 0xF0:
                    running = status

            if status == 0xFF:
                mtype = data[pos]
                pos += 1
                mlen, pos = _read_vlq(data, pos)
                mdata = data[pos:pos + mlen]
                pos += mlen
                if mtype == 0x51 and mlen == 3:
                    us_per_beat = (mdata[0] << 16) | (mdata[1] << 8) | mdata[2]
                    all_tempos.append((tick, us_per_beat))
                elif mtype == 0x59 and mlen == 2:
                    sf = struct.unpack("b", mdata[:1])[0]
                    all_keysigs.append((tick, sf))
            elif status in (0xF0, 0xF7):
                slen, pos = _read_vlq(data, pos)
                pos += slen
            else:
                ev = status & 0xF0
                if ev in (0xC0, 0xD0):
                    pos += 1
                else:
                    d1, d2 = data[pos], data[pos + 1]
                    pos += 2
                    if ev == 0x90 and d2 > 0:
                        active[d1] = tick
                    elif ev == 0x80 or (ev == 0x90 and d2 == 0):
                        if d1 in active:
                            events.append((active.pop(d1), tick, d1))

        # Close any unclosed notes
        for p, st in active.items():
            events.append((st, st + div // 2, p))

        tracks_events.append(events)

    # Choose track if not specified: pick the non-empty track with highest average pitch
    if track_index is None:
        candidates = [
            (i, sum(p for _, _, p in evs) / len(evs))
            for i, evs in enumerate(tracks_events)
            if evs
        ]
        if not candidates:
            return []
        track_index = max(candidates, key=lambda x: x[1])[0]

    raw_events = sorted(tracks_events[track_index])
    if not raw_events:
        return []

    # Build tempo map (deduplicate by tick, keeping latest)
    tempo_by_tick = {}
    for t, us in all_tempos:
        tempo_by_tick[t] = us
    tempo_points = sorted(tempo_by_tick.items())

    def tick_to_sec(target_tick: int) -> float:
        sec = 0.0
        prev_t = 0
        cur_us = tempo_points[0][1]
        for t, us in tempo_points:
            if t >= target_tick:
                break
            if t > prev_t:
                sec += ((t - prev_t) / div) * (cur_us / 1_000_000.0)
                prev_t = t
            cur_us = us
        sec += ((target_tick - prev_t) / div) * (cur_us / 1_000_000.0)
        return sec

    # Extract top melody line (strip chords and accompaniment below sustained melody)
    by_t = defaultdict(list)
    for st, en, p in raw_events:
        by_t[st].append((p, en))

    mel_notes = []  # list of (st, en, top_p, weight)
    for st in sorted(by_t):
        top_p, top_en = max(by_t[st], key=lambda x: x[0])
        if melody_only:
            sustained_max = max((p for s0, e0, p in raw_events if s0 < st < e0), default=-1)
            if top_p < sustained_max and len(by_t[st]) >= 2:
                continue
            # Ignore very low bass notes when higher melody exists in the track
            if top_p < 55 and any(p >= 60 for _, _, p in raw_events):
                continue
        dur_beats = max(0.1, (top_en - st) / max(1, div))
        weight = min(4.0, max(0.25, dur_beats))
        mel_notes.append((st, top_en, top_p, weight))

    if not mel_notes:
        return []

    if transpose_override is not None:
        note_shifts = [int(transpose_override)] * len(mel_notes)
    else:
        # Per-key-signature section + phrase-level modulation detection
        ks_ticks = sorted(set([0] + [kt for kt, _ in all_keysigs]))
        ks_ticks.append(10**12)
        note_shifts = [0] * len(mel_notes)

        for i in range(len(ks_ticks) - 1):
            t0, t1 = ks_ticks[i], ks_ticks[i + 1]
            sec_indices = [idx_n for idx_n, (st, _, _, _) in enumerate(mel_notes) if t0 <= st < t1]
            if not sec_indices:
                continue

            sec_wp = [(mel_notes[idx_n][2], mel_notes[idx_n][3]) for idx_n in sec_indices]
            if preserve_song_timing:
                # Use a shared song-wide key shift across all tracks so duet tracks stay in harmony
                all_song_wp = [
                    (p, min(4.0, max(0.25, (en - st) / max(1, div))))
                    for evs in tracks_events
                    for (st, en, p) in evs
                    if t0 <= st < t1
                ]
                shared_shift = _best_shift_to_c_major(all_song_wp or sec_wp, prefer_shift=0)
                for idx_n in sec_indices:
                    note_shifts[idx_n] = shared_shift
                continue

            base_shift = _best_shift_to_c_major(sec_wp, prefer_shift=0)

            # Split section into musical phrases (on rest gaps >= 0.8 beats or >= 16 notes)
            phrases: list[list[int]] = [[sec_indices[0]]]
            for idx_n in sec_indices[1:]:
                prev_idx = phrases[-1][-1]
                gap_beats = (mel_notes[idx_n][0] - mel_notes[prev_idx][1]) / max(1, div)
                if gap_beats >= 0.8 or len(phrases[-1]) >= 24:
                    phrases.append([idx_n])
                else:
                    phrases[-1].append(idx_n)

            cur_shift = base_shift
            for ph in phrases:
                ph_wp = [(mel_notes[idx_n][2], mel_notes[idx_n][3]) for idx_n in ph]
                ph_total_w = sum(w for _, w in ph_wp)
                cur_score = _shift_score(ph_wp, cur_shift)
                cand_shift = _best_shift_to_c_major(ph_wp, prefer_shift=cur_shift)
                cand_score = _shift_score(ph_wp, cand_shift)
                # Switch phrase shift only on meaningful improvement (>= 12% of phrase weight)
                if cand_shift != cur_shift and (cand_score - cur_score) >= max(0.8, 0.12 * ph_total_w):
                    cur_shift = cand_shift
                for idx_n in ph:
                    note_shifts[idx_n] = cur_shift

    # Convert to (seconds_from_start, key_letter, duration_seconds) with contour-preserving accidental snap
    if preserve_song_timing:
        all_start_ticks = [ev[0] for evs in tracks_events for ev in evs]
        first_sec = tick_to_sec(min(all_start_ticks)) if all_start_ticks else tick_to_sec(mel_notes[0][0])
    else:
        first_sec = tick_to_sec(mel_notes[0][0])
    result = []
    prev_white_tp: int | None = None
    for i, (st, en, p, _) in enumerate(mel_notes):
        tp = p + note_shifts[i]
        next_raw_tp = (mel_notes[i + 1][2] + note_shifts[i + 1]) if (i + 1 < len(mel_notes)) else None
        white_tp = _snap_to_white_semitone(tp, prev_white_tp, next_raw_tp)
        prev_white_tp = white_tp
        key = SEMITONE_TO_KEY[white_tp % 12]
        start_sec = max(0.0, tick_to_sec(st) - first_sec)
        dur_sec = max(0.05, tick_to_sec(en) - tick_to_sec(st))
        result.append((start_sec, key, dur_sec))

    return result


def shape_performance(
    notes: list[tuple[float, str, float]] | list[tuple[float, str]],
    speed: float = 1.0,
    sustain: bool = True,
    humanize: bool = True,
    seed: int | None = None,
) -> list[tuple[float, str, float]]:
    """
    Transform raw parsed notes into expressive performance events:
    (start_sec_scaled, key_letter, hold_sec).

    - sustain=True: holds keys according to MIDI note duration with clean legato/re-articulation.
    - humanize=True: adds subtle micro-timing, phrase-end ritardando, and anti-machine-gun smoothing.
    """
    if not notes:
        return []

    speed = max(0.25, float(speed))
    rng = random.Random(seed)

    # Normalize to (start, key, dur) in speed-scaled seconds
    raw: list[tuple[float, str, float]] = []
    for item in notes:
        if len(item) >= 3:
            t, k, d = float(item[0]) / speed, str(item[1]), max(0.04, float(item[2]) / speed)
        else:
            t, k, d = float(item[0]) / speed, str(item[1]), 0.18 / speed
        raw.append((t, k, d))

    # Filter ultra-tight same-key duplicates (< 45ms) that sound like glitches after 7-key collapse
    cleaned: list[tuple[float, str, float]] = [raw[0]]
    for t, k, d in raw[1:]:
        prev_t, prev_k, prev_d = cleaned[-1]
        if k == prev_k and (t - prev_t) < 0.045:
            cleaned[-1] = (prev_t, prev_k, max(prev_d, (t - prev_t) + d))
            continue
        cleaned.append((t, k, d))

    n = len(cleaned)
    starts = [x[0] for x in cleaned]
    keys = [x[1] for x in cleaned]
    durs = [x[2] for x in cleaned]

    if humanize:
        # 1. Detect musical phrases (rest gap >= 0.22s or long IOI >= 0.65s)
        phrase_ends: set[int] = set()
        for i in range(n - 1):
            ioi = starts[i + 1] - starts[i]
            rest_gap = starts[i + 1] - (starts[i] + durs[i])
            if rest_gap >= 0.22 or ioi >= 0.65:
                phrase_ends.add(i)
        phrase_ends.add(n - 1)

        # 2. Gentle cumulative rubato + phrase-end ritardando + smooth micro-timing
        adj_starts: list[float] = []
        cum_rubato = 0.0
        drift = 0.0
        for i in range(n):
            ioi_prev = (starts[i] - starts[i - 1]) if i > 0 else 0.3
            # Smooth wandering micro-drift (never jerky)
            drift = 0.6 * drift + rng.gauss(0.0, 0.0045)
            drift = max(-0.012, min(0.012, drift))

            # Scale micro-jitter down on fast runs so 16th notes stay crisp
            jitter_scale = min(1.0, max(0.25, ioi_prev / 0.20))
            jitter = max(-0.014, min(0.014, rng.gauss(0.0, 0.006) * jitter_scale))

            # Subtle phrase-end breathing (slow down slightly on the last note before a rest)
            if i in phrase_ends and i > 0 and ioi_prev < 0.8:
                cum_rubato += min(0.032, ioi_prev * 0.08)

            # Slight breath before starting a new phrase after a rest
            if (i - 1) in phrase_ends and i > 0:
                cum_rubato += rng.uniform(0.004, 0.016)

            t_new = max(0.0, starts[i] + cum_rubato + drift + jitter)
            if adj_starts and t_new < adj_starts[-1] + 0.038:
                t_new = adj_starts[-1] + 0.038
            adj_starts.append(t_new)

        # Preserve original first-note offset (0.0 for solo, or intro rest for duet tracks)
        shift_back = adj_starts[0] - starts[0]
        starts = [max(0.0, t - shift_back) for t in adj_starts]

    # 3. Compute safe hold duration for each note
    shaped: list[tuple[float, str, float]] = []
    for i in range(n):
        t = starts[i]
        k = keys[i]
        d = min(durs[i], 3.2)

        if not sustain:
            hold = 0.035
            if humanize:
                hold = rng.uniform(0.032, 0.048)
        else:
            if humanize:
                d = d * rng.uniform(0.95, 1.04)

            if i + 1 < n:
                gap_next = starts[i + 1] - t
                if keys[i + 1] == k:
                    # Same key repeated: leave a clear re-articulation gap
                    re_gap = min(0.06, max(0.028, gap_next * 0.22))
                    max_hold = max(0.032, gap_next - re_gap)
                else:
                    # Different key: release 15ms before next note for safe, smooth legato
                    max_hold = max(0.032, gap_next - 0.015)
                hold = min(d, max_hold)
            else:
                # Let final note ring out naturally
                hold = min(max(d, 0.16), 2.5)

            hold = max(0.032, hold)

        shaped.append((t, k, hold))

    return shaped


def parse_text_tab(path: str, step_seconds: float = 0.28) -> list[tuple[float, str, float]]:
    """
    Parse a .txt or .md tab file containing keys A S D F J K L and pauses (—, -).
    """
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()

    # If markdown has fenced code blocks, extract only inside them to avoid headings
    code_blocks = re.findall(r"```[^\n]*\n(.*?)```", text, flags=re.DOTALL)
    content = "\n".join(code_blocks) if code_blocks else text

    valid_keys = set(KEY_ORDER)
    result = []
    cur_time = 0.0

    for line in content.splitlines():
        tokens = line.strip().split()
        if not tokens:
            continue
        has_note = False
        for tok in tokens:
            up = tok.upper().strip("()[].,")
            if up in valid_keys:
                result.append((cur_time, up, step_seconds * 0.85))
                cur_time += step_seconds
                has_note = True
            elif tok in ("—", "-", "|", "/"):
                cur_time += step_seconds * 0.85
        if has_note:
            cur_time += step_seconds * 0.5

    return result
