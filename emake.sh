#!/bin/bash

set -e # exit on error

if [ $# -eq 0 ]; then
	echo "Error: No arguments found (use '-h' for more info)"
	exit 1
fi

sh_file="$1"
exe_file="$2"

if [ "$sh_file" = "-h" ] || [ "$sh_file" = "--help" ]; then
	echo "Usage: emake [shell file | -h | -v] [exe file]"
	exit 0
elif [ "$sh_file" = "-v" ] || [ "$sh_file" = "--version" ]; then
	echo "Copyright (c) 2026 brandonfglx and licensed under the MIT license"
	echo "emake (executable maker) v0.01"
	exit 0
fi

if [ -z "$exe_file" ]; then
	case "${sh_file##*/}" in
		?*.*) exe_file="${sh_file%.*}" ;;
		*) exe_file="$sh_file" ;;
	esac
fi

printf 'Confirm [y/n] %s -> %s: ' "$sh_file" "$exe_file"
answer=""
read -n 1 answer || true
confirmed=""
case "$answer" in
	y|Y) confirmed="true" ;;
esac

if [ -n "$confirmed" ]; then
	cp "$sh_file" "$exe_file"
	chmod +x "$exe_file"

	printf '\n\nExecutable successfully created.\n'
else
	printf '\n\nExecutable creation aborted.\n'
fi
