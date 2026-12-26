#!/bin/bash

# Transfers the given files/folders to the destination and chmods it

set -e # exits on error

if [[ $# -eq 0 ]]; then
        echo "Error: No arguments found (use '-h' for more info)"
        exit 1
fi

owner=""
origin=""
will_copy=""
flags=()
transfer_func="move"

while getopts "hvcro:t:" opt; do
	case "$opt" in
		h) 
			echo "Usage: transfer [opt: -o user | -h | -v] [targets] [dest]"
			echo "    -c -> copies the given input file(s) instead of moving them"
			echo "    -r -> performs the function recursively (ignored for move)"
			echo "    -o [user] -> changes owner to the user (may require sudo)"
			echo "    -t [user] -> changes owner to the user and also prepend their home path to the dest"
			echo "    -h -> prints help menu"
			echo "    -v -> prints version"
			exit 0
			;;
		v)
			echo "Copyright (c) 2026 brandonfglx and licensed under the MIT license"
			echo "transfer (transfer files and directories between users) v0.1"
			exit 0
			;;
		c)
			will_copy="true"
			transfer_func="copy"
			;;
		r)
			flags+=("-r")
			;;
		o)
			owner="$OPTARG"
			;;
		t)
			owner="$OPTARG"
			case "$owner" in
				''|.*|*[!A-Za-z0-9._-]*)
					echo "Error: Invalid user for -t -> $OPTARG" 2>&1
					exit 1
					;;
			esac
			eval "origin=~$owner/"
			;;
		\?)
			echo "Error: Invalid argument -> $OPTARG" 2>&1
			exit 1
			;;
	esac
done

shift $((OPTIND - 1))

if [[ $# -lt 2 ]]; then
	echo "Error: target or dest is empty" 2>&1
	exit 1
fi

arg_count=$#
dest="${!#}"
targets=("${@:1:$((arg_count - 1))}")
target_list="${targets[*]}"

printf 'Confirm %s (flags: %s) [y/N] %s -> %s%s: ' "$transfer_func" "${flags[*]}" "$target_list" "$origin" "$dest"
answer=""
read -n 1 answer || true
confirmed=""
case "$answer" in
	y|Y) confirmed="true" ;;
esac

if [ -n "$confirmed" ]; then
	echo ""

	if [ -z "$will_copy" ]; then
		if ! mv "${targets[@]}" "$origin$dest"; then
			printf '\nTip: Try running with sudo!\n'
			exit 1
		else
			printf '\nSuccessfully moved %s -> %s%s\n' "$target_list" "$origin" "$dest"
		fi
	else
		if ! cp "${flags[@]}" "${targets[@]}" "$origin$dest"; then
			printf '\nTip: Try running with sudo!\n'
			exit 1
		else
			printf '\nSuccessfully copied %s -> %s%s\n' "$target_list" "$origin" "$dest"
		fi
	fi
	
	if [ -n "$owner" ]; then
		if command -v chown >/dev/null 2>&1; then
			for target in "${targets[@]}"; do
				file_name="$target"
				while [ "$file_name" != "${file_name%/}" ]; do
					file_name="${file_name%/}"
				done
				file_name="${file_name##*/}"
				if [ -z "$file_name" ]; then
					file_name="/"
				fi
		
				if ! chown -R "$owner" "$origin$dest/$file_name"; then
					printf '\nTip: Try running with sudo!\n'
					exit 1
				fi
			done
		else
			echo "Warning: 'chown' not found."
		fi
	fi
else
	printf '\nExecution aborted.\n'
fi