#!/usr/bin/env bash
# Packs a built watcher with its licences: package.sh BINARY NAME, into dist/NAME.tar.gz or .zip.
set -euo pipefail

binary="$1" name="$2"
packages="$BLOOD_PKG_CACHE"
if command -v cygpath >/dev/null; then packages="$(cygpath -u "$packages")"; fi

rm -rf "dist/$name"
mkdir -p "dist/$name/licenses"
cp "$binary" README.md "dist/$name/"
if [ -f LICENSE ]; then cp LICENSE "dist/$name/"; fi

# The binary contains Blood's runtime and AWS-LC, whose licences ask to travel with it.
blood_licenses="$(find "$BLOOD_HOME_DIR" -name THIRD-PARTY-NOTICES.md -not -path '*/std-store/*' | head -n 1)"
[ -n "$blood_licenses" ] || { echo "Blood's licences are missing" >&2; exit 1; }
blood_licenses="$(dirname "$blood_licenses")"
cp "$blood_licenses/LICENSE" "dist/$name/licenses/LICENSE.blood"
cp "$blood_licenses/THIRD-PARTY-NOTICES.md" "dist/$name/licenses/NOTICES.blood.md"
cp "$blood_licenses/UNICODE-LICENSE.txt" "dist/$name/licenses/LICENSE.unicode"
aws="$(find "$packages" -name LICENSE.aws-lc | head -n 1)"
[ -n "$aws" ] || { echo "AWS-LC's licences are missing" >&2; exit 1; }
cp "$(dirname "$aws")"/*.aws-lc "dist/$name/licenses/"

cd dist
if [[ "$binary" == *.exe ]]; then
  /c/Windows/System32/tar.exe -a -cf "$name.zip" "$name"
else
  tar -czf "$name.tar.gz" "$name"
fi
rm -rf "$name"
ls -l
