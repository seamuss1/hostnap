#!/bin/sh
# Tests that need a clean system with systemd. Each runs in a container that is deleted afterwards.
# They need Docker, and nothing else from this computer.
#
#   packaging/test/run.sh package FILE.deb [IMAGE]    install, upgrade, remove and purge the package
#   packaging/test/run.sh script [IMAGE]              the same for packaging/install.sh
#   packaging/test/run.sh trouble FILE.deb [IMAGE]    two installations, older over newer, refused starts
#   packaging/test/run.sh container FILE.deb          a container that may not mount anything
#
# IMAGE is debian:12, debian:13 (default) or ubuntu:24.04.
set -eu

# pwd -W exists only in Git Bash, where Docker needs the path in the way of Windows. Paths inside the
# container are not for Git Bash to translate.
export MSYS_NO_PATHCONV=1
source=$(cd "$(dirname "$0")/../.." && { pwd -W 2> /dev/null || pwd; })
name="hostnap-package-test-$$"
package=''
image=debian:13
seccomp=unconfined
what=${1:-}
case "$what" in
    package | trouble) package=${2:?which package?} image=${3:-$image} ;;
    script) image=${2:-$image} ;;
    # The systemd of Debian 13 refuses to start at all under this filter, which is coarser than LXC.
    container) package=${2:?which package?} image=debian:12 seccomp=$source/packaging/test/no-mounts.json ;;
    *) sed -n '2,/^set -eu/{/^#/s/^# \{0,1\}//p;}' "$0"; exit 2 ;;
esac

tag="hostnap-package-test:$(echo "$image" | tr ':@/' '...')"
docker build --quiet --build-arg "IMAGE=$image" --tag "$tag" - < "$source/packaging/test/Dockerfile"
trap 'docker rm --force --volumes "$name" > /dev/null' EXIT
docker run --detach --name "$name" --privileged --security-opt "seccomp=$seccomp" \
    --tmpfs /run --tmpfs /tmp "$tag" > /dev/null

docker exec "$name" mkdir -p /test
tar -C "$source" --exclude=__pycache__ -cf - src packaging examples docs CHANGELOG.md LICENSE \
    | docker exec -i "$name" tar -C /test --no-same-owner -xf -
if [ -n "$package" ]; then docker exec -i "$name" sh -c 'cat > /test/hostnap.deb' < "$package"; fi
docker exec "$name" bash "/test/packaging/test/$what.sh"
