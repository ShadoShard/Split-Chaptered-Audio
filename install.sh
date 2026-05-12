#!/bin/sh
set -eu

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
install_dir="${PREFIX:-"$HOME/.local"}/bin"
command_path="$install_dir/split-chaptered-audio"

mkdir -p "$install_dir"
chmod +x "$script_dir/split_chaptered_audio.py"
ln -sf "$script_dir/split_chaptered_audio.py" "$command_path"

printf 'Installed %s\n' "$command_path"
printf 'Run: split-chaptered-audio --help\n'
printf 'If the command is not found, add %s to PATH.\n' "$install_dir"
