# MusicXML to MIDI Converter

Converts MusicXML files (`.musicxml`, `.xml`, `.mxl`) to MIDI with [music21](https://music21.org/). Give it one file, or a folder to convert everything inside it.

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
| `--jobs N` | How many files to convert at the same time. The default is one per CPU core. |
| `--verbose` | Print each file as it is converted. |

## What to expect

- Tempo changes apply to every part, and transposing instruments (clarinet in B♭, horn in F) come out at the pitch they sound.
- Repeats are played out. If a score's repeat marks don't make sense, it is played straight through and you get a warning.
- Each part gets its own MIDI channel, and drums use channel 10. MIDI has only 16 channels, so in scores with more parts than that, some parts share one.
- If two files differ only by extension, like `song.xml` and `song.mxl`, the output is `song.xml.mid` and `song.mxl.mid`.
- A file that can't be read is reported and skipped. The exit code is 1 if any file failed.

## Tests

```bash
pip install pytest
pytest
```
