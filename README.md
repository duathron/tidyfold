# tidyfold

tidyfold sorts the entries of one folder, for example Downloads or Desktop, into category folders
inside that same folder. A local Ollama decision model picks the category. You review the plan and
approve it before anything moves, and a move can be taken back. It runs as a Claude Code plugin or
from the command line.

The code of this project is written with AI assistance.

## What it does

- Plans where each entry would go: by file extension rules, else by the local model, which sees the
  name and, if the name is not enough, a short excerpt of the file.
- Puts what the model is unsure about into `_Unklar` (in subfolders: `Sonstiges`), and asks you
  about folders with mixed content.
- Moves only rows you approved. On macOS the approval is a system dialog.
- Writes a journal, so a move can be undone and an interrupted one continued.
- Sorts full category folders into subfolders that you name.
- Lists files with identical content.

## What it never does

- It does not delete your files. Two cases concern folders: a folder you chose to open that is
  empty after the move is removed (undo makes it again), together with the `.DS_Store` file Finder
  keeps in it (undo does not bring that file back); and undo removes empty folders that tidyfold
  made itself.
- It does not overwrite, rename or merge files.
- It does not move anything out of the folder.
- It does not open repositories, Obsidian vaults, project folders or packages to sort their
  content, and it leaves hidden entries and iCloud app folders where they are.
- It does not send file content to Claude or to another machine. An excerpt goes only to the model
  on your machine.

**What Claude sees:** when you use the plugin, the names of your files and folders go to Claude.
With `--private-names` Claude sees placeholders instead of names.

## Requirements

- macOS or Linux
- Python 3.12 or newer
- [Ollama](https://ollama.com) 0.40.15 or newer, running on this machine (port 11434 by default)
- the model `pplx-decider`, about 17 GB on disk: `ollama pull pplx-decider`. It was tried on an
  Apple Silicon Mac with 32 GB of memory.
- optional: `pdftotext` (from poppler) for excerpts of PDF files; without it they are judged by
  name

## Install

Clone this repository to a place where it can stay. Then run the install script in the clone:

```sh
sh install.sh --dry-run
sh install.sh
```

The first line shows what the script would do, the second one does it:

- It checks that the `claude` command is found and that tidyfold starts.
- It installs the Claude Code plugin from the clone, with `claude plugin marketplace add` and
  `claude plugin install tidyfold@tidyfold`.
- It adds a comment line and `export TIDYFOLD_DATA_DIR="$HOME/tidyfold-data"` to your shell
  profile: for zsh `~/.zshrc` (or `.zshrc` in `$ZDOTDIR`), for bash `~/.bashrc` on Linux and
  `~/.bash_profile` on macOS. On macOS, if `~/.bash_profile` does not exist, it uses
  `~/.bash_login` or `~/.profile` if you have one. It only appends. It leaves the profile alone if
  `TIDYFOLD_DATA_DIR` is already set or named there. For another shell, or if `~/.zshenv` names
  `ZDOTDIR` without exporting it, it prints the line for you. If nothing names
  `TIDYFOLD_DATA_DIR` yet and the clone already holds data in `data/` or `runs/`, it leaves the
  profile alone, so that this data stays in use.
- It runs `tidyfold doctor` and shows what is not ready yet.

The script uses no `sudo`, downloads nothing itself and deletes nothing. You can run it again.
Afterwards open a new terminal, run `claude` and type `/tidyfold:tidyfold`.

The data folder holds your category list, the run records and the undo journals.

To take the installation back, run these two commands and delete the two lines from your shell
profile. Your data folder stays. `claude plugin install` also copies the whole clone, with what
`data/` and `runs/` hold, into the Claude configuration folder. That copy stays and can be deleted
by hand; its usual path is `~/.claude/plugins/cache/tidyfold`.

```sh
claude plugin uninstall tidyfold@tidyfold
claude plugin marketplace remove tidyfold
```

By hand: put the `export` line above into your shell profile, then type
`/plugin marketplace add /path/to/your/clone` and `/plugin install tidyfold@tidyfold` in a Claude
Code session. Without that line the data can end up inside the clone, and deleting the clone
deletes it. `./bin/tidyfold categories` prints the path of the list in use.

For one session only: `claude --plugin-dir /path/to/your/clone`.

From the command line there is nothing to install: run `./bin/tidyfold` in the clone.

## First run

In the clone. `RUN`, `N`, `DEST` and `HASH` stand for values that the commands print or that your
category list names.

1. Check the machine and write the example category list (`de` or `en`, the language of your file
   names):

```sh
./bin/tidyfold doctor
./bin/tidyfold categories --init en
```

2. Edit the category list to fit your files. Its path is the field `file` of
   `./bin/tidyfold categories`; run that again to check it.
3. Create a run and plan it. `plan` can be stopped and started again; `--limit 10` makes it stop
   after 10 entries that needed the model.

```sh
./bin/tidyfold start '/path/to/folder'
./bin/tidyfold plan RUN
```

4. Review, and change what is wrong:

```sh
./bin/tidyfold review RUN
./bin/tidyfold answer RUN --row N --to 'DEST'
./bin/tidyfold answer RUN --row N --skip
./bin/tidyfold answer RUN --row N --whole --to 'DEST'
./bin/tidyfold answer RUN --row N --open
```

   `--whole` moves a folder as one piece, `--open` sorts what is inside it. After `--open`, run
   `plan` and `review` again. `review` also writes the full list to a file; you can edit its field
   `to` and read it back:

```sh
./bin/tidyfold answer RUN --from-file
```

   Edits that were not read back are not overwritten: the commands say so and stop. To throw
   them away, run `review RUN` with `--discard-edits`.

5. Approve. On macOS a dialog appears:

```sh
./bin/tidyfold approve RUN
```

   On Linux, pass the hash that `review` printed:

```sh
./bin/tidyfold approve RUN --hash HASH
```

6. Move. Without `--confirm` it only shows what it would do.

```sh
./bin/tidyfold move '/path/to/folder' --run RUN
./bin/tidyfold move '/path/to/folder' --run RUN --confirm
./bin/tidyfold report RUN
```

`report RUN` says what was done; `still_there` says what is left to sort, taken from the folder.
Entries tidyfold leaves alone, for example very new files, are not in it but in `skipped`.
Nothing is left only if its count is 0 and the state is neither `interrupted` nor `partly_undone`.
`./bin/tidyfold report` without `RUN` lists the newest 50 runs, to find an earlier one; with
`--all` it lists every run.

Optional: subfolders for full folders, and identical files. `REL` is a category folder, `list.json`
a list of at least two `{"name": ..., "description": ...}`. After `answer`, run `plan`, `review`,
`approve` and `move` again.

```sh
./bin/tidyfold levels RUN
./bin/tidyfold entries RUN --folder 'REL'
./bin/tidyfold answer RUN --folder 'REL' --subcategories list.json
./bin/tidyfold duplicates '/path/to/folder'
```

## Undo

```sh
./bin/tidyfold undo '/path/to/folder' --run RUN
./bin/tidyfold undo '/path/to/folder' --run RUN --confirm
```

The first line shows what would happen, the second one does it. Anything that changed since the
move is reported and left where it is.

## Limits

- After an `undo`, a folder that `move` had removed and `undo` made again has to be opened again
  in the review.
- **Not calibrated.** The confidence thresholds were not measured on your files or on a
  representative set. One small measurement: of 28 invented file names, judged by name with the
  German example list, 19 reached the threshold of 70 percent and 18 of those were right. The
  wrong one was a file name written as an instruction to the model; such names are now always
  shown to you as unsure. The names were invented and labelled by hand, so this says little about
  your folder. Review before you approve.
- It is slow on large folders: about 5 seconds per model question on the test machine.
- Refused as a target: your home folder, system folders, whole volumes, the Library folder
  including cloud storage folders such as Dropbox, OneDrive and Google Drive (iCloud Drive is
  allowed), hidden folders, repositories, vaults and packages.
- On Linux `pdftotext` runs without a sandbox, and there is no approval dialog: whoever can run the
  command and read the hash can approve.
- An agent with shell access can move files without tidyfold. The permission prompts of Claude
  Code limit that, not tidyfold.
- Files changed in the last two minutes and unfinished downloads are skipped.
- A folder in the target that is named like one of your categories counts as sorted, even if it was
  there before tidyfold. Its content is not planned, and the report does not count it as left.

## License

MIT
