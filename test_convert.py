"""Run with: pip install pytest && pytest"""
import subprocess
import sys
from pathlib import Path

import pytest
from music21 import midi

from convert import convert_file, find_jobs

SCRIPT = Path(__file__).with_name("convert.py")
DRUMS = ('<note><unpitched><display-step>F</display-step><display-octave>4</display-octave></unpitched>'
         '<duration>1</duration></note>') * 4


def notes(step="C", alter=0):
    return (f"<note><pitch><step>{step}</step><alter>{alter}</alter><octave>4</octave></pitch>"
            "<duration>1</duration></note>") * 4


def part(*measures, attributes=""):
    first = f"<attributes><divisions>1</divisions><time><beats>4</beats><beat-type>4</beat-type></time>{attributes}</attributes>"
    return "".join(f'<measure number="{i}">{first if i == 1 else ""}{m}</measure>'
                   for i, m in enumerate(measures, 1))


def convert(tmp_path, *parts, programs=None, **options):
    """Write the parts to a MusicXML file, convert it, and return (tracks, warning)."""
    def header(i):
        midi_instrument = (f'<score-instrument id="I{i}"><instrument-name>x</instrument-name></score-instrument>'
                           f'<midi-instrument id="I{i}"><midi-channel>1</midi-channel>'
                           f"<midi-program>{programs[i]}</midi-program></midi-instrument>") if programs else ""
        return f'<score-part id="P{i}"><part-name>Part {i}</part-name>{midi_instrument}</score-part>'

    source = tmp_path / "in.musicxml"
    source.write_text(
        '<score-partwise version="3.1"><part-list>' + "".join(map(header, range(len(parts)))) + "</part-list>"
        + "".join(f'<part id="P{i}">{p}</part>' for i, p in enumerate(parts)) + "</score-partwise>")
    warning = convert_file(source, tmp_path / "out.mid", **options)
    result = midi.MidiFile()
    result.open(tmp_path / "out.mid")
    result.read()
    result.close()
    return result.tracks, warning


def pitches(track):
    return [e.pitch for e in track.events if e.isNoteOn()]


def channels(track):
    return {e.channel for e in track.events if e.isNoteOn()}


def test_tempo_applies_to_every_part(tmp_path):
    # A tempo is usually written in the first part only.
    tempo = '<direction><direction-type><metronome><beat-unit>quarter</beat-unit><per-minute>60</per-minute></metronome></direction-type></direction>'
    tracks, _ = convert(tmp_path, part(tempo + notes()), part(notes()))
    tempos = [e.data for t in tracks for e in t.events if e.type == midi.MetaEvents.SET_TEMPO]
    assert tempos == [(1_000_000).to_bytes(3, "big")]
    assert len(tracks) == 3


def test_transposing_instrument_sounds_at_concert_pitch(tmp_path):
    b_flat = "<transpose><diatonic>-1</diatonic><chromatic>-2</chromatic></transpose>"
    tracks, _ = convert(tmp_path, part(notes(), attributes=b_flat), part(notes()))
    assert [pitches(t) for t in tracks[1:]] == [[58] * 4, [60] * 4]


def test_only_drums_use_the_drum_channel(tmp_path):
    tracks, _ = convert(tmp_path, part(DRUMS), part(notes()), part(notes()))
    assert [channels(t) for t in tracks[1:]] == [{10}, {1}, {2}]


def test_more_parts_than_channels(tmp_path):
    programs = [41 + i % 12 for i in range(20)]  # violin, viola, ...
    tracks, _ = convert(tmp_path, *[part(notes())] * 20, programs=programs)
    used = [channels(t) for t in tracks[1:]]
    assert used[0] == used[12] and used[0] != used[1]
    assert {10} not in used


def test_microtones_in_a_large_score(tmp_path):
    parts = [part(notes(alter=0.5 if i % 2 else -0.5)) for i in range(16)]
    tracks, _ = convert(tmp_path, *parts, programs=range(1, 17))
    assert [len(pitches(t)) for t in tracks] == [0] + [4] * 16


def test_repeats(tmp_path):
    end = '<barline location="right"><repeat direction="backward"/></barline>'
    tracks, warning = convert(tmp_path, part(notes() + end, notes("E")))
    assert pitches(tracks[1]) == [60] * 8 + [64] * 4
    assert warning is None


def test_bad_repeats_play_straight_through(tmp_path):
    start = '<barline location="left"><repeat direction="forward"/></barline>'
    tracks, warning = convert(tmp_path, part(start + notes(), start + notes("E")))
    assert pitches(tracks[1]) == [60] * 4 + [64] * 4
    assert "repeats" in warning


def test_merge(tmp_path):
    tracks, _ = convert(tmp_path, part(notes()), part(notes("E")), merge=True)
    assert len(tracks) == 2
    assert pitches(tracks[1]) == [60, 64] * 4


def test_find_jobs(tmp_path):
    source = tmp_path / "scores"
    (source / "sub").mkdir(parents=True)
    for name in ("a.xml", "a.mxl", "b.1.musicxml", "._b.1.musicxml", "notes.txt", "sub/A.XML"):
        (source / name).touch()
    out = tmp_path / "scores_midi"
    assert {t.relative_to(out).as_posix() for _, t in find_jobs(source, out)} == {
        "a.xml.mid", "a.mxl.mid", "b.1.mid", "sub/A.mid"}


@pytest.mark.parametrize("args, code", [(["missing", "out"], 2), (["in", "out"], 1)])
def test_exit_code(tmp_path, args, code):
    (tmp_path / "in").mkdir()
    (tmp_path / "in" / "broken.xml").write_text("<score")
    assert subprocess.run([sys.executable, SCRIPT, *args], cwd=tmp_path, capture_output=True).returncode == code
