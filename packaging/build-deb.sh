#!/bin/sh
# Builds hostnap_<version>_all.deb from this source, in a container.
# It needs Docker with BuildKit, and nothing else from this computer.
#
#   packaging/build-deb.sh [FOLDER]        where the package goes (default: dist)
set -eu

folder=${1:-dist}
source=$(cd "$(dirname "$0")/.." && pwd)

mkdir -p "$folder"
docker buildx build --file "$source/packaging/deb.Dockerfile" --output "type=local,dest=$folder" "$source"
ls -l "$folder"/hostnap_*_all.deb
