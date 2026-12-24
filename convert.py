"""Convert MusicXML files (.musicxml, .xml, .mxl) to MIDI.

music21 reads the scores. The MIDI is written here, because music21's own MIDI export leaves grace
notes sounding forever, loses some tied notes and plays a drum kit as a single drum.
"""
import _thread
import argparse
import contextlib
import io
import os
import re
import signal
import sys
import threading
import warnings
import zipfile
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree

from music21 import dynamics, key, meter, note, stream, tempo, volume
from music21.common import opFrac
from music21.musicxml import xmlToM21

EXTENSIONS = {".musicxml", ".xml", ".mxl"}
TICKS_PER_QUARTER = 480
GRACE_LENGTH = 1 / 8  # in quarter notes
DRUM_CHANNEL = 9  # known as channel 10, because people count them from 1
SIGN_WORDS = {
    "dacapo": r"\bd\. ?c\b|\bdc\b|\bda capo\b",
    "dalsegno": r"\bd\. ?s\b|\bds\b|\bdal segno\b",
    "alcoda": r"\bal? coda\b",
    "tocoda": r"\bto coda\b",
    "coda": r"^coda\b",
    "fine": r"^fine\b",
}
MELODIC_CHANNELS = [c for c in range(16) if c != DRUM_CHANNEL]


class MeasureParser(xmlToM21.MeasureParser):
    """Remember which of a part's instruments plays each note. music21 only reads the first one."""
    def xmlToSimpleNote(self, mxNote, *args, **kwargs):
        result = super().xmlToSimpleNote(mxNote, *args, **kwargs)
        sounds = self.parent.mxScorePart.findall("midi-instrument")
        used = mxNote.find("instrument")
        if used is not None:
            sounds = [sound for sound in sounds if sound.get("id") == used.get("id")]
        result.sound = sounds[0] if sounds else None
        return result

    def xmlToRest(self, mxRest):
        """Keep the length in the file. music21 makes a whole-measure rest fill the time signature,
        even in a pickup measure."""
        result = super().xmlToRest(mxRest)
        if length := mxRest.findtext("duration"):
            result.written_length = opFrac(float(length) / self.divisions)
        return result

    # Some files step back to before the measure and then forward again. music21 stops at the start
    # when stepping back, so without this it would end up too far forward.
    before_start = 0

    def xmlBackup(self, mxBackup):
        length = float(mxBackup.findtext("duration") or 0)
        self.before_start += max(length - self.offsetMeasureNote * self.divisions, 0)
        super().xmlBackup(mxBackup)

    def xmlForward(self, mxForward):
        length = float(mxForward.findtext("duration") or 0)
        ignored = min(length, self.before_start)
        self.before_start -= ignored
        if length > ignored:
            mxForward.find("duration").text = str(length - ignored)
            super().xmlForward(mxForward)

    def xmlHarmony(self, mxHarmony):
        """Skip chord symbols. They are for the player to improvise on."""

    # A mark that music21 can't read shouldn't cost the whole score.
    def xmlDirection(self, mxDirection):
        # <sound tempo> is what should be heard, but music21 prefers the printed mark, and finds no
        # tempo at all if that is something like "ca. 76".
        if mxDirection.find("sound[@tempo]") is not None:
            for printed in mxDirection.findall("direction-type"):
                if printed.find("metronome") is not None:
                    mxDirection.remove(printed)
        with contextlib.suppress(Exception):
            super().xmlDirection(mxDirection)

    def xmlNotations(self, *args, **kwargs):
        with contextlib.suppress(Exception):
            super().xmlNotations(*args, **kwargs)

    def xmlNotehead(self, *args, **kwargs):
        with contextlib.suppress(Exception):
            super().xmlNotehead(*args, **kwargs)


xmlToM21.MeasureParser = MeasureParser


@dataclass
class Note:
    start: float  # in quarter notes, like end
    end: float
    pitch: int
    velocity: int
    sound: tuple  # (is it a drum, program, pitch bend)
    lyric: str


def find_jobs(source, output_dir):
    """Pair each MusicXML file in source (a file or a directory) with its MIDI path."""
    if source.is_file():
        return [(source, output_dir / f"{source.stem}.mid")]

    # Names starting with "." include the "._song.xml" files macOS leaves on shared drives.
    files = sorted(
        path for path in source.rglob("*")
        if path.suffix.lower() in EXTENSIONS and not path.name.startswith(".") and path.is_file()
    )
    # song.xml and song.mxl would both become song.mid, so those keep their extension.
    # Compared in lower case because macOS and Windows ignore case in file names.
    def key(path):
        return str(path.with_suffix("")).lower()

    counts = Counter(key(path) for path in files)
    jobs = []
    for path in files:
        name = path.name if counts[key(path)] > 1 else path.stem
        jobs.append((path, output_dir / path.relative_to(source).parent / f"{name}.mid"))
    return jobs


def read_score(source):
    """Return the music21 score and its XML."""
    data = source.read_bytes()
    if zipfile.is_zipfile(io.BytesIO(data)):  # .mxl, whatever the file is called
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = archive.namelist()
            if "META-INF/container.xml" in names:
                container = ElementTree.fromstring(archive.read("META-INF/container.xml"))
                names = [container.find(".//{*}rootfile").get("full-path")]
            names = [name for name in names if name.endswith((".xml", ".musicxml"))]
            if not names:
                raise ValueError("no score in this .mxl file")
            data = archive.read(names[0])
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # about notation that makes no difference here
        importer = xmlToM21.MusicXMLImporter()
        return importer.scoreFromFile(io.BytesIO(data)), importer.xmlRoot


@dataclass
class Marks:
    """The repeat marks of a measure."""
    opening: bool = False  # the first measure of a movement
    start: bool = False
    end: int = 0  # how many times to play the section that ends here
    endings: set = field(default_factory=set)  # which times through this measure is played
    signs: set = field(default_factory=set)  # segno, coda, tocoda, fine, dacapo, dalsegno, alcoda


def read_signs(direction):
    """Find the signs and jumps in a <direction> or <sound> element."""
    signs = {name for sound in direction.iter("sound") for name in sound.keys()}
    signs |= {name for name in ("segno", "coda") if direction.find(f"direction-type/{name}") is not None}
    text = " ".join(" ".join(words.text or "" for words in direction.iter("words")).lower().split())
    for name, pattern in SIGN_WORDS.items():
        if re.search(pattern, text):
            signs.add(name)
    if "tocoda" in signs:
        signs.discard("coda")  # the same symbol marks where to leave and where to go
    return signs


def read_marks(xml):
    """Collect the repeat marks of each measure. Often they are in one part only, but apply to all."""
    parts = [part.findall("measure") for part in xml.findall("part")]
    result = [Marks() for _ in range(max(map(len, parts)))]
    previous = None
    for marks, measure in zip(result, parts[0]):
        number = measure.get("number", "")
        if number.isdigit():  # not X1, which is for measures that don't count
            marks.opening = int(number) <= 1 and previous not in (0, 1)
            previous = int(number)
    for part in parts:
        ending = set()
        for marks, measure in zip(result, part):
            for sign in measure.iterfind("barline/repeat"):
                if sign.get("direction") == "forward":
                    marks.start = True
                    ending = set()  # some files never close the last one
                else:
                    marks.end = max(marks.end, int(sign.get("times") or 2))
            brackets = measure.findall("barline/ending")
            for bracket in brackets:
                if bracket.get("type") == "start":
                    ending = {int(n) for n in re.findall("[1-9][0-9]*", bracket.get("number", ""))}
            marks.endings |= ending
            if any(bracket.get("type") != "start" for bracket in brackets):
                ending = set()
            for element in measure:
                if element.tag in ("direction", "sound"):
                    marks.signs |= read_signs(element)
    for here, after in zip(result, result[1:]):
        if after.end and not here.end:  # "D.C." a little before the repeat sign it belongs to
            jumps = here.signs & {"dacapo", "dalsegno"}
            here.signs -= jumps
            after.signs |= jumps
    return result


def playing_order(marks):
    """List the measure numbers, counted from 0, in the order they are played."""
    def find(sign, measures):
        return [i for i in measures if sign in marks[i].signs]

    everything = range(len(marks))
    jumps = find("dacapo", everything) + find("dalsegno", everything)
    order = []
    sections = [[0, 1]]  # the repeated sections we are in: [first measure, which time through]
    after_jump = False
    came_from = fine = leave = coda = None
    i = 0
    while i < len(marks):
        here = marks[i]
        if here.opening and not after_jump and all(section[0] != i for section in sections):
            sections = [[i, 1]]
        if here.start and sections[-1][0] != i and not after_jump:
            sections.append([i, 1])

        times, skip, last_ending = here.end, False, False
        if here.endings:
            first = last = i
            while first > 0 and marks[first - 1].endings:
                first -= 1
            while last + 1 < len(marks) and marks[last + 1].endings:
                last += 1
            numbers = set().union(*(m.endings for m in marks[first:last + 1]))
            times = max(times, *numbers)
            wanted = times if after_jump else max(sections[-1][1], min(numbers))
            skip = wanted not in here.endings
            last_ending = i == last

        if not skip:
            order.append(i)
            if i == fine:  # the end, unless there is another movement
                i, fine, after_jump = came_from + 1, None, False
                sections = [[i, 1]]
                continue
            if i == leave:
                i, leave, after_jump, sections = coda, None, False, [[coda, 1]]
                continue
            if here.end and not after_jump and sections[-1][1] < times:
                sections[-1][1] += 1
                i = sections[-1][0]
                continue
        if (here.end and not skip or last_ending) and not after_jump:
            sections.pop()
            if not sections or not marks[sections[-1][0]].start:
                sections = [[i + 1, 1]]

        if not skip and i in jumps:
            jumps.remove(i)
            came_from = i
            segnos = find("segno", range(i + 1)) if "dalsegno" in here.signs else []
            start = segnos[-1] if segnos else max((m for m in range(i + 1) if marks[m].opening), default=0)
            fine = next(iter(find("fine", range(start, i + 1))), None)
            leaves = find("tocoda", range(start, i + 1))
            codas = find("coda", range(start, len(marks)))
            if codas and (leaves or "alcoda" in here.signs):
                fine = None
                coda = next((c for c in codas if c > i), codas[-1])
                leave = min([*leaves, *codas[:-1], i])
            i, after_jump = start, True
            continue
        if after_jump and here.signs & {"dacapo", "dalsegno"}:
            after_jump, sections = False, [[i + 1, 1]]  # back at the jump, so carry on from here
        i += 1
    return order


def zip_measures(parts):
    """For each measure number, list that measure in every part that has it."""
    parts = [list(part[stream.Measure]) for part in parts]
    return [[part[i] for part in parts if i < len(part)] for i in range(max(map(len, parts)))]


def voice_lengths(measure):
    """List how long the notes and rests of each voice last. measure.quarterLength can count text as well."""
    result = []
    for voice in [measure, *measure.voices]:
        base = 0 if voice is measure else voice.offset
        ends = [opFrac(base + n.offset + getattr(n, "written_length", n.quarterLength)) for n in voice.notesAndRests]
        if ends:
            result.append(max(ends))
    return result


def measure_lengths(columns):
    """Choose the length of each measure, the same for every part. Returns the lengths and warnings.

    Some measures hold more than their time signature allows. In a cadenza, every part fills the
    extra time. If not, a voice has too many notes by mistake, and must not delay all that follows.
    """
    lengths, cut, long = [], [], []
    for measures in columns:
        usual = max(measure.barDuration.quarterLength for measure in measures)
        parts = [voices for voices in map(voice_lengths, measures) if voices]
        length = max(map(max, parts), default=0) or usual
        if length > usual:
            on_time = sum(voices[0] == usual for voices in parts)  # the main voice comes first
            is_mistake = 2 * on_time >= len(parts) or all(usual in voices for voices in parts)
            (cut if is_mistake else long).append(measures[0].measureNumberWithSuffix())
            if is_mistake:
                length = usual
        lengths.append(length)

    problems = []
    if cut:
        problems.append(f"too many notes for the time signature in {name_measures(cut)}, "
                        "so some notes there overlap the next measure")
    if long:
        problems.append(f"{name_measures(long)} longer than the time signature, played in full. "
                        "If that is not a cadenza, the music after it is late")
    return lengths, problems


def name_measures(numbers):
    more = f" and {len(numbers) - 5} more" if len(numbers) > 5 else ""
    return f"measure{'s' if len(numbers) > 1 else ''} {', '.join(numbers[:5])}{more}"


def read_changes(columns):
    """For each measure, list its tempo, meter and key changes, and those in force at its start."""
    result = []
    current = {tempo.TempoIndication: 120}
    for measures in columns:
        changes = {}
        for measure in measures:
            for sign in measure[(tempo.TempoIndication, meter.TimeSignature, key.KeySignature)]:
                offset = sign.getOffsetInHierarchy(measure)
                if isinstance(sign, tempo.TempoIndication):
                    kind, value = tempo.TempoIndication, sign.getSoundingMetronomeMark().getQuarterBPM()
                elif isinstance(sign, meter.TimeSignature):
                    kind, value = meter.TimeSignature, (sign.numerator, sign.denominator)
                else:
                    kind = key.KeySignature  # unusual ones have no number of sharps
                    value = None if sign.sharps is None else (sign.sharps, getattr(sign, "mode", "") == "minor")
                if value:
                    changes.setdefault((offset, kind), value)  # the top part wins
        for kind, value in current.items():
            changes.setdefault((0, kind), value)
        signs = sorted(((offset, kind, value) for (offset, kind), value in changes.items()),
                       key=lambda sign: sign[0])
        current.update((kind, value) for _, kind, value in signs)
        result.append(signs)
    return result


def note_sounds(element, default):
    """List the (pitch, sound, note) of a note, or of each note in a chord."""
    result = []
    for n in getattr(element, "notes", [element]):
        sound = getattr(n, "sound", None)
        drum = sound.findtext("midi-unpitched") if sound is not None else None
        if drum or isinstance(n, note.Unpitched):
            pitch = min(max(int(drum) - 1, 0), 127) if drum else n.displayPitch().midi
            result.append((pitch, (True, 0, 0), n))
            continue
        program = int(sound.findtext("midi-program") or 1) - 1 if sound is not None else 0
        if not 0 < program <= 127 and default:  # many files say piano for everything, so go by the name
            program = default.midiProgram or 0
        program = min(max(program, 0), 127)
        pitch = round(n.pitch.ps)
        bend = round((n.pitch.ps - pitch) * 4096)  # the usual range is 2 semitones each way
        while pitch > 127:
            pitch -= 12
        while pitch < 0:
            pitch += 12
        result.append((pitch, (False, program, bend), n))
    return result


def read_measure(measure, default):
    """List the notes of a measure as (start, length, velocity, lyric, sounds)."""
    result = []
    for voice in [measure, *measure.voices]:
        base = 0 if voice is measure else voice.offset
        graces = []
        for element in voice.notes:
            entry = [base + element.offset, element.quarterLength,
                     round(element.volume.cachedRealized * 127), element.lyric,
                     note_sounds(element, default)]
            result.append(entry)
            # Grace notes have no length. Play them just before the note they lead to.
            if element.quarterLength:
                graces = []
            else:
                entry[1] = GRACE_LENGTH
                graces.append(entry)
                for grace in graces:
                    grace[0] -= GRACE_LENGTH
    return result


def share_dynamics(parts):
    """Apply each dynamic to every staff of its instrument, such as a "p" between the hands of a piano."""
    instruments = {}
    for part in parts:
        if isinstance(part, stream.PartStaff):
            instruments.setdefault(str(part.id).rpartition("-Staff")[0], []).append(part)
    for staves in instruments.values():
        for measures in zip_measures(staves):
            marks = {}
            for measure in measures:
                for mark in measure[dynamics.Dynamic]:
                    marks[mark.getOffsetInHierarchy(measure)] = mark
            for measure in measures:
                measure.remove(list(measure[dynamics.Dynamic]), recurse=True)
                for offset, mark in marks.items():
                    measure.insert(offset, dynamics.Dynamic(mark.value))


def play(part, order, starts):
    """List the notes of a part in playing order, with tied notes joined."""
    volume.realizeVolume(part)
    default = part.getInstrument(returnDefault=False)
    measures = [read_measure(measure, default) for measure in part[stream.Measure]]
    notes = []
    tied = {}
    for i, start in zip(order, starts):
        for offset, length, velocity, lyric, sounds in measures[i] if i < len(measures) else []:
            begin = max(opFrac(start + offset), 0)
            end = opFrac(begin + length)
            for pitch, sound, n in sounds:
                tie = n.tie.type if n.tie else None
                played = tied.pop((pitch, sound, begin), None) if tie in ("stop", "continue") else None
                if played:
                    played.end = end
                else:
                    played = Note(begin, end, pitch, velocity, sound, lyric)
                    notes.append(played)
                if tie in ("start", "continue"):
                    tied[pitch, sound, end] = played
                lyric = None  # once per chord
    return notes


def separate(notes):
    """Stop each note when the same key is struck again, as on a piano."""
    result = []
    last = {}
    for n in sorted(notes, key=lambda n: (n.start, -n.end)):
        previous = last.get((n.pitch, n.sound))
        if previous and previous.start == n.start:
            continue  # two voices in unison
        if previous:
            previous.end = min(previous.end, n.start)
        last[n.pitch, n.sound] = n
        result.append(n)
    return result


def assign_channels(parts):
    """Choose a channel for each sound of each part, so that they don't affect each other."""
    wanted = dict.fromkeys((i, n.sound) for i, notes in enumerate(parts) for n in notes)
    unseen = {sound for _, sound in wanted if not sound[0]}
    free = list(MELODIC_CHANNELS)
    shared = {}
    for i, sound in wanted:
        if sound[0]:
            wanted[i, sound] = DRUM_CHANNEL
            continue
        # With too few channels, every sound gets one before any sound gets a second.
        if free and (sound in unseen or len(free) > len(unseen)):
            shared[sound] = free.pop(0)
        elif sound not in shared:
            shared[sound] = MELODIC_CHANNELS[len(shared) % len(MELODIC_CHANNELS)]
        unseen.discard(sound)
        wanted[i, sound] = shared[sound]
    return wanted


def ticks(time):
    return round(time * TICKS_PER_QUARTER)


def meta(kind, data):
    return bytes([0xFF, kind]) + variable_length(len(data)) + data


def variable_length(number):
    result = [number & 0x7F]
    while number := number >> 7:
        result.append(number & 0x7F | 0x80)
    return bytes(reversed(result))


def sign_event(kind, value):
    if kind is tempo.TempoIndication:
        return meta(0x51, min(round(60_000_000 / value), 0xFFFFFF).to_bytes(3, "big"))
    if kind is meter.TimeSignature:
        return meta(0x58, bytes([min(value[0], 255), value[1].bit_length() - 1, 24, 8]))
    return meta(0x59, bytes([max(-7, min(value[0], 7)) & 0xFF, value[1]]))


def note_events(parts):
    """For each part, list its events as (tick, rank, data). Rank orders events of the same tick."""
    channels = assign_channels(parts)
    result = [[] for _ in parts]
    playing = {}
    for n, i in sorted(((n, i) for i, notes in enumerate(parts) for n in notes), key=lambda x: x[0].start):
        channel = channels[i, n.sound]
        start = ticks(n.start)
        if playing.get(channel) != n.sound:
            _, program, bend = n.sound
            when = start if channel in playing else 0
            result[i].append((when, 1, bytes([0xC0 | channel, program])))
            if bend or channel in playing:
                bend = min(bend + 8192, 16383)
                result[i].append((when, 1, bytes([0xE0 | channel, bend & 0x7F, bend >> 7])))
            playing[channel] = n.sound
        if n.lyric:
            result[i].append((start, 2, meta(0x05, n.lyric.encode())))
        result[i].append((start, 3, bytes([0x90 | channel, n.pitch, max(1, min(n.velocity, 127))])))
        result[i].append((max(ticks(n.end), start + 1), 0, bytes([0x80 | channel, n.pitch, 0])))
    return result


def midi_track(events, name, end):
    data = bytearray()
    now = 0
    events = [(0, 0, meta(0x03, name.encode()))] + sorted(events, key=lambda event: event[:2])
    for tick, _, event in events + [(max(end, events[-1][0]), 0, meta(0x2F, b""))]:
        data += variable_length(tick - now) + event
        now = tick
    return b"MTrk" + len(data).to_bytes(4, "big") + data


def convert_file(source, target, merge=False, repeats=True):
    """Convert one file. Returns a list of warnings."""
    score, xml = read_score(source)
    if not score[note.GeneralNote]:
        raise ValueError("no notes or rests found")
    score.toSoundingPitch(inPlace=True)  # transposing instruments, e.g. clarinet in B flat
    parts = list(score.parts)
    columns = zip_measures(parts)
    share_dynamics(parts)

    # Every part takes the same time for a measure, even if some have too few or too many notes.
    lengths, problems = measure_lengths(columns)
    order = range(len(columns))
    if repeats:
        order = playing_order(read_marks(xml))
        if set(order) != set(range(len(columns))):
            order = range(len(columns))
            problems.append("repeats could not be followed, so the music is played straight through")

    starts = [0]
    for i in order:
        starts.append(opFrac(starts[-1] + lengths[i]))
    end = ticks(starts[-1])

    notes = [separate(play(part, order, starts)) for part in parts]
    changes = read_changes(columns)
    tempo_events = []
    current = {}
    for i, start in zip(order, starts):
        for offset, kind, value in changes[i]:
            if current.get(kind) != value:
                tempo_events.append((ticks(start + offset), 0, sign_event(kind, value)))
                current[kind] = value

    events = note_events(notes)
    names = [part.partName or "" for part in parts]
    if merge:
        events = [[event for part in events for event in part]]
        names = [source.stem]
    tracks = [midi_track(tempo_events, source.stem, end)]
    tracks += [midi_track(part, name, end) for part, name in zip(events, names)]
    header = b"MThd" + b"".join(n.to_bytes(size, "big") for n, size in
                                [(6, 4), (1, 2), (len(tracks), 2), (TICKS_PER_QUARTER, 2)])

    target.parent.mkdir(parents=True, exist_ok=True)
    unfinished = target.with_name(target.name + ".part")  # so that an interruption can't leave half a file
    unfinished.write_bytes(header + b"".join(tracks))
    unfinished.replace(target)
    return problems


def set_up_worker():
    signal.signal(signal.SIGINT, signal.SIG_DFL)  # let Ctrl-C stop the worker, not only its current file
    signal.signal(signal.SIGABRT, give_up)


def give_up(*_):
    raise TimeoutError("took too long, see --timeout")


def convert_in_time(minutes, *args):
    """Run convert_file, but give up after a while, so that one bad file can't hold up the rest."""
    timer = threading.Timer(minutes * 60, _thread.interrupt_main, [signal.SIGABRT])
    timer.daemon = True
    timer.start()
    try:
        return convert_file(*args)
    finally:
        timer.cancel()


def run(jobs, minutes, options, workers):
    """Convert the files. Yields each job with its finished future."""
    crashed = []
    with ProcessPoolExecutor(workers, initializer=set_up_worker) as pool:
        futures = {pool.submit(convert_in_time, minutes, *job, *options): job for job in jobs}
        for future in as_completed(futures):
            if len(jobs) > 1 and isinstance(future.exception(), BrokenProcessPool):
                crashed.append(futures[future])
            else:
                yield futures[future], future
    # A crash, such as running out of memory, ends the whole pool. Retry its files one by one.
    for job in crashed:
        yield from run([job], minutes, options, 1)


def main():
    parser = argparse.ArgumentParser(description="Convert MusicXML files (.musicxml, .xml, .mxl) to MIDI.")
    parser.add_argument("input", type=Path, help="MusicXML file, or a directory to search for them")
    parser.add_argument("output_dir", type=Path, help="directory to save MIDI files in")
    parser.add_argument("--merge", action="store_true", help="put all parts in a single track")
    parser.add_argument("--no-repeats", action="store_true", help="play the score straight through")
    parser.add_argument("--skip-existing", action="store_true",
                        help="skip files whose MIDI file is already there, to resume a batch")
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 1, metavar="N",
                        help="files to convert at the same time (default: one per CPU core)")
    parser.add_argument("--timeout", type=float, default=10, metavar="MIN",
                        help="give up on a file after this many minutes (default: 10)")
    parser.add_argument("--verbose", action="store_true", help="print each file as it is converted")
    args = parser.parse_args()
    sys.stdout.reconfigure(errors="replace")  # for file names that the console can't show

    if not args.input.exists():
        parser.error(f"input not found: {args.input}")
    if args.jobs < 1 or args.timeout <= 0:
        parser.error("--jobs and --timeout must be more than 0")
    jobs = find_jobs(args.input, args.output_dir)
    if not jobs:
        parser.error(f"no MusicXML files in {args.input}")
    if args.skip_existing:
        found = len(jobs)
        jobs = [job for job in jobs if not job[1].exists()]
        print(f"Skipped {found - len(jobs)} files that were already converted.")
        if not jobs:
            return 0

    failed = 0
    jobs.sort(key=lambda job: job[0].stat().st_size, reverse=True)  # don't end on a slow one
    workers = min(args.jobs, len(jobs), 61)  # 61 is the limit on Windows
    for (source, target), future in run(jobs, args.timeout, (args.merge, not args.no_repeats), workers):
        try:
            problems = future.result()
        except Exception as error:
            failed += 1
            print(f"Error: {source}: {str(error) or type(error).__name__}", file=sys.stderr)
            continue
        for problem in problems:
            print(f"Warning: {source}: {problem}", file=sys.stderr)
        if args.verbose:
            print(f"{source} -> {target}")

    print(f"Converted {len(jobs) - failed} of {len(jobs)} files.")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit("Stopped.")
