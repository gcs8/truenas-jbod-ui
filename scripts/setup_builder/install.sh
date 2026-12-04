#!/bin/bash
# Run as the Docker operator, never as root. The backup helper elevates only its fixed permission changes.
set -euo pipefail
umask 077
fail() { printf 'Setup stopped: %s\n' "$1" >&2; exit 1; }
step='checking the install folder'
trap 'fail "Something went wrong while $step. Your existing data was not deleted."' ERR
[[ $(uname -s) == Linux ]] || fail 'This installer runs on a Linux Docker host.'
command -v flock >/dev/null || fail 'flock is missing, install util-linux and try again.'
[[ $EUID != 0 ]] || fail 'Run ./install.sh as your own Docker user, without sudo.'
[[ $# == 0 || ( $# == 1 && $1 == --force ) ]] || fail 'Use ./install.sh, or ./install.sh --force to restore files from this same package.'
cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")"
exec 9< .
flock -n 9 || fail 'Another installer is working in this folder. Wait for it to finish.'
docker=$(type -P docker) || fail 'Install Docker Engine and its Compose plugin on this Linux computer first.'
[[ $docker == /* ]] || fail 'Docker must be installed at an absolute path.'
[[ -x /usr/bin/python3 ]] || fail 'Install Python 3 on the Docker host, then run this installer again.'
printf '%s\n' 'Checking your download and preparing a private installation folder.'
# Show the validated addresses and optional Admin tunnel only once the selected services are healthy.
ready_message=$(/usr/bin/python3 -I -S setup/prepare.py "$@") || fail 'Could not prepare the files. Follow the message above, then run ./install.sh again.'
cd -P -- installation
# Bind this project to its own folder. Do not inherit alternate Docker hosts, Compose profiles or overlays.
project=$(printf '%s' "$PWD" | sha256sum)
compose=(env -i "HOME=$HOME" 'PATH=/usr/local/bin:/usr/bin:/bin' "$docker" --host unix:///var/run/docker.sock compose
  --project-name "jbod-${project:0:16}" --env-file .env -f docker-compose.yml)
step='checking the Docker configuration'
printf '%s\n' 'Checking the Docker configuration.'
"${compose[@]}" config --quiet || fail 'Docker could not read the setup files. Check that Docker Compose is installed.'
step='downloading the application'
printf '%s\n' 'Downloading your selected application image.'
"${compose[@]}" pull || fail 'Docker could not download the image. Check your Docker access and internet connection.'
step='starting the application'
printf '%s\n' 'Starting your components and waiting up to two minutes for them to be healthy.'
"${compose[@]}" up -d --wait --wait-timeout 120 || fail 'The components did not become healthy. Check Docker and the ports, then run ./install.sh again.'
printf '%s\n' "$ready_message"
