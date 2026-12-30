# Builds the Debian package. Use packaging/build-deb.sh, which hands out the result.
FROM debian:13@sha256:db311a288aef4e4e0a3c2c1de9a948150774c7a16ac449fc117c899faff8902c AS build
RUN export DEBIAN_FRONTEND=noninteractive \
 && apt-get update -qq \
 && apt-get install -y -qq --no-install-recommends debhelper dh-python lintian man-db python3 tzdata >/dev/null
WORKDIR /build/hostnap
COPY . .
# Modes and times come from the computer that builds. They are made the same everywhere, and then the
# same source gives the same package, byte for byte.
RUN cp -r packaging/debian debian \
 && PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3 packaging/generate.py debian-changelog debian/changelog \
 && find . -type d -exec chmod 755 {} + \
 && find . -type f -exec chmod 644 {} + \
 && chmod 755 debian/rules \
 && find . -exec touch -h -d "@$(dpkg-parsechangelog -S Timestamp)" {} +
RUN debian/rules binary \
 && lintian --fail-on error,warning --info ../hostnap_*.deb

FROM scratch
COPY --from=build /build/*.deb /
