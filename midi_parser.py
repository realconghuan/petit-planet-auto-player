"""
High-fidelity pure-Python MIDI-to-7-key converter for Petit Planet (A S D F J K L = C D E F G A B).

Key musical enhancements for 1-octave diatonic instruments:
1. Channel & GM-Instrument awareness: automatically excludes MIDI Channel 10 (percussion)
   and splits multi-channel Format-0 tracks so lead vocal/melody isn't polluted by drums/bass.
2. Polyphonic Piano Skyline extractor: clusters rolled chords (~35ms), filters ghost/echo notes,
   strips left-hand arpeggios & inner chord accompaniment under sustained melody notes, and
   applies CC64 sustain-pedal duration extension.
3. 1-Octave Contour-Aware Transposition: jointly optimizes diatonic (white-key) accuracy AND
   7-key melodic contour preservation (minimizing B|C octave-wrap inversions) with stable
   song-wide tonal centers (no erratic 1-bar key jumps, while supporting real final-chorus modulations).
4. Context-aware accidental snapping: keeps repeated black keys consistent and preserves
   passing/neighbor note contour on the physical 7 keys.
"""

from __future__ import annotations

from collections import defaultdict
import math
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
WHITE_TO_INDEX = {0: 0, 2: 1, 4: 2, 5: 3, 7: 4, 9: 5, 11: 6}

# Compact General MIDI instrument family names for helpful track labels
_GM_FAMILY_NAMES = (
    (0, 7, "Piano"),
    (8, 15, "Chromatic"),
    (16, 23, "Organ"),
    (24, 31, "Guitar"),
    (32, 39, "Bass"),
    (40, 47, "Strings/Violin"),
    (48, 55, "Ensemble/Voice"),
    (56, 63, "Brass"),
    (64, 71, "Reed/Sax"),
    (72, 79, "Flute/Pipe"),
    (80, 87, "Synth Lead"),
    (88, 95, "Synth Pad"),
    (96, 103, "Synth FX"),
    (104, 111, "Ethnic"),
    (112, 119, "Percussive"),
    (120, 127, "SFX"),
)


def _gm_program_name(prog: int | None) -> str:
    if prog is None:
        return ""
    for lo, hi, label in _GM_FAMILY_NAMES:
        if lo <= prog <= hi:
            return label
    return ""


def _read_vlq(data: bytes, pos: int) -> tuple[int, int]:
    val = 0
    n = len(data)
    while pos < n:
        b = data[pos]
        pos += 1
        val = (val << 7) | (b & 0x7F)
        if not (b & 0x80):
            break
    return val, pos


# ── Low-level MIDI Reader ───────────────────────────────────────────────────


def _read_raw_midi(path: str) -> dict:
    """
    Parse raw SMF (Format 0/1/2) into tempo map, key signatures, and virtual tracks.
    If an MTrk contains multiple MIDI channels (common in Format 0 files), each pitched
    channel is exposed as a distinct virtual track while excluding Channel 10 (ch==9) drums.
    """
    with open(path, "rb") as f:
        data = f.read()

    if len(data) < 14 or data[:4] != b"MThd":
        raise ValueError("File không phải định dạng MIDI hợp lệ.")

    _, hdr_len, fmt, ntrks, div = struct.unpack(">4sIHHH", data[:14])
    if div & 0x8000 or div == 0:
        div = 480
    pos = 8 + hdr_len

    all_tempos: list[tuple[int, int]] = [(0, 500000)]  # default 120 BPM
    all_keysigs: list[tuple[int, int]] = []
    raw_mtrks: list[dict] = []

    for mtrk_idx in range(ntrks):
        if pos + 8 > len(data):
            break
        chunk_id, tlen = struct.unpack(">4sI", data[pos : pos + 8])
        pos += 8
        tend = min(len(data), pos + tlen)
        if chunk_id != b"MTrk":
            pos = tend
            continue

        tick = 0
        running = 0
        name = ""
        programs_by_ch: dict[int, int] = {}
        # active[(ch, pitch)] = list of (start_tick, velocity)
        active: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
        # pedal_down_tick[ch] = tick or None; pedal_spans[ch] = list of (down_tick, up_tick)
        pedal_down: dict[int, int | None] = {}
        pedal_spans: dict[int, list[tuple[int, int]]] = defaultdict(list)
        # events_by_ch[ch] = list of (start_tick, end_tick, pitch, velocity)
        events_by_ch: dict[int, list[tuple[int, int, int, int]]] = defaultdict(list)

        while pos < tend:
            delta, pos = _read_vlq(data, pos)
            tick += delta
            if pos >= tend:
                break
            status = data[pos]
            if status < 0x80:
                status = running
            else:
                pos += 1
                if status < 0xF0:
                    running = status

            if status == 0xFF:
                if pos >= tend:
                    break
                mtype = data[pos]
                pos += 1
                mlen, pos = _read_vlq(data, pos)
                mdata = data[pos : pos + mlen]
                pos += mlen
                if mtype == 0x03 and not name:
                    name = mdata.decode("utf-8", errors="replace").strip()
                elif mtype == 0x51 and mlen == 3:
                    us_per_beat = (mdata[0] << 16) | (mdata[1] << 8) | mdata[2]
                    if us_per_beat > 0:
                        all_tempos.append((tick, us_per_beat))
                elif mtype == 0x59 and mlen >= 2:
                    sf = struct.unpack("b", mdata[:1])[0]
                    all_keysigs.append((tick, sf))
            elif status in (0xF0, 0xF7):
                slen, pos = _read_vlq(data, pos)
                pos += slen
            else:
                ev = status & 0xF0
                ch = status & 0x0F
                if ev == 0xC0:
                    if pos < tend:
                        prog = data[pos]
                        pos += 1
                        programs_by_ch.setdefault(ch, prog)
                elif ev == 0xD0:
                    pos += 1
                elif ev in (0x80, 0x90, 0xA0, 0xB0, 0xE0):
                    if pos + 1 >= tend:
                        pos = tend
                        break
                    d1, d2 = data[pos], data[pos + 1]
                    pos += 2
                    if ev == 0x90 and d2 > 0:
                        stack = active[(ch, d1)]
                        # If same pitch re-triggered without note-off, close previous cleanly
                        if stack:
                            st0, vel0 = stack.pop()
                            if tick > st0:
                                events_by_ch[ch].append((st0, tick, d1, vel0))
                        stack.append((tick, d2))
                    elif ev == 0x80 or (ev == 0x90 and d2 == 0):
                        stack = active.get((ch, d1))
                        if stack:
                            st0, vel0 = stack.pop(0)
                            en0 = max(st0 + 1, tick)
                            events_by_ch[ch].append((st0, en0, d1, vel0))
                    elif ev == 0xB0 and d1 == 64:
                        # CC 64 Damper / Sustain Pedal
                        if d2 >= 64:
                            if pedal_down.get(ch) is None:
                                pedal_down[ch] = tick
                        else:
                            p_st = pedal_down.get(ch)
                            if p_st is not None and tick > p_st:
                                pedal_spans[ch].append((p_st, tick))
                            pedal_down[ch] = None
                else:
                    # Unknown status byte; advance safely
                    pos += 1

        # Close any unclosed notes & pedals
        for (ch, p), stack in active.items():
            for st0, vel0 in stack:
                events_by_ch[ch].append((st0, st0 + div // 2, p, vel0))
        for ch, p_st in pedal_down.items():
            if p_st is not None and tick > p_st:
                pedal_spans[ch].append((p_st, tick))

        # Apply subtle CC64 sustain-pedal duration extension per channel
        for ch, evs in events_by_ch.items():
            spans = pedal_spans.get(ch)
            if not spans or not evs:
                continue
            evs.sort(key=lambda x: (x[0], x[2]))
            spans.sort()
            extended: list[tuple[int, int, int, int]] = []
            s_idx = 0
            n_spans = len(spans)
            for st0, en0, p, vel in evs:
                while s_idx < n_spans and spans[s_idx][1] <= en0:
                    s_idx += 1
                if s_idx < n_spans:
                    sp_st, sp_en = spans[s_idx]
                    # If pedal is held when key releases, sustain up to pedal release (cap +2.5 beats)
                    if sp_st <= en0 < sp_en:
                        en0 = min(sp_en, en0 + int(div * 2.5))
                extended.append((st0, en0, p, vel))
            events_by_ch[ch] = extended

        raw_mtrks.append({
            "mtrk_idx": mtrk_idx,
            "name": name,
            "programs": programs_by_ch,
            "events_by_ch": events_by_ch,
        })
        pos = tend

    # Build virtual tracks:
    # - Exclude channel 9 (GM Channel 10 Percussion) unless the entire file ONLY has channel 9.
    has_non_drum = any(
        ch != 9 and len(evs) > 0
        for tr in raw_mtrks
        for ch, evs in tr["events_by_ch"].items()
    )

    virtual_tracks: list[dict] = []
    for tr in raw_mtrks:
        ch_items = [
            (ch, evs)
            for ch, evs in sorted(tr["events_by_ch"].items())
            if evs and (ch != 9 or not has_non_drum)
        ]
        if not ch_items:
            continue

        # Split into per-channel virtual tracks when a single MTrk bundles multiple channels (Format 0)
        split_channels = len(ch_items) > 1
        for ch, evs in ch_items:
            evs_sorted = sorted(evs, key=lambda x: (x[0], -x[2]))
            prog = tr["programs"].get(ch)
            gm_name = _gm_program_name(prog)
            t_name = tr["name"]
            if split_channels:
                desc = f"{t_name} · Ch.{ch + 1}" if t_name else f"Ch.{ch + 1}"
                if gm_name:
                    desc += f" ({gm_name})"
                base_label = f"Track {tr['mtrk_idx'] + 1} [{desc}]"
            else:
                desc = t_name or gm_name
                base_label = f"Track {tr['mtrk_idx'] + 1}" + (f" ({desc})" if desc else "")

            v_idx = len(virtual_tracks)
            virtual_tracks.append({
                "index": v_idx,
                "mtrk_idx": tr["mtrk_idx"],
                "channel": ch,
                "program": prog,
                "name": t_name,
                "gm_name": gm_name,
                "base_label": base_label,
                "events": evs_sorted,
            })

    # Deduplicate tempo map by tick, keeping latest
    tempo_by_tick: dict[int, int] = {}
    for t, us in all_tempos:
        tempo_by_tick[t] = us
    tempo_points = sorted(tempo_by_tick.items())

    return {
        "div": div,
        "tempos": tempo_points,
        "keysigs": sorted(all_keysigs),
        "tracks": virtual_tracks,
    }


def _make_tick_to_sec(div: int, tempo_points: list[tuple[int, int]]):
    # Precompute cumulative seconds at each tempo change for O(log N) / fast lookup
    checkpoints: list[tuple[int, float, int]] = []
    sec = 0.0
    prev_t = 0
    cur_us = tempo_points[0][1] if tempo_points else 500000
    for t, us in tempo_points:
        if t > prev_t:
            sec += ((t - prev_t) / div) * (cur_us / 1_000_000.0)
            prev_t = t
        cur_us = us
        checkpoints.append((prev_t, sec, cur_us))

    if not checkpoints:
        checkpoints.append((0, 0.0, 500000))

    def tick_to_sec(target_tick: int) -> float:
        if target_tick <= 0:
            return 0.0
        # Walk checkpoints (usually 1..20 entries)
        last_t, last_sec, last_us = checkpoints[0]
        for cp_t, cp_sec, cp_us in checkpoints:
            if cp_t > target_tick:
                break
            last_t, last_sec, last_us = cp_t, cp_sec, cp_us
        return last_sec + ((target_tick - last_t) / div) * (last_us / 1_000_000.0)

    return tick_to_sec


# ── Lead-Track Scoring ──────────────────────────────────────────────────────


def _score_melody_track(tr: dict, song_span_ticks: int, div: int) -> float:
    """
    Score how likely a virtual track is the song's primary recognizable vocal/lead melody
    (vs bass, accompaniment chords, sparse SFX chimes, or background pads).
    """
    evs: list[tuple[int, int, int, int]] = tr["events"]
    if not evs:
        return -1e9

    n = len(evs)
    pitches = [p for _, _, p, _ in evs]
    avg_p = sum(pitches) / n

    # 1. Register preference: human vocal / lead melodies live primarily around 58..82 (Bb3..Bb5)
    if 60 <= avg_p <= 80:
        reg_score = 30.0
    elif 54 <= avg_p < 60:
        reg_score = 18.0 - (60.0 - avg_p) * 2.0
    elif 80 < avg_p <= 88:
        reg_score = 24.0 - (avg_p - 80.0) * 2.0
    elif avg_p < 54:
        reg_score = -25.0 - (54.0 - avg_p) * 1.5
    else:
        reg_score = -10.0

    # 2. Note count & song timeline coverage (avoid picking a 10-note piccolo ornament!)
    tr_span = max(1, evs[-1][1] - evs[0][0])
    coverage = min(1.0, tr_span / max(1, song_span_ticks))
    density_score = min(28.0, math.log2(max(2, n)) * 3.5) + coverage * 22.0
    if n < 12:
        density_score -= 30.0

    # 3. Monophonic / lead-line clarity & melodic step continuity
    by_tick: dict[int, list[int]] = defaultdict(list)
    for st, _, p, _ in evs:
        by_tick[st].append(p)
    unique_onsets = len(by_tick)
    poly_ratio = n / max(1, unique_onsets)  # 1.0 = purely monophonic, 3.5 = dense block chords
    mono_score = max(-12.0, 16.0 - (poly_ratio - 1.0) * 10.0)

    top_line = [max(by_tick[t]) for t in sorted(by_tick)]
    if len(top_line) >= 4:
        steps = [abs(top_line[i + 1] - top_line[i]) for i in range(len(top_line) - 1)]
        stepwise_frac = sum(1 for s in steps if 1 <= s <= 5) / len(steps)
        wild_leap_frac = sum(1 for s in steps if s > 12) / len(steps)
        contour_score = stepwise_frac * 20.0 - wild_leap_frac * 18.0
    else:
        contour_score = 0.0

    # 4. Track name & General MIDI program hints
    name_lo = (tr["name"] + " " + tr["gm_name"]).lower()
    hint_score = 0.0
    for kw in ("melody", "vocal", "voice", "lead", "main", "soprano", "flute", "violin", "obeo", "oboe", "right", "歌", "主旋律"):
        if kw in name_lo:
            hint_score += 24.0
            break
    for kw in ("bass", "drum", "perc", "pad", "chord", "accomp", "left", "arp", "sfx", "fx", "伴奏", "低音"):
        if kw in name_lo:
            hint_score -= 28.0
            break

    prog = tr["program"]
    if prog is not None:
        if 32 <= prog <= 39 or 112 <= prog <= 127:  # Bass / Percussive / SFX
            hint_score -= 30.0
        elif 88 <= prog <= 103:  # Synth Pad / FX
            hint_score -= 12.0
        elif 40 <= prog <= 42 or 64 <= prog <= 87:  # Solo Violin, Reed, Flute, Synth Lead
            hint_score += 12.0

    return reg_score + density_score + mono_score + contour_score + hint_score


def inspect_midi_tracks(path: str) -> list[dict]:
    """Return metadata for each playable pitched track/channel in a MIDI file."""
    parsed = _read_raw_midi(path)
    v_tracks = parsed["tracks"]
    if not v_tracks:
        return []

    all_min = min(tr["events"][0][0] for tr in v_tracks)
    all_max = max(max(en for _, en, _, _ in tr["events"]) for tr in v_tracks)
    song_span = max(1, all_max - all_min)

    out: list[dict] = []
    for tr in v_tracks:
        evs = tr["events"]
        pitches = [p for _, _, p, _ in evs]
        avg_pitch = sum(pitches) / len(pitches)
        lead_score = _score_melody_track(tr, song_span, parsed["div"])
        label = f"{tr['base_label']} — {len(evs)} nốt"
        out.append({
            "index": tr["index"],
            "name": tr["name"],
            "label": label,
            "note_count": len(evs),
            "avg_pitch": avg_pitch,
            "lead_score": lead_score,
        })
    return out


# ── Skyline Melody Extractor (Polyphonic Piano / Accompaniment Filter) ──────


def _extract_melody_events(
    raw_events: list[tuple[int, int, int, int]],
    tick_to_sec,
    div: int,
    melody_only: bool,
) -> list[tuple[int, int, int, float]]:
    """
    Extract clean monophonic melody notes `(start_tick, end_tick, pitch, weight)`
    from potentially polyphonic / piano-solo MIDI events `(st, en, pitch, vel)`.
    """
    if not raw_events:
        return []

    # 1. Filter ultra-weak echo/ghost notes (e.g. MIDI delay effects at <30% median velocity)
    vels = sorted(v for _, _, _, v in raw_events if v > 0)
    median_vel = vels[len(vels) // 2] if vels else 80
    min_vel = max(10, int(median_vel * 0.28)) if melody_only and median_vel >= 40 else 1
    filtered = [ev for ev in raw_events if ev[3] >= min_vel]
    if not filtered:
        filtered = list(raw_events)

    filtered.sort(key=lambda x: (x[0], -x[2]))

    # 2. Cluster simultaneous or human-rolled chord onsets (within ~35ms window)
    #    so rolled piano chords don't produce glitchy bass grace notes before the melody note!
    chord_window_sec = 0.035 if melody_only else 0.008
    clusters: list[list[tuple[int, int, int, int]]] = []
    cur_cluster: list[tuple[int, int, int, int]] = [filtered[0]]
    cluster_t0 = tick_to_sec(filtered[0][0])

    for ev in filtered[1:]:
        ev_sec = tick_to_sec(ev[0])
        if (ev_sec - cluster_t0) <= chord_window_sec:
            # Check if same pitch repeated quickly vs chord roll across different pitches
            cur_pitches = {x[2] for x in cur_cluster}
            if ev[2] not in cur_pitches:
                cur_cluster.append(ev)
                continue
        clusters.append(cur_cluster)
        cur_cluster = [ev]
        cluster_t0 = ev_sec
    clusters.append(cur_cluster)

    # Pick the top salient voice from each chord cluster
    # (keep earliest onset tick of the chord so rhythmic downbeat stays tight!)
    candidates: list[tuple[int, int, int, int, float]] = []  # (st, en, pitch, vel, sec)
    for cl in clusters:
        chord_st = cl[0][0]
        chord_sec = tick_to_sec(chord_st)
        if len(cl) == 1:
            st0, en0, p0, v0 = cl[0]
            candidates.append((st0, en0, p0, v0, chord_sec))
        else:
            # Prefer highest note, unless a slightly lower note in the chord is dramatically louder
            max_v = max(x[3] for x in cl)
            salient = [x for x in cl if x[3] >= max_v * 0.45] or cl
            top_ev = max(salient, key=lambda x: (x[2], x[3]))
            # Anchor onset to the chord's beat position, preserve the melody note's release
            en_adj = max(chord_st + (top_ev[1] - top_ev[0]), top_ev[1])
            candidates.append((chord_st, en_adj, top_ev[2], top_ev[3], chord_sec))

    if not melody_only or len(candidates) <= 3:
        out_all: list[tuple[int, int, int, float]] = []
        for st, en, p, _, _ in candidates:
            dur_beats = max(0.1, (en - st) / max(1, div))
            out_all.append((st, en, p, min(4.0, max(0.2, dur_beats))))
        return out_all

    # 3. Compute local upper-register skyline (80th percentile pitch in a sliding ±2.5s window)
    #    to separate right-hand melody from left-hand bass/arpeggio filler in solo piano MIDIs.
    n_cand = len(candidates)
    skyline_ref = [0] * n_cand
    left = 0
    right = 0
    for i in range(n_cand):
        t_i = candidates[i][4]
        while left < i and (t_i - candidates[left][4]) > 2.5:
            left += 1
        while right + 1 < n_cand and (candidates[right + 1][4] - t_i) <= 2.5:
            right += 1
        win_pitches = sorted(candidates[j][2] for j in range(left, right + 1))
        idx_80 = min(len(win_pitches) - 1, int(len(win_pitches) * 0.80))
        skyline_ref[i] = win_pitches[idx_80]

    has_upper_melody = any(p >= 60 for _, _, p, _, _ in candidates)

    # 4. Filter accompaniment notes underneath sustained melody & deep bass arpeggios
    mel_notes: list[tuple[int, int, int, float]] = []
    active_mel_st = -1
    active_mel_en = -1
    active_mel_p = -1

    for i, (st, en, p, vel, t_sec) in enumerate(candidates):
        ref_hi = skyline_ref[i]

        # (a) Reject deep left-hand bass notes when track clearly carries an upper melody
        if has_upper_melody and p < 48 and (ref_hi - p) >= 12:
            continue

        # (b) Reject left-hand accompaniment >1 octave below local upper skyline when upper melody is dense
        if (ref_hi - p) >= 14:
            # Check if there is another higher note within ±0.8s (confirming active 2-hand texture,
            # not a genuine solo dramatic low melody passage!)
            nearby_high = False
            for j in range(max(0, i - 6), min(n_cand, i + 7)):
                if j != i and abs(candidates[j][4] - t_sec) <= 0.85 and (candidates[j][2] - p) >= 10:
                    nearby_high = True
                    break
            if nearby_high:
                continue

        # (c) Reject single-note arpeggio/accompaniment entering underneath a currently sustaining higher melody note
        if active_mel_st < st < active_mel_en and p < active_mel_p:
            mel_dur = max(1, active_mel_en - active_mel_st)
            progress_in_mel = (st - active_mel_st) / mel_dur
            pitch_drop = active_mel_p - p
            # Allow genuine legato melody descent: enters near end of previous note (>=68%)
            # OR modest melodic step (<=7 semitones) that extends past the previous note
            is_legato_melody_step = (
                (progress_in_mel >= 0.68 and pitch_drop <= 12)
                or (pitch_drop <= 5 and en > active_mel_en and mel_dur <= div * 2.2)
            )
            # Also don't let an ultra-long pad (>3.5 beats) block a moving melody underneath forever
            is_under_long_pad = mel_dur > div * 3.5 and progress_in_mel >= 0.35
            if not (is_legato_melody_step or is_under_long_pad):
                continue

        dur_beats = max(0.1, (en - st) / max(1, div))
        # Salience weight: longer notes define harmony & key much more than 16th passing notes
        weight = min(4.0, max(0.2, dur_beats ** 0.8))
        mel_notes.append((st, en, p, weight))
        if p >= active_mel_p or st >= active_mel_en - (div // 6):
            active_mel_st = st
            active_mel_en = en
            active_mel_p = p

    return mel_notes or [(st, en, p, 1.0) for st, en, p, _, _ in candidates]


# ── Context-Aware Accidental Snapping & 1-Octave Contour Transposition ──────


def _snap_to_white_semitone(
    tp: int,
    prev_white_tp: int | None,
    prev_raw_tp: int | None,
    next_raw_tp: int | None,
) -> int:
    """
    Map a transposed MIDI pitch `tp` to a white-key pitch while preserving:
    1. Repeated-note consistency (F# -> F# ALWAYS maps to the same white key).
    2. Physical 7-key (1-octave folded) step contour (upward/downward motion & neighbor ornaments).
    """
    if (tp % 12) in WHITE_SEMITONES:
        return tp

    # Crucial fix: if the exact same black key is repeated consecutively, keep the exact same snapped key!
    if prev_raw_tp is not None and prev_white_tp is not None and tp == prev_raw_tp:
        return prev_white_tp

    lo = tp - 1
    hi = tp + 1

    prev_k_idx = WHITE_TO_INDEX[prev_white_tp % 12] if prev_white_tp is not None else None
    next_approx_idx = None
    if next_raw_tp is not None:
        if (next_raw_tp % 12) in WHITE_TO_INDEX:
            next_approx_idx = WHITE_TO_INDEX[next_raw_tp % 12]

    def _candidate_score(cand: int) -> float:
        s = 0.0
        cand_idx = WHITE_TO_INDEX[cand % 12]

        if prev_white_tp is not None and prev_raw_tp is not None:
            raw_move = tp - prev_raw_tp
            key_move = cand_idx - prev_k_idx  # physical motion on the 7 keys!
            # Avoid collapsing a genuine pitch change onto the exact same key
            if raw_move != 0 and cand_idx == prev_k_idx:
                s -= 2.2
            # Reward matching upward/downward direction on the actual 7 keys
            if raw_move > 0 and key_move > 0:
                s += 1.1
            elif raw_move < 0 and key_move < 0:
                s += 1.1
            # Reward natural single-step diatonic motion
            if abs(key_move) == 1:
                s += 0.7

        if next_raw_tp is not None:
            raw_to_next = next_raw_tp - tp
            if raw_to_next != 0 and cand == next_raw_tp:
                # Avoid colliding prematurely with the target resolution note
                s -= 1.6
            if next_approx_idx is not None and raw_to_next != 0:
                key_to_next = next_approx_idx - cand_idx
                if (raw_to_next > 0 and key_to_next > 0) or (raw_to_next < 0 and key_to_next < 0):
                    s += 1.0

        # Scale-degree preference: F# (6) often acts as leading tone to G (7) or #4,
        # Bb (10) often acts as flat-7 / 4th of F (prefer A/B contextually), G# (8) leading to A or Ab->G
        if SEMITONE_TO_KEY[tp % 12] == SEMITONE_TO_KEY[cand % 12]:
            s += 0.15
        return s

    return lo if _candidate_score(lo) >= _candidate_score(hi) else hi


def _map_pitches_with_shift(pitches: list[int], shifts: list[int]) -> list[int]:
    """Convert raw pitches + per-note shifts into snapped white-key pitches."""
    n = len(pitches)
    out: list[int] = []
    prev_white: int | None = None
    prev_raw: int | None = None
    for i in range(n):
        tp = pitches[i] + shifts[i]
        next_raw = (pitches[i + 1] + shifts[i + 1]) if (i + 1 < n) else None
        w_tp = _snap_to_white_semitone(tp, prev_white, prev_raw, next_raw)
        out.append(w_tp)
        prev_white = w_tp
        prev_raw = tp
    return out


def _diatonic_ratio(weighted_pitches: list[tuple[int, float]], sh: int) -> float:
    total_w = sum(w for _, w in weighted_pitches)
    if total_w <= 0:
        return 1.0
    hit_w = sum(w for p, w in weighted_pitches if ((p + sh) % 12) in WHITE_SEMITONES)
    return hit_w / total_w


def _best_shift_for_7keys(
    notes_slice: list[tuple[int, int, int, float]],
    div: int,
    prefer_shift: int = 0,
) -> int:
    """
    Choose the semitone shift (-6..+5) that maximizes musical fidelity on a 1-octave 7-key flute:
    - High diatonic (white-key) fit so the melody stays in-key without harsh bent notes.
    - High 1-octave melodic contour & interval preservation (minimizing B|C octave-wrap inversions
      when two shifts have comparable diatonic accuracy, e.g. pentatonic/hexatonic/minor melodies!).
    - Natural cadence resolution on phrase endings.
    """
    if not notes_slice:
        return prefer_shift

    pitches = [p for _, _, p, _ in notes_slice]
    weights = [w for _, _, _, w in notes_slice]
    total_w = max(1e-6, sum(weights))
    n = len(notes_slice)

    # Pre-identify intra-phrase transitions (ignore transitions across long rests >= 2.0 beats)
    transitions: list[tuple[int, float]] = []
    for i in range(n - 1):
        gap_beats = (notes_slice[i + 1][0] - notes_slice[i][1]) / max(1, div)
        if gap_beats < 2.0:
            pair_w = 0.5 * (weights[i] + weights[i + 1])
            transitions.append((i, pair_w))
    trans_total_w = max(1e-6, sum(pw for _, pw in transitions))

    best_sh = prefer_shift
    best_total_score = -1e9

    for sh in range(-6, 6):
        # 1. Diatonic white-key ratio (0.0 .. 1.0)
        white_w = sum(w for p, w in zip(pitches, weights) if ((p + sh) % 12) in WHITE_SEMITONES)
        diatonic = white_w / total_w

        # 2. Simulate 7-key mapping & measure 1-octave interval / contour fidelity (0.0 .. 1.0)
        snapped = _map_pitches_with_shift(pitches, [sh] * n)
        folded_semi = [w_tp % 12 for w_tp in snapped]

        contour_acc = 0.0
        for i, pw in transitions:
            dp = pitches[i + 1] - pitches[i]
            dk = folded_semi[i + 1] - folded_semi[i]
            if dp == 0:
                if dk == 0:
                    contour_acc += 1.0 * pw
            else:
                if (dp > 0 and dk > 0) or (dp < 0 and dk < 0):
                    # Same melodic direction! Extra credit if interval size is close
                    err = abs(dp - dk)
                    if err <= 1:
                        contour_acc += 1.0 * pw
                    elif err <= 3:
                        contour_acc += 0.82 * pw
                    else:
                        contour_acc += 0.55 * pw
                elif dk == 0:
                    # Two distinct melody notes collapsed into the same key
                    contour_acc -= 0.35 * pw
                else:
                    # Melodic inversion across the 1-octave B|C wrap cliff!
                    contour_acc -= 0.45 * pw

        contour_norm = contour_acc / trans_total_w  # ranges roughly [-0.45 .. +1.0]

        # 3. Cadence / tonic resolution bonus on final & long phrase-end notes
        last_pc = (pitches[-1] + sh) % 12
        cadence_bonus = 0.018 if last_pc in (0, 9, 7, 2, 4) else 0.0
        if last_pc in (0, 9):  # C major / A minor canonical tonics
            cadence_bonus += 0.010

        # Small preference for keeping current shift or minimal pitch displacement on exact ties
        tie_bonus = (0.006 if sh == prefer_shift else 0.0) - abs(sh) * 0.0005

        # Combine: Diatonic fit dominates (1.00 weight) so we never pick an out-of-key shift,
        # while Contour fidelity (0.24 weight) decisively wins among clean/near-clean diatonic shifts
        # (e.g. choosing F/G/D-dorian placement when it eliminates 1-octave B|C wrap inversions!).
        total_score = diatonic * 1.00 + contour_norm * 0.24 + cadence_bonus + tie_bonus

        if total_score > best_total_score:
            best_total_score = total_score
            best_sh = sh

    return best_sh


def _compute_section_shifts(
    mel_notes: list[tuple[int, int, int, float]],
    keysigs: list[tuple[int, int]],
    div: int,
) -> list[int]:
    """
    Determine stable semitone shifts across the song.
    Prevents erratic 1-bar key jumps on secondary dominants / chromatic passing chords,
    while still detecting genuine key modulations (e.g. final-chorus +1/+2 key change).
    """
    n = len(mel_notes)
    if n == 0:
        return []

    ks_ticks = sorted(set([0] + [kt for kt, _ in keysigs]))
    ks_ticks.append(10**12)
    note_shifts = [0] * n
    prev_sec_shift = 0

    for i in range(len(ks_ticks) - 1):
        t0, t1 = ks_ticks[i], ks_ticks[i + 1]
        sec_indices = [idx_n for idx_n, (st, _, _, _) in enumerate(mel_notes) if t0 <= st < t1]
        if not sec_indices:
            continue

        sec_slice = [mel_notes[idx_n] for idx_n in sec_indices]
        base_shift = _best_shift_for_7keys(sec_slice, div=div, prefer_shift=prev_sec_shift)
        prev_sec_shift = base_shift

        # Only check for an unmarked mid-section modulation if the section is long (>= 64 notes)
        if len(sec_indices) < 64:
            for idx_n in sec_indices:
                note_shifts[idx_n] = base_shift
            continue

        # Group into substantial musical blocks (>= 28 notes, split on clear phrase rests >= 1.0 beat)
        blocks: list[list[int]] = [[]]
        for idx_n in sec_indices:
            if blocks[-1]:
                prev_idx = blocks[-1][-1]
                gap_beats = (mel_notes[idx_n][0] - mel_notes[prev_idx][1]) / max(1, div)
                if len(blocks[-1]) >= 28 and gap_beats >= 1.0:
                    blocks.append([])
            blocks[-1].append(idx_n)
        # Merge trailing short block into previous block so tail never triggers a false jump
        if len(blocks) >= 2 and len(blocks[-1]) < 20:
            blocks[-2].extend(blocks.pop())

        cur_shift = base_shift
        for b_i, blk in enumerate(blocks):
            blk_wp = [(mel_notes[idx_n][2], mel_notes[idx_n][3]) for idx_n in blk]
            cur_dia = _diatonic_ratio(blk_wp, cur_shift)
            # Only consider modulating if the current key genuinely breaks down (< 78% diatonic)
            if cur_dia < 0.78 and len(blk) >= 24:
                blk_slice = [mel_notes[idx_n] for idx_n in blk]
                cand_shift = _best_shift_for_7keys(blk_slice, div=div, prefer_shift=cur_shift)
                cand_dia = _diatonic_ratio(blk_wp, cand_shift)
                # Require strong, unambiguous diatonic improvement (>= +16% AND >= 90% diatonic)
                if cand_shift != cur_shift and cand_dia >= 0.90 and (cand_dia - cur_dia) >= 0.16:
                    # If there's a next block, confirm the modulation persists (not a brief bridge!)
                    if b_i + 1 < len(blocks):
                        nxt_wp = [(mel_notes[idx_n][2], mel_notes[idx_n][3]) for idx_n in blocks[b_i + 1]]
                        if _diatonic_ratio(nxt_wp, cand_shift) >= _diatonic_ratio(nxt_wp, cur_shift):
                            cur_shift = cand_shift
                    else:
                        cur_shift = cand_shift

            for idx_n in blk:
                note_shifts[idx_n] = cur_shift

    return note_shifts


# ── Public MIDI Parser API ──────────────────────────────────────────────────


def parse_midi_detailed(
    path: str,
    track_index: int | None = None,
    melody_only: bool = True,
    transpose_override: int | None = None,
    preserve_song_timing: bool = False,
) -> tuple[list[tuple[float, str, float]], int]:
    """
    Parse a MIDI file and return `(events, primary_semitone_shift)` where `events` is
    `[(time_seconds, key_letter, duration_seconds), ...]` and `primary_semitone_shift`
    is the main transposition applied (useful for displaying `Auto (+5)` in the UI).
    """
    parsed = _read_raw_midi(path)
    div = parsed["div"]
    v_tracks = parsed["tracks"]
    if not v_tracks:
        return [], 0

    tick_to_sec = _make_tick_to_sec(div, parsed["tempos"])

    all_min = min(tr["events"][0][0] for tr in v_tracks)
    all_max = max(max(en for _, en, _, _ in tr["events"]) for tr in v_tracks)
    song_span = max(1, all_max - all_min)

    if track_index == -1:
        # Special "All Tracks Skyline" mode: merge all non-bass melodic tracks!
        merged_evs: list[tuple[int, int, int, int]] = []
        for tr in v_tracks:
            prog = tr["program"]
            if prog is not None and (32 <= prog <= 39 or 112 <= prog <= 127):
                continue
            avg_p = sum(p for _, _, p, _ in tr["events"]) / len(tr["events"])
            if avg_p < 50 and len(v_tracks) > 1:
                continue
            merged_evs.extend(tr["events"])
        if not merged_evs:
            merged_evs = [ev for tr in v_tracks for ev in tr["events"]]
        raw_events = sorted(merged_evs, key=lambda x: (x[0], -x[2]))
    else:
        if track_index is None:
            track_index = max(
                range(len(v_tracks)),
                key=lambda i: _score_melody_track(v_tracks[i], song_span, div),
            )
        elif not (0 <= track_index < len(v_tracks)):
            track_index = 0
        raw_events = v_tracks[track_index]["events"]

    mel_notes = _extract_melody_events(raw_events, tick_to_sec=tick_to_sec, div=div, melody_only=melody_only)
    if not mel_notes:
        return [], 0

    if transpose_override is not None:
        primary_shift = int(transpose_override)
        note_shifts = [primary_shift] * len(mel_notes)
    elif preserve_song_timing:
        # Shared song-wide key shift across all tracks so multi-player duets stay in exact harmony!
        lead_idx = max(
            range(len(v_tracks)),
            key=lambda i: _score_melody_track(v_tracks[i], song_span, div),
        )
        lead_mel = _extract_melody_events(
            v_tracks[lead_idx]["events"],
            tick_to_sec=tick_to_sec,
            div=div,
            melody_only=True,
        )
        ks_ticks = sorted(set([0] + [kt for kt, _ in parsed["keysigs"]]))
        ks_ticks.append(10**12)
        note_shifts = [0] * len(mel_notes)
        prev_sh = 0
        for i in range(len(ks_ticks) - 1):
            t0, t1 = ks_ticks[i], ks_ticks[i + 1]
            sec_indices = [idx_n for idx_n, (st, _, _, _) in enumerate(mel_notes) if t0 <= st < t1]
            if not sec_indices:
                continue
            ref_slice = [m for m in lead_mel if t0 <= m[0] < t1] or [mel_notes[idx_n] for idx_n in sec_indices]
            shared_sh = _best_shift_for_7keys(ref_slice, div=div, prefer_shift=prev_sh)
            prev_sh = shared_sh
            for idx_n in sec_indices:
                note_shifts[idx_n] = shared_sh
        primary_shift = note_shifts[0] if note_shifts else 0
    else:
        note_shifts = _compute_section_shifts(mel_notes, parsed["keysigs"], div=div)
        # Dominant shift across the song
        shift_weights: dict[int, float] = defaultdict(float)
        for (_, _, _, w), sh in zip(mel_notes, note_shifts):
            shift_weights[sh] += w
        primary_shift = max(shift_weights, key=shift_weights.get) if shift_weights else 0

    if preserve_song_timing:
        all_start_ticks = [tr["events"][0][0] for tr in v_tracks if tr["events"]]
        first_sec = tick_to_sec(min(all_start_ticks)) if all_start_ticks else tick_to_sec(mel_notes[0][0])
    else:
        first_sec = tick_to_sec(mel_notes[0][0])

    raw_pitches = [p for _, _, p, _ in mel_notes]
    snapped_white = _map_pitches_with_shift(raw_pitches, note_shifts)

    result: list[tuple[float, str, float]] = []
    for i, (st, en, _, _) in enumerate(mel_notes):
        key = SEMITONE_TO_KEY[snapped_white[i] % 12]
        start_sec = max(0.0, tick_to_sec(st) - first_sec)
        dur_sec = max(0.05, tick_to_sec(en) - tick_to_sec(st))
        result.append((start_sec, key, dur_sec))

    return result, primary_shift


def parse_midi(
    path: str,
    track_index: int | None = None,
    melody_only: bool = True,
    transpose_override: int | None = None,
    preserve_song_timing: bool = False,
) -> list[tuple[float, str, float]]:
    """Parse a MIDI file into `(time_seconds, key_letter, duration_seconds)` events."""
    events, _ = parse_midi_detailed(
        path,
        track_index=track_index,
        melody_only=melody_only,
        transpose_override=transpose_override,
        preserve_song_timing=preserve_song_timing,
    )
    return events


# ── Expressive Performance Shaping ──────────────────────────────────────────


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
    - humanize=True: adds subtle micro-timing without dragging or distorting the song's groove.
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

    # Filter ultra-tight duplicates (< 40ms) caused by ornament/octave collapse
    cleaned: list[tuple[float, str, float]] = [raw[0]]
    for t, k, d in raw[1:]:
        prev_t, prev_k, prev_d = cleaned[-1]
        if (t - prev_t) < 0.040:
            if k == prev_k:
                cleaned[-1] = (prev_t, prev_k, max(prev_d, (t - prev_t) + d))
                continue
            # If two different notes collided within <28ms, keep the longer/main note
            if (t - prev_t) < 0.028:
                if d > prev_d * 1.25:
                    cleaned[-1] = (prev_t, k, d)
                continue
        cleaned.append((t, k, d))

    n = len(cleaned)
    starts = [x[0] for x in cleaned]
    keys = [x[1] for x in cleaned]
    durs = [x[2] for x in cleaned]

    if humanize:
        # Tight, groove-preserving humanize: subtle micro-timing (±5ms) + gentle breathing ONLY at real long rests
        phrase_breaks: set[int] = set()
        for i in range(n - 1):
            rest_gap = starts[i + 1] - (starts[i] + durs[i])
            if rest_gap >= 0.55:
                phrase_breaks.add(i)

        adj_starts: list[float] = []
        breath_offset = 0.0
        drift = 0.0
        for i in range(n):
            ioi_prev = (starts[i] - starts[i - 1]) if i > 0 else 0.3
            drift = 0.5 * drift + rng.gauss(0.0, 0.0022)
            drift = max(-0.005, min(0.005, drift))

            jitter_scale = min(1.0, max(0.25, ioi_prev / 0.20))
            jitter = max(-0.006, min(0.006, rng.gauss(0.0, 0.0028) * jitter_scale))

            if (i - 1) in phrase_breaks and i > 0:
                # Very gentle breath after a real rest, slowly relaxing back so tempo stays true
                breath_offset = min(0.035, breath_offset + rng.uniform(0.004, 0.010))
            else:
                breath_offset *= 0.94

            t_new = max(0.0, starts[i] + breath_offset + drift + jitter)
            if adj_starts and t_new < adj_starts[-1] + 0.035:
                t_new = adj_starts[-1] + 0.035
            adj_starts.append(t_new)

        shift_back = adj_starts[0] - starts[0]
        starts = [max(0.0, t - shift_back) for t in adj_starts]

    # Compute safe hold duration for each note
    shaped: list[tuple[float, str, float]] = []
    for i in range(n):
        t = starts[i]
        k = keys[i]
        d = min(durs[i], 3.2)

        if not sustain:
            hold = rng.uniform(0.032, 0.045) if humanize else 0.035
        else:
            if humanize:
                d = d * rng.uniform(0.96, 1.03)

            if i + 1 < n:
                gap_next = starts[i + 1] - t
                if keys[i + 1] == k:
                    re_gap = min(0.055, max(0.026, gap_next * 0.20))
                    max_hold = max(0.030, gap_next - re_gap)
                else:
                    max_hold = max(0.030, gap_next - 0.014)
                hold = min(d, max_hold)
            else:
                hold = min(max(d, 0.16), 2.5)

            hold = max(0.030, hold)

        shaped.append((t, k, hold))

    return shaped


def parse_text_tab(path: str, step_seconds: float = 0.28) -> list[tuple[float, str, float]]:
    """
    Parse a .txt or .md tab file containing keys A S D F J K L and pauses (—, -).
    """
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()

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
