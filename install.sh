#!/bin/sh
# Sets tidyfold up from this clone: the Claude Code plugin and one data folder.
# Safe to run again. It only appends to the shell profile and deletes nothing.

usage='usage: sh install.sh [--dry-run] [--help]'
comment='# added by tidyfold install.sh: one data folder for tidyfold'
# shellcheck disable=SC2016  # the profile gets $HOME as written
line='export TIDYFOLD_DATA_DIR="$HOME/tidyfold-data"'

say() { printf '%s\n' "$1"; }

fail() {
    printf '%s\n' "install.sh: $2" >&2
    exit "$1"
}

# Only absolute folders stay in PATH: a relative or empty entry would start a file from the
# current folder. The tools used here come from the system's default PATH (`command -p`).
clean=
claude=
rest=$PATH:
while [ -n "$rest" ]; do
    dir=${rest%%:*}
    rest=${rest#*:}
    case $dir in
        /*) clean=${clean:+$clean:}$dir ;;
        *) continue ;;
    esac
    # `command -v` is not used: some shells name a file that cannot be run
    [ ! -f "$dir/claude" ] || [ ! -x "$dir/claude" ] || claude=1
done
PATH=$clean # empty only without any `claude`, and then nothing is searched for
export PATH

[ "$(command -p id -u)" != 0 ] || fail 2 "Do not run this as root."
dry=
help=
for arg in "$@"; do
    case $arg in
        --dry-run) dry=1 ;;
        -h | --help) help=1 ;;
        *) fail 2 "Unknown argument; $usage" ;;
    esac
done
[ -z "$help" ] || { say "$usage"; exit 0; }

# the real folder of this file, also through links
self=$0
hops=0
while :; do
    case $self in
        /*) ;;
        *) self=./$self ;;
    esac
    [ -L "$self" ] || break
    hops=$((hops + 1))
    [ "$hops" -le 40 ] || fail 1 "There are too many links to this script."
    link=$(command -p readlink "$self") || fail 1 "The link to this script cannot be read."
    case $link in
        /*) self=$link ;;
        *) self=${self%/*}/$link ;;
    esac
done
root=$(CDPATH='' cd -P "${self%/*}/" && pwd -P) || fail 1 "The clone folder was not found."
program=$root/bin/tidyfold

# every check before the first change
[ -f "$program" ] && [ -f "$root/.claude-plugin/marketplace.json" ] ||
    fail 1 "This script must stay in the tidyfold clone."
[ "${HOME#/}" != "$HOME" ] || fail 1 "HOME is not set to a full path."
[ -n "$claude" ] || fail 1 "The command claude was not found."
"$program" --version >/dev/null || fail 1 "tidyfold does not start; see the message above."

# the two plugin commands
if [ -n "$dry" ]; then
    say "Dry run: nothing is changed."
    say "Would run: claude plugin marketplace add $root"
    say "Would run: claude plugin install tidyfold@tidyfold"
else
    claude plugin marketplace add "$root" || fail 1 "Adding the marketplace failed."
    claude plugin install tidyfold@tidyfold || fail 1 "Installing the plugin failed."
fi

# one data folder, named in the shell profile
# does the file hold a line, not a comment, with this word?
names() {
    [ "${1#/}" != "$1" ] && [ -f "$1" ] && [ -r "$1" ] &&
        LC_ALL=C command -p grep -a -v '^[[:space:]]*#' "$1" |
        LC_ALL=C command -p grep -a -q "$2"
}

data=$HOME/tidyfold-data
profile= # stays empty if the right file is not known; `why` says so
why="Your shell is not zsh or bash, so no file was changed."
case ${SHELL##*/} in
    zsh)
        # ZDOTDIR set in ~/.zshenv without `export` moves .zshrc, and this script cannot see it
        if [ -z "${ZDOTDIR:-}" ] && names "$HOME/.zshenv" ZDOTDIR; then
            why="$HOME/.zshenv names ZDOTDIR, so no file was changed."
        else
            profile=${ZDOTDIR:-$HOME}/.zshrc
        fi
        ;;
    bash)
        if [ "$(command -p uname -s)" != Darwin ]; then
            profile=$HOME/.bashrc
        else
            # a new .bash_profile would hide the file that bash reads now
            profile=$HOME/.bash_profile
            if [ ! -e "$profile" ] && [ ! -L "$profile" ]; then
                if [ -e "$HOME/.bash_login" ]; then
                    profile=$HOME/.bash_login
                elif [ -e "$HOME/.profile" ]; then
                    profile=$HOME/.profile
                fi
            fi
        fi
        ;;
esac

by_hand() {
    say "$1"
    say "Add this line to your shell profile yourself:"
    say "  $line"
}

# only a regular file that can be read and written, or a new file, is appended to
writable() {
    [ "${profile#/}" != "$profile" ] || return 1
    if [ -e "$profile" ] || [ -L "$profile" ]; then
        [ -f "$profile" ] && [ -r "$profile" ] && [ -w "$profile" ]
    else
        [ -d "${profile%/*}/" ] && [ -w "${profile%/*}/" ]
    fi
}

append() {
    gap=
    [ ! -s "$profile" ] || gap=$(command -p tail -c 1 "$profile")
    {
        [ -z "$gap" ] || printf '\n'
        printf '%s\n' "$comment" "$line"
    } >>"$profile"
}

# anything but .gitkeep and Finder's .DS_Store in data/ or runs/ of the clone; what cannot be listed counts
clone_data() {
    for dir in "$root/data" "$root/runs"; do
        [ -e "$dir" ] || [ -L "$dir" ] || continue
        found=$(command -p ls -A "$dir/" 2>/dev/null) || return 0
        ! printf '%s\n' "$found" |
            LC_ALL=C command -p grep -q -v -x -F -e '' -e .gitkeep -e .DS_Store || return 0
    done
    return 1
}

# what happens to the profile: the first case that fits
if [ -n "${TIDYFOLD_DATA_DIR:-}" ]; then
    data=$TIDYFOLD_DATA_DIR
    say "TIDYFOLD_DATA_DIR is already set to $data; no profile was changed."
    names "$profile" TIDYFOLD_DATA_DIR ||
        say "A new terminal may not have it; add it to your shell profile to keep this folder."
elif names "$profile" TIDYFOLD_DATA_DIR; then
    say "$profile already names TIDYFOLD_DATA_DIR; it was not changed."
    # the value is only known if it is the line of this script
    state="is not used"
    folder=
    if LC_ALL=C command -p grep -q -x -F "$line" "$profile"; then
        folder=$(CDPATH='' cd -P "$data" 2>/dev/null && pwd -P)
    else
        data=
        state="may not be used"
    fi
    # not if the clone itself is the data folder of this script's line
    if [ "$folder" != "$root" ] && clone_data; then
        say "The clone also holds data in data/ or runs/; with this profile line it $state."
    fi
elif clone_data; then
    # a new data folder would hide what is there
    data=$root
    say "tidyfold already has data in the clone ($root); it stays in use and no profile was changed."
    say "Deleting the clone deletes that data."
elif [ -z "$profile" ]; then
    by_hand "$why"
elif ! writable; then
    by_hand "The file $profile cannot be changed." >&2
    exit 1
elif [ -n "$dry" ]; then
    say "Would add this line to $profile:"
    say "  $line"
elif append; then
    say "Added the TIDYFOLD_DATA_DIR line to $profile."
else
    by_hand "Writing to $profile failed." >&2
    exit 1
fi

# the check of the machine; its result does not change the exit code
if [ -z "$data" ]; then
    say "The check was skipped; run ./bin/tidyfold doctor in a new terminal."
elif [ -n "$dry" ]; then
    say "Would run: $program doctor"
else
    report=$(TIDYFOLD_DATA_DIR=$data "$program" doctor 2>/dev/null)
    rc=$?
    open=$(printf '%s\n' "$report" | command -p tr '}' '\n' |
        command -p sed -n 's/.*"ok": false, "text": "\(.*\)".*/- \1/p')
    if [ -n "$open" ]; then
        say "Not ready yet:"
        say "$open"
        case $open in
            *"no category list"*)
                say "In a new terminal, in the clone, run: ./bin/tidyfold categories --init en"
                ;;
        esac
    elif [ "$rc" = 0 ]; then
        say "The check found no problem."
    else
        say "The check did not run; run ./bin/tidyfold doctor in the clone."
    fi
fi

[ -z "$dry" ] || exit 0
say "Next: open a new terminal, run claude, then type /tidyfold:tidyfold"
