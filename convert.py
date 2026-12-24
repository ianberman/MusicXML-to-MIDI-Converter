"""Convert MusicXML files (.musicxml, .xml, .mxl) to MIDI."""
import argparse
import os
import sys
import warnings
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

from music21 import converter, midi, note, repeat

EXTENSIONS = {".musicxml", ".xml", ".mxl"}
DRUM_CHANNEL = 10
MELODIC_CHANNELS = [c for c in range(1, 17) if c != DRUM_CHANNEL]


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


def assign_channels(tracks, drum_parts):
    """Give each part its own channel, so that instruments don't override each other.

    music21 picks channels by program number, which can put a piano on the drum channel.
    """
    def channel_events(track):  # music21 numbers some meta events too, so go by type
        return [e for e in track.events if isinstance(e.type, midi.ChannelVoiceMessages)]

    def set_channel(track, channel):
        for event in channel_events(track):
            event.channel = channel

    def program(track):
        for event in channel_events(track):
            if event.type == midi.ChannelVoiceMessages.PROGRAM_CHANGE:
                return event.data
        return None

    melodic = []
    reserved = set()
    for track, is_drums in zip(tracks, drum_parts):
        used = {event.channel for event in channel_events(track)}
        if is_drums:
            set_channel(track, DRUM_CHANNEL)
        elif len(used) > 1:
            reserved |= used  # microtones: music21 spreads pitch bends over several channels
        else:
            melodic.append(track)

    free = [c for c in MELODIC_CHANNELS if c not in reserved] or MELODIC_CHANNELS
    # With more parts than channels, parts that use the same sound share one.
    share = len(melodic) > len(free)
    channels = {}
    for track in melodic:
        key = program(track) if share else id(track)
        set_channel(track, channels.setdefault(key, free[len(channels) % len(free)]))


def merge_tracks(tracks):
    """Combine tracks into one, keeping the timing of every event."""
    timed = []
    for track in tracks:
        now = 0
        for event in track.events:
            if event.type == "DeltaTime":
                now += event.time
            elif event.type != midi.MetaEvents.END_OF_TRACK:
                timed.append((now, event))
    end = max(sum(e.time for e in track.events if e.type == "DeltaTime") for track in tracks)
    timed.sort(key=lambda item: item[0])  # stable, so each track's own order is kept

    merged = midi.MidiTrack(tracks[0].index)
    now = 0
    for time, event in timed:
        merged.events += [midi.DeltaTime(merged, time=time - now), event]
        now = time
    merged.events.append(midi.DeltaTime(merged, time=end - now))
    merged.events += midi.translate.getEndEvents(merged)[-1:]
    return merged


def to_tracks(score):
    """Return the tempo track, followed by one track per part."""
    translate = midi.translate.streamToMidiFile
    with warnings.catch_warnings():
        # Mostly about channels, which assign_channels sets afterwards.
        warnings.simplefilter("ignore", midi.translate.TranslateWarning)
        try:
            return translate(score).tracks
        except midi.translate.TranslateException:
            # Microtones need spare channels, and a large score can run out. One part at a time
            # fits, but the tempo must still come from the whole score.
            tempo = translate(midi.translate.conductorStream(score.expandRepeats())).tracks[0]
            return [tempo] + [translate(part).tracks[1] for part in score.parts]


def convert_file(source, target, merge=False):
    """Convert one file. Returns a warning message, or None."""
    warning = None
    # forceSource skips music21's cache, which saves and reloads a copy of every score.
    score = converter.parse(source, forceSource=True)
    if not score[note.GeneralNote]:
        raise ValueError("no notes or rests found")
    drum_parts = [bool(part[note.Unpitched]) for part in score.parts]
    score.toSoundingPitch(inPlace=True)  # transposing instruments, e.g. clarinet in B flat

    try:
        tempo, *tracks = to_tracks(score)
    except repeat.ExpanderException:
        warning = "repeats could not be followed, so the music is played straight through"
        score.remove(list(score[repeat.RepeatMark]), recurse=True)
        tempo, *tracks = to_tracks(score)

    assign_channels(tracks, drum_parts)
    midi_file = midi.MidiFile()
    midi_file.tracks = [tempo, merge_tracks(tracks)] if merge else [tempo, *tracks]
    data = midi_file.writestr()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return warning


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="MusicXML file, or a directory to search for them")
    parser.add_argument("output_dir", type=Path, help="directory to save MIDI files in")
    parser.add_argument("--merge", action="store_true", help="put all parts in a single track")
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 1, metavar="N",
                        help="files to convert at the same time (default: one per CPU core)")
    parser.add_argument("--verbose", action="store_true", help="print each file as it is converted")
    args = parser.parse_args()

    if not args.input.exists():
        parser.error(f"input not found: {args.input}")
    if args.jobs < 1:
        parser.error("--jobs must be at least 1")
    jobs = find_jobs(args.input, args.output_dir)
    if not jobs:
        parser.error(f"no MusicXML files in {args.input}")

    failed = 0
    with ProcessPoolExecutor(min(args.jobs, len(jobs), 61)) as pool:  # 61 is the limit on Windows
        futures = {pool.submit(convert_file, *job, args.merge): job for job in jobs}
        for future in as_completed(futures):
            source, target = futures[future]
            try:
                warning = future.result()
            except Exception as error:
                failed += 1
                print(f"Error: {source}: {error}", file=sys.stderr)
                continue
            if warning:
                print(f"Warning: {source}: {warning}", file=sys.stderr)
            if args.verbose:
                print(f"{source} -> {target}")

    print(f"Converted {len(jobs) - failed} of {len(jobs)} files.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
