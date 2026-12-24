# MusicXML to MIDI Converter

Converts MusicXML files (`.musicxml`, `.xml`, `.mxl`) to MIDI. Give it one file, or a folder to convert everything inside it. It uses [music21](https://music21.org/) to read the scores.

## Install

Needs Python 3.10 or newer.

```bash
pip install -r requirements.txt
```

## Use

```bash
python convert.py input output_dir
```

`input` is a file or a folder. Subfolders are searched too, and `output_dir` keeps the same folder structure.

| Option | |
| --- | --- |
| `--merge` | Put all parts in a single track. By default each part is its own track, so dragging the file into a DAW such as Ableton gives you one clip per part. |
| `--no-repeats` | Play the score straight through, ignoring repeats and jumps. |
| `--skip-existing` | Skip files whose MIDI file is already there, to resume a batch. Without it, they are overwritten. |
| `--jobs N` | How many files to convert at the same time. The default is one per CPU core. |
| `--timeout MIN` | Give up on a file after this many minutes. The default is 10. |
| `--verbose` | Print each file as it is converted. |

## What to expect

**Played**
- Repeats, first and second endings, D.C., D.S., Coda and Fine. If the marks don't make sense, the score is played straight through and you get a warning.
- Tempo changes, which apply to every part, and dynamics (but not gradual ones like a crescendo).
- Transposing instruments, such as clarinet in B♭, at the pitch they sound.
- Drum kits, with the right sound for each drum if the file says which it is.
- Grace notes, just before the note they lead to.
- Quarter-tones and other microtones, as pitch bends.

**Not played**
- Chord symbols (C7, Dm).
- Trills, tremolos, arpeggios and other ornaments. You get the written note.

**Good to know**
- Each part gets its own MIDI channel, and drums use channel 10. MIDI has only 16 channels, so in larger scores some parts share one.
- Some scores have measures with more beats than their time signature allows. In a cadenza that is intended, so the measure is played in full. If only one voice runs over, it is usually a mistake in the file, so the measure keeps its normal length and the following music stays on time. Either way, a warning names the measures so you can check them.
- If two files differ only by extension, like `song.xml` and `song.mxl`, the output is `song.xml.mid` and `song.mxl.mid`.
- A file that can't be read is reported and skipped. The exit code is 1 if any file failed.

## Tests

```bash
pip install pytest
pytest
```
