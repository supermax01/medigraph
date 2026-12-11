#!/bin/bash
# Download the pinned Synthea jar and Neo4j Community tarball into the repo's gitignored tools/ folder,
# check their sha256, and unpack Neo4j to tools/neo4j/current. Safe to re-run: verified files are kept.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p tools/synthea tools/neo4j
# Check "sha256  path" lines from stdin: sha256sum (GNU coreutils) where there is one, else shasum (macOS,
# Perl); both read the same format.
sha256_check() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum -c -; else shasum -a 256 -c -; fi
}
get() { # url dest sha256
  if [ -f "$2" ] && echo "$3  $2" | sha256_check >/dev/null 2>&1; then echo "ok (cached) $2"; return; fi
  curl -fL --retry 5 --retry-delay 5 -C - -o "$2" "$1" || curl -fL --retry 5 -o "$2" "$1"
  echo "$3  $2" | sha256_check
}
get https://github.com/synthetichealth/synthea/releases/download/v4.0.0/synthea-with-dependencies.jar \
    tools/synthea/synthea-with-dependencies.jar ed43c20ad40ba5c3bc724503a5af032715fe3c491620b766148e7c2361e6ecc1
get https://dist.neo4j.org/neo4j-community-5.26.35-unix.tar.gz \
    tools/neo4j/neo4j-community-5.26.35-unix.tar.gz 974b2233bcfe9e7527dbe9aa2e4e5bb648f84156af55d8e986b946dcbb07822b
cd tools/neo4j
[ -d neo4j-community-5.26.35 ] || tar xzf neo4j-community-5.26.35-unix.tar.gz
ln -sfn neo4j-community-5.26.35 current && echo "neo4j unpacked at tools/neo4j/current"
