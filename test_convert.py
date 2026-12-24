"""Run with: pip install pytest && pytest"""
import subprocess
import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import pytest
from music21 import midi

import convert as converter
from convert import convert_file, find_jobs

SCRIPT = Path(__file__).with_name("convert.py")
PIANO, VIOLIN, VIOLA = 1, 41, 42  # counted from 1, as in MusicXML


def note(pitch="C4", length=1, extra="", start=""):
    step, octave = pitch[0], pitch[-1]
    alter = {"#": 1, "b": -1, "+": 0.5, "-": -0.5}.get(pitch[1], 0)
    return (f"<note>{start}<pitch><step>{step}</step><alter>{alter}</alter><octave>{octave}</octave></pitch>"
            + (f"<duration>{length}</duration>" if length else "") + extra + "</note>")


def drum(instrument):
    return ("<note><unpitched><display-step>F</display-step><display-octave>4</display-octave></unpitched>"
            f'<duration>1</duration><instrument id="{instrument}"/></note>')


def bpm(number):
    return ("<direction><direction-type><metronome><beat-unit>quarter</beat-unit>"
            f"<per-minute>{number}</per-minute></metronome></direction-type></direction>")


def words(text):
    return f"<direction><direction-type><words>{text}</words></direction-type></direction>"


def barline(side, content):
    return f'<barline location="{side}">{content}</barline>'


BAR = note() * 4
START = barline("left", '<repeat direction="forward"/>')
END = barline("right", '<repeat direction="backward"/>')



def ending(numbers, repeat=""):
    return (barline("left", f'<ending number="{numbers}" type="start"/>')
            + barline("right", f'<ending number="{numbers}" type="stop"/>{repeat}'))


ENDING_1 = ending("1", '<repeat direction="backward"/>')
ENDING_1_AND_2 = ending("1, 2", '<repeat direction="backward"/>')
ENDING_3 = ending("3")


def part(*measures, attributes=""):
    first = ("<attributes><divisions>1</divisions><time><beats>4</beats><beat-type>4</beat-type></time>"
             f"{attributes}</attributes>")
    return "".join(f'<measure number="{i}">{first if i == 1 else ""}{m}</measure>'
                   for i, m in enumerate(measures, 1))


def sound(name, kind, number):
    return (f'<score-instrument id="{name}"><instrument-name>x</instrument-name></score-instrument>',
            f'<midi-instrument id="{name}"><{kind}>{number}</{kind}></midi-instrument>')


def write_score(path, *parts, sounds=None):
    header = ""
    for i in range(len(parts)):
        first, second = zip(*sounds[i]) if sounds else ((), ())
        header += (f'<score-part id="P{i}"><part-name>Part {i}</part-name>'
                   + "".join(first) + "".join(second) + "</score-part>")
    path.write_text(f'<score-partwise version="3.1"><part-list>{header}</part-list>'
                    + "".join(f'<part id="P{i}">{p}</part>' for i, p in enumerate(parts)) + "</score-partwise>")


class Track:
    """The notes of a MIDI track as (start, pitch, length) in quarter notes, and its other events."""
    def __init__(self, track, resolution):
        self.notes, self.channels, self.velocities, self.tempos = [], set(), set(), []
        now, playing = 0, {}
        for event in track.events:
            if event.type == "DeltaTime":
                now += event.time / resolution
            elif event.isNoteOn():
                playing.setdefault((event.channel, event.pitch), []).append(now)
                self.channels.add(event.channel)
                self.velocities.add(event.velocity)
            elif event.isNoteOff():
                start = playing[event.channel, event.pitch].pop(0)
                self.notes.append((round(start, 3), event.pitch, round(now - start, 3)))
            elif event.type == midi.MetaEvents.SET_TEMPO:
                self.tempos.append((now, round(60_000_000 / int.from_bytes(event.data, "big"))))
        assert not any(playing.values()), "a note never stops"
        self.notes.sort()
        self.pitches = [pitch for _, pitch, _ in self.notes]
        self.end = now


def convert(tmp_path, *parts, sounds=None, problem=None, **options):
    """Convert the parts. Returns the tempo track, then the other tracks."""
    write_score(tmp_path / "in.musicxml", *parts, sounds=sounds)
    problems = convert_file(tmp_path / "in.musicxml", tmp_path / "out.mid", **options)
    assert len(problems) == (1 if problem else 0)
    assert not problem or problem in problems[0]
    result = midi.MidiFile()
    result.open(tmp_path / "out.mid")
    result.read()
    result.close()
    return [Track(track, result.ticksPerQuarterNote) for track in result.tracks]


def test_tempo_applies_to_every_part(tmp_path):
    # A tempo is usually written in the first part only.
    tempo, *tracks = convert(tmp_path, part(bpm(60) + BAR), part(BAR))
    assert tempo.tempos == [(0, 60)]
    assert not tracks[0].tempos and not tracks[1].tempos


def test_repeat_goes_back_to_the_earlier_tempo(tmp_path):
    tempo, _ = convert(tmp_path, part(bpm(60) + BAR, START + BAR, bpm(90) + BAR + END))
    assert tempo.tempos == [(0, 60), (8, 90), (12, 60), (16, 90)]


def test_transposing_instrument_sounds_at_concert_pitch(tmp_path):
    b_flat = "<transpose><diatonic>-1</diatonic><chromatic>-2</chromatic></transpose>"
    _, clarinet, piano = convert(tmp_path, part(BAR, attributes=b_flat), part(BAR))
    assert clarinet.pitches == [58] * 4
    assert piano.pitches == [60] * 4


def test_printed_tempo_that_differs_from_the_sound(tmp_path):
    mark = bpm("ca. 76").replace("</direction>", '<sound tempo="80"/></direction>')
    tempo, _ = convert(tmp_path, part(mark + BAR))
    assert tempo.tempos == [(0, 80)]


def test_whole_measure_rest_in_a_pickup(tmp_path):
    rest = '<note><rest measure="yes"/><duration>1</duration></note>'
    _, first, second = convert(tmp_path, part(note(), BAR), part(rest, BAR))
    assert first.notes[1] == second.notes[0] == (1, 60, 1)


def test_dynamics_apply_to_both_hands(tmp_path):
    def staff(number):
        return note("C4", 4, f"<voice>{number}</voice><staff>{number}</staff>")

    soft = "<direction><direction-type><dynamics><pp/></dynamics></direction-type><staff>1</staff></direction>"
    hands = soft + staff(1) + "<backup><duration>4</duration></backup>" + staff(2)
    _, right, left = convert(tmp_path, part(hands, attributes="<staves>2</staves>"))
    assert right.velocities == left.velocities != {90}


def test_drum_kit(tmp_path):
    kit = [sound("kick", "midi-unpitched", 37), sound("snare", "midi-unpitched", 39)]
    _, drums, piano = convert(tmp_path, part((drum("kick") + drum("snare")) * 2), part(BAR),
                              sounds=[kit, [sound("piano", "midi-program", PIANO)]])
    assert drums.pitches == [36, 38, 36, 38]
    assert drums.channels == {10}
    assert piano.channels == {1}


def test_more_parts_than_channels(tmp_path):
    violins = [[sound(f"v{i}", "midi-program", VIOLIN)] for i in range(19)]
    _, *tracks = convert(tmp_path, *[part(BAR)] * 20, sounds=violins + [[sound("a", "midi-program", VIOLA)]])
    channels = [track.channels for track in tracks]
    assert channels[-1] not in channels[:-1]  # the viola isn't played by a violin
    assert {10} not in channels
    assert len({c for used in channels for c in used}) == 15


def test_microtones(tmp_path):
    parts = [part(note("C+4") + note("C-4") + note() * 2) for _ in range(16)]
    _, *tracks = convert(tmp_path, *parts)
    assert [len(track.notes) for track in tracks] == [4] * 16
    _, track = convert(tmp_path, parts[0])
    assert len(track.channels) == 3  # one for each pitch bend


def test_grace_notes(tmp_path):
    grace = note("D4", 0, start="<grace/>")
    _, track = convert(tmp_path, part(note() + grace * 2 + note("E4") + note("F4", 2)))
    assert track.notes == [(0, 60, 1), (0.75, 62, 0.125), (0.875, 62, 0.125), (1, 64, 1), (2, 65, 2)]


def test_chord_symbols_are_not_played(tmp_path):
    symbol = "<harmony><root><root-step>C</root-step></root><kind>major</kind></harmony>"
    _, track = convert(tmp_path, part(symbol + BAR))
    assert track.pitches == [60] * 4


def test_voices_tied_at_the_same_time(tmp_path):
    def tied(pitch, voice, kind):
        return note(pitch, 4, f'<tie type="{kind}"/><voice>{voice}</voice>')

    back = "<backup><duration>4</duration></backup>"
    measures = [tied("G4", 1, kind) + back + tied("C4", 2, kind) for kind in ("start", "stop")]
    _, track = convert(tmp_path, part(*measures))
    assert track.notes == [(0, 60, 8), (0, 67, 8)]


def test_partly_tied_chord(tmp_path):
    def chord(kind, other):
        return note("C4", 4, f'<tie type="{kind}"/>') + note(other, 4, start="<chord/>")

    _, track = convert(tmp_path, part(chord("start", "E4"), chord("stop", "F4")))
    assert track.notes == [(0, 60, 8), (0, 64, 4), (4, 65, 4)]


def test_parts_stay_together_after_a_short_measure(tmp_path):
    _, first, second = convert(tmp_path, part(note() * 3, BAR), part(BAR, BAR))
    assert first.notes[3] == second.notes[4] == (4, 60, 1)


def test_voice_with_too_many_notes_does_not_delay_the_rest(tmp_path):
    back = "<backup><duration>4</duration></backup>"
    voices = note("C4", 4, "<voice>1</voice>") + back + note("E4", 6, "<voice>2</voice>")
    _, first, second = convert(tmp_path, part(voices, BAR), part(BAR, BAR), problem="time signature in measure 1,")
    assert first.notes[2] == second.notes[4] == (4, 60, 1)


def test_stepping_back_too_far(tmp_path):
    steps = "<backup><duration>100</duration></backup><forward><duration>50</duration></forward>"
    steps += "<forward><duration>47</duration></forward>"
    _, track = convert(tmp_path, part(BAR + steps + note("E4")))
    assert track.notes[1:3] == [(1, 60, 1), (1, 64, 1)]


def test_cadenza_is_played_in_full(tmp_path):
    rest = "<note><rest/><duration>7</duration></note>"
    _, right, left = convert(tmp_path, part(note() * 7, BAR), part(rest, BAR), problem="measure 1 longer than")
    assert right.notes[7] == left.notes[0] == (7, 60, 1)


def test_closing_rest_is_kept(tmp_path):
    _, track = convert(tmp_path, part(note() + "<note><rest/><duration>3</duration></note>"))
    assert track.end == 4


def test_repeats(tmp_path):
    music = part(BAR + END, note("E4") * 4)
    _, track = convert(tmp_path, music)
    assert track.pitches == [60] * 8 + [64] * 4
    _, track = convert(tmp_path, music, repeats=False)
    assert track.pitches == [60] * 4 + [64] * 4


def test_first_and_second_endings(tmp_path):
    first = barline("left", '<ending number="1" type="start"/>') + note("D4", 4)
    first += barline("right", '<ending number="1" type="stop"/><repeat direction="backward"/>')
    second = barline("left", '<ending number="2" type="start"/>') + note("E4", 4)
    second += barline("right", '<ending number="2" type="stop"/>')
    _, top, bottom = convert(tmp_path, part(note("C4", 4), first, second),
                             part(note("C3", 4), note("D3", 4), note("E3", 4)))
    assert top.pitches == [60, 62, 60, 64]
    assert bottom.pitches == [48, 50, 48, 52]


@pytest.mark.parametrize("da_capo", ["D.C. al Fine", "D.C.\nal Fine"])
def test_da_capo_written_in_the_top_part_only(tmp_path, da_capo):
    _, top, bottom = convert(
        tmp_path, part(note("C4", 4) + words("Fine"), note("D4", 4) + words(da_capo)),
        part(note("C3", 4), note("D3", 4)))
    assert top.pitches == [60, 62, 60]
    assert bottom.pitches == [48, 50, 48]


def test_many_repeats_are_fast(tmp_path):
    # music21's own way of following repeats takes hours for this
    _, track = convert(tmp_path, part(*[START + BAR + END] * 300))
    assert len(track.notes) == 2400


@pytest.mark.parametrize("measures, order", [
    ([START, END, "", END], [0, 1, 0, 1, 2, 3, 2, 3]),  # the second repeat goes back to the first
    ([START, words("To Coda"), words("D.C. al Coda"), words("Coda")], [0, 1, 2, 0, 1, 3]),
    (["", "<sound segno='a'/>", "<sound tocoda='b'/>", "<sound dalsegno='a'/>", "<sound coda='b'/>"],
     [0, 1, 2, 3, 1, 2, 4]),
    (["", ENDING_1, "", START, END], [0, 1, 0, 2, 3, 4, 3, 4]),  # there is no second ending
    ([START, ENDING_1_AND_2, ENDING_3, ""], [0, 1, 0, 1, 0, 2, 3]),
    ([START, START, END, END], [0, 1, 2, 1, 2, 3, 0, 1, 2, 1, 2, 3]),
])
def test_playing_order(tmp_path, measures, order):
    write_score(tmp_path / "in.xml", part(*measures))
    assert converter.playing_order(converter.read_marks(ElementTree.parse(tmp_path / "in.xml"))) == order


def test_a_file_that_hangs_is_given_up(tmp_path, monkeypatch):
    def hang(*_):
        while True:
            pass

    monkeypatch.setattr(converter, "convert_file", hang)
    converter.set_up_worker()
    with pytest.raises(TimeoutError):
        converter.convert_in_time(0.005)


def test_bad_repeats_play_straight_through(tmp_path):
    # The first ending has no repeat sign, so the second would never be played
    _, track = convert(tmp_path, part(BAR, ending("1") + BAR, ending("2") + BAR),
                       problem="repeats could not be followed")
    assert track.pitches == [60] * 12


def test_da_capo_stays_in_its_movement(tmp_path):
    measures = ["", "", "", words("Fine"), words("D.C."), ""]
    write_score(tmp_path / "in.xml", part(*measures))
    text = (tmp_path / "in.xml").read_text()
    for old, new in ((3, 1), (4, 2), (5, 3), (6, 1)):  # a second movement, then a third
        text = text.replace(f'<measure number="{old}">', f'<measure number="{new}" >')
    marks = converter.read_marks(ElementTree.fromstring(text))
    assert converter.playing_order(marks) == [0, 1, 2, 3, 4, 2, 3, 5]


def test_unreadable_mark_is_skipped(tmp_path):
    broken = "<direction><direction-type><metronome><beat-unit/></metronome></direction-type></direction>"
    _, track = convert(tmp_path, part(broken + BAR))
    assert track.pitches == [60] * 4


def test_merge(tmp_path):
    _, track = convert(tmp_path, part(BAR), part(note("E4") * 4), merge=True)
    assert track.pitches == [60, 64] * 4


def test_compressed_file_with_the_wrong_extension(tmp_path):
    write_score(tmp_path / "score.xml", part(BAR))
    with zipfile.ZipFile(tmp_path / "SONG.MXL", "w") as archive:
        archive.writestr("__MACOSX/._score.xml", b"junk")
        archive.write(tmp_path / "score.xml", "score.xml")
        archive.writestr("META-INF/container.xml",
                         '<container><rootfiles><rootfile full-path="score.xml"/></rootfiles></container>')
    convert_file(tmp_path / "SONG.MXL", tmp_path / "out.mid")


def test_find_jobs(tmp_path):
    source = tmp_path / "scores"
    (source / "sub").mkdir(parents=True)
    for name in ("a.xml", "a.mxl", "b.1.musicxml", "._b.1.musicxml", "notes.txt", "sub/A.XML"):
        (source / name).touch()
    out = tmp_path / "scores_midi"
    assert {t.relative_to(out).as_posix() for _, t in find_jobs(source, out)} == {
        "a.xml.mid", "a.mxl.mid", "b.1.mid", "sub/A.mid"}


def test_command_line(tmp_path):
    def run(*args):
        return subprocess.run([sys.executable, SCRIPT, *args], cwd=tmp_path, capture_output=True).returncode

    assert run("missing", "out") == 2
    (tmp_path / "in").mkdir()
    write_score(tmp_path / "in" / "good.xml", part(BAR))
    write_score(tmp_path / "in" / "done.xml", part(BAR))
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "done.mid").write_text("keep me")
    assert run("in", "out", "--skip-existing") == 0
    assert (tmp_path / "out" / "good.mid").exists()
    assert (tmp_path / "out" / "done.mid").read_text() == "keep me"
    (tmp_path / "in" / "broken.xml").write_text("<score")
    assert run("in", "out") == 1
