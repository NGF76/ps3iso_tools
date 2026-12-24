# ps3iso

**Developed by NGF76**

A robust command-line tool that extracts PlayStation 3 game ISO images into a
normal folder. It is written in pure Python 3 and needs no external programs,
no root privileges and no FUSE mount.

The output folder contains the contents of the disc root (`PS3_GAME/`,
`PS3_DISC.SFB`, `PS3_UPDATE/`, and so on), so it can be used directly by
emulators and backup tools.

## Supported images

* **Decrypted official PS3 disc dumps** using UDF 2.50 with the metadata
  partition used by Blu-ray/PS3 discs.
* **Homebrew and repacked PS3 ISOs** using ISO9660/Joliet, including images
  produced by `makeps3iso`.
* **Hybrid images** containing both filesystems: UDF is preferred; use
  `--filesystem iso9660` to force the ISO9660 reader.
* **Split images** such as `game.iso.0`, `game.iso.1` and 7-Zip-style
  `game.iso.001`, `game.iso.002` sets.

Encrypted PS3 images (the 3K3Y/redump encrypted format) are **not** decrypted.
If an image looks encrypted the tool stops with a clear message; decrypt it
first with a tool such as `ps3dec` or 3K3Y, then extract the resulting ISO.

## Requirements

* Python 3.9 or newer
* Any operating system with Python's standard library (Linux, macOS, Windows)

## Installation

```sh
python3 -m pip install .
```

This installs the `ps3iso` command. To run without installing, use
`PYTHONPATH=src python3 -m ps3iso ...` from the repository root.

## Usage

The ISO name never has to be typed if you pass the folder that contains it:

```sh
# Extract a game folder that holds the ISO (output: <folder>/<ISO name>/)
ps3iso "/path/to/Game Folder"

# Same thing, passing the ISO file itself
ps3iso "/path/to/GAME.iso"

# Choose the output directory explicitly
ps3iso "/path/to/Game Folder" -o /games/GAME_NAME
```

`ps3iso <image>` is a shortcut for `ps3iso extract <image>`; the explicit form
works too. A folder must contain exactly one ISO (or one split set); otherwise
the tool lists the candidates and asks you to pass one.

More examples:

```sh
# A split image: pass the folder, the base name, or any part
ps3iso "/path/to/Game Folder"               # folder holds GAME.iso.0/.1/...
ps3iso GAME.iso -o GAME_NAME                # base name, parts found automatically
ps3iso GAME.iso.0 -o GAME_NAME

# Inspect an image without extracting
ps3iso info "/path/to/Game Folder"
ps3iso list "/path/to/Game Folder"

# Machine-readable output
ps3iso info GAME.iso --json
ps3iso list GAME.iso --json
ps3iso GAME.iso -o GAME_NAME --json
```

### Display and colors

On an interactive terminal, ps3iso wears a cosmic 256-color interface: a
starfield-framed aurora banner with a spectral horizon, constellation rules
that divide summaries, a neon data-spine rail, type-aware celestial glyphs in
trees and listings, a comet-tipped gradient progress bar, and a luminous
orbital prompt with an `ORBIT CONTROLS` shell guide. Plain output stays clean
and script-friendly, while rich output adapts automatically:

* Colors are disabled when output is piped, when `NO_COLOR` is set, or when
  `TERM=dumb`. `--color always` and `--color never` override the automatic
  choice.
* Symbols fall back to plain ASCII on terminals that are not UTF-8.
* `--json` output never contains styling and stays stable for scripts.
* `--color` works on every command and can be placed before or after the
  command name, for example `ps3iso --color never info game.iso` or
  `ps3iso info game.iso --color always`.

### Powerful extraction

Extract only part of a game with repeatable `--include` / `--exclude` glob
patterns. `*` stays inside one folder, `**` crosses folders, and a pattern
without a slash matches names at any depth:

```sh
# Only the game data and metadata
ps3iso GAME.iso -o GAME --include 'PS3_GAME/**' --include 'PS3_DISC.SFB'

# Everything except videos and the update payload
ps3iso GAME.iso -o GAME --exclude 'PS3_GAME/USRDIR/movies/**' --exclude 'PS3_UPDATE/**'

# Only files with a given name/extension anywhere in the image
ps3iso GAME.iso -o GAME --include '*.sfo' --include '*.bin'
```

Verification is one step: select the folder containing the ISO (and its
extracted game folder) and run `verify`. The source image and extracted files
are discovered automatically, with no manifest, folder name or ISO name
needed:

```sh
# From inside the folder containing GAME.iso and GAME/
ps3iso verify

# Or pass the folder containing the ISO from anywhere
ps3iso verify "/path/to/Game Folder"

# Selecting the ISO file or extracted folder directly also works
ps3iso verify GAME.iso
ps3iso verify GAME
```

It also handles custom-named extracted folders and in-place extractions where
`PS3_GAME/` sits directly beside the ISO. Full verification checks layout,
sizes, symlinks and SHA-256 hashes; the ISO files themselves are ignored when
checking for extra files in an in-place folder.

```sh
# Quick check (types and sizes only) or strict (fail on extra files)
ps3iso verify --quick
ps3iso verify "/path/to/Game Folder" --strict

# Control parallel hashing
ps3iso verify "/path/to/Game Folder" --jobs 4

# Explicit image or extracted folder still works
ps3iso verify GAME --image GAME.iso
```

Alternatively, create a SHA-256 manifest during extraction and verify against
it later (useful for filtered extractions, long-term backups and checking for
bit rot after copying):

```sh
ps3iso GAME.iso -o GAME --manifest GAME.manifest.json

# Full verification, including SHA-256 hashes
ps3iso verify GAME --manifest GAME.manifest.json

# The output path is read from the manifest when omitted
ps3iso verify --manifest GAME.manifest.json --strict
```

Image verification checks directories, files, missing or extra entries and
symlinks that are present (normal extraction skips symlinks). It hashes unique
files in parallel, hashes hard links only once and reports corrupt image data
instead of treating it as a mismatch. Use `--manifest` when the extraction was
filtered with `--include`/`--exclude`.

During extraction, `--verify` hashes the finished file on disk and compares it
with the image data, `--continue` resumes an interrupted extraction (combine it
with `--verify` to re-check existing files), and transient I/O errors are
retried automatically (`--retries`, default 2). Verification hashes unique
files in parallel and hashes hard links only once. Use `--skip-errors` to keep
going when individual files fail and `--verbose` to print every processed file.
The progress bar shows the percentage, bytes, current speed, ETA, file count
and the current file name; it is drawn only on interactive terminals unless
`--verbose` is used.

Verification options:

| Option | Meaning |
| --- | --- |
| `--manifest FILE` | Verify against a manifest JSON written by `extract --manifest`. |
| `-i, --image IMAGE` | Verify directly against the source ISO, split image or image folder. |
| `[folder]` | Folder containing the ISO/extracted game, extracted folder, or ISO file (default: current folder). |
| `--quick` | Check entry types and sizes without hashing file contents. |
| `--strict` | Fail when the extracted folder contains entries not present in the source. |
| `-j, --jobs N` | Number of files to hash in parallel (default: up to 4). |
| `--filesystem auto\|udf\|iso9660` | Filesystem reader for images that contain more than one. |
| `--json` | Print the verification result as JSON. |

### Interactive shell

Run `ps3iso` with no arguments (or `ps3iso shell`) to open a CLI-style
prompt with command history and saved commands:

```text
$ ps3iso
  ·   ✦      ·     ✧       ·      ✦       ·     ✧      ·
  ╭─ ✦ ──────────────────────────────────────────── ✧ ─╮
  │ ❖  PS3ISO  // ARCHIVE GATE                  v0.1.0 │
  │ ────────────────────────────────────────────────── │
  │ Developed by NGF76                       XENO CORE │
  ╰─ ✧ ──────────────────────────────────────────── ✦ ─╯
  ·      ✧     ·       ✦      ·       ✧     ·      ✦   ·
  Interactive PS3 ISO shell

  ◉  ORBIT CONTROLS
  ├─ ✧  Tab       Complete commands, options and paths
  ├─ ✧  Ctrl+R    Search command history
  ├─ ✧  help      Show commands
  ├─ ✧  saved     List saved commands
  └─ ✧  exit      Leave the shell

◉ ps3iso [~] ➜ save blur /games/Blur
Saved blur: /games/Blur
◉ ps3iso [~] ➜ blur --dry-run
◉ ps3iso [~] ➜ saved
```

Shell commands:

* `extract`, `info`, `list`, `verify` — the normal commands (all options work)
* `verify` — verify the extracted game in the selected folder automatically
* `<path>` — a bare path is a shortcut for `extract`
* `cd [dir]`, `pwd`, `ls [dir]`, `clear`
* `save [--force] <name> <command...>` — save a command
* `saved`, `run <name> [args...]`, `forget <name>` — manage saved commands
* `history [N]`, `history export <file>`, `history clear`
* `help`, `exit` / `quit`

Typing the name of a saved command runs it, so the example above can be
repeated later with just `blur`. `$VARIABLES` and `~` are expanded like in a
normal shell.

Tab completion works for command names, saved commands, options, and file
paths; press Tab twice to see all matches. `Ctrl+R` searches history, and a
misspelled command gets a “did you mean …?” hint.

Everything you type is remembered:

* History: `~/.local/state/ps3iso/history` (last 1000 commands, arrow-key
  recall; configurable through `XDG_STATE_HOME`)
* Saved commands: `~/.config/ps3iso/commands.json` (or `XDG_CONFIG_HOME`)

Run a single shell command without entering the prompt, or disable history:

```sh
ps3iso shell -c 'saved'
ps3iso shell --no-history
```

Piped input is supported too, so a list of commands can be replayed from a
file:

```sh
ps3iso shell < my-commands.txt
```

### Extraction options

| Option | Meaning |
| --- | --- |
| `-o, --output DIR` | Output directory. Default: ISO name without `.iso` next to the image. |
| `-f, --force` | Replace an existing output directory (old data is removed only after a successful extraction). |
| `--continue` | Resume into an existing output directory, skipping files that are already complete. |
| `-j, --jobs N` | Number of files written in parallel (default: up to 4). |
| `--verify` | Hash every finished file on disk and compare it with the image data using SHA-256. |
| `--dry-run` | Show what would be extracted; write nothing. |
| `--keep-partial` | Keep the temporary directory when extraction fails. |
| `--no-times` | Do not restore modification times. |
| `--symlinks` | Recreate symlinks; absolute and escaping targets are skipped. |
| `--include GLOB` | Extract only matching paths (repeatable). |
| `--exclude GLOB` | Skip matching paths and their subfolders (repeatable). |
| `--manifest FILE` | Write a JSON manifest with sizes and SHA-256 hashes. |
| `--verify-manifest FILE` | Check the extracted folder against an existing manifest. |
| `--retries N` | Retry transient read/write errors N times (default: 2). |
| `--skip-errors` | Continue when individual files cannot be extracted. |
| `-v, --verbose` | Print each file as it is written, skipped or failed. |
| `--ignore-space` | Skip the free-space check. |
| `--require-ps3` | Fail unless the image looks like a PS3 game. |
| `--no-progress` | Disable the progress bar (percentage, speed and ETA). |
| `--json` | Print a JSON result instead of a summary. |
| `--color auto\|always\|never` | Control colors and rich terminal formatting (default: `auto`). |
| `--filesystem auto\|udf\|iso9660` | Filesystem reader to use (default: `auto`). |

By default the extractor writes to a temporary sibling directory and atomically
renames it into place after every file has been written. A failed extraction
does not leave a half-written output directory behind unless `--keep-partial`
is used. Add `--verify` to hash each finished file and compare it with the image
data using SHA-256. With `--skip-errors`, files that still fail are reported,
the rest of the image is extracted, and the command exits with status 1 so
scripts can detect an incomplete result.

Corrupt or truncated file data is reported as an error instead of being
zero-filled silently. Deterministic image corruption is not retried, while
transient read/write errors are; directory traversal and split-image discovery
are bounded and validate missing, empty or duplicate parts up front.

## Typical output

```
GAME_NAME/
├── PS3_DISC.SFB
├── PS3_GAME/
│   ├── PARAM.SFO
│   ├── EBOOT.BIN
│   ├── ICON0.PNG
│   └── USRDIR/
│       └── ...
└── PS3_UPDATE/
    └── ...
```

The tool reads `PS3_GAME/PARAM.SFO` for the game title and title ID. If the SFO
is missing, it falls back to the `PlayStation3` header that ISO-building tools
store at image offset `0x800`.

## Development

Run the test suite (it only uses the standard library):

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -t . -v
```

The tests build small UDF 2.50 and ISO9660/Joliet images on the fly, including a
metadata-partition layout and split-image cases, so no PS3 game image is needed.

If the independent [`udfkit`](https://pypi.org/project/udfkit/) Blu-ray writer
is installed, an additional integration test generates a real UDF 2.50 image
(physical partition plus metadata partition) with that separate implementation
and verifies an exact extraction:

```sh
python3 -m pip install udfkit
PYTHONPATH=src python3 -m unittest tests.test_udfkit_integration -v
```

## Limitations

* Encrypted disc images must be decrypted before extraction.
* The readers are read-only; the tool does not create, modify or repair ISOs.
* UDF support targets revision 2.50 as used by PS3/Blu-ray discs; common
  1.02/2.01 UDF images are also readable. Unusual vendor extensions are
  reported as warnings or skipped. Virtual Allocation Table (VAT) discs are
  not supported.
* ISO9660 images with logical block sizes other than 2048 bytes are rejected.

## Developer

Developed by **NGF76**.

## License

MIT © 2026 NGF76. See `LICENSE`.
