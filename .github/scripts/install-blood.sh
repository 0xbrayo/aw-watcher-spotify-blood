#!/usr/bin/env bash
# Installs the Blood version that workspace.blood pins, for GitHub Actions.
#
# The archive must match its line in .github/blood.sha256. To move to a new version, change the pin
# and copy the new lines from that release's SHA256SUMS.txt.
set -euo pipefail

root="$(cd "$(dirname "$0")/../.." && pwd)"
version="$(sed -nE 's/^[[:space:]]*toolchain:[[:space:]]*"([0-9]+\.[0-9]+\.[0-9]+)".*/\1/p' "$root/workspace.blood")"
[ -n "$version" ] || { echo "no toolchain pin in workspace.blood" >&2; exit 1; }

case "$(uname -s)/$(uname -m)" in
  Darwin/arm64) archive="blood-$version-macos-arm64.tar.gz" ;;
  Linux/x86_64) archive="blood-$version-linux-x86_64.tar.gz" ;;
  Linux/aarch64) archive="blood-$version-linux-arm64.tar.gz" ;;
  MINGW*/x86_64 | MSYS*/x86_64) archive="blood-$version-windows-x86_64.zip" ;;
  *) echo "Blood has no compiler for $(uname -s)/$(uname -m)" >&2; exit 1 ;;
esac

temp="$RUNNER_TEMP"
if command -v cygpath >/dev/null; then temp="$(cygpath -u "$temp")"; fi
dest="$temp/blood"
mkdir -p "$dest"
cd "$temp"

line="$(grep -F "  $archive" "$root/.github/blood.sha256")" || { echo "no checksum for $archive in .github/blood.sha256" >&2; exit 1; }
curl -fsSL --retry 3 -o "$archive" "https://github.com/anomalyco/blood/releases/download/v$version/$archive"
if command -v sha256sum >/dev/null; then echo "$line" | sha256sum -c -; else echo "$line" | shasum -a 256 -c -; fi

bin="$dest"
if [[ "$archive" == *.zip ]]; then
  # Git Bash's own tar can't read zip files; the one in Windows can.
  /c/Windows/System32/tar.exe -xf "$(cygpath -w "$archive")" -C "$(cygpath -w "$dest")"
  bin="$dest/bin"
  llvm="/c/Program Files/LLVM/bin"
  [ -x "$llvm/clang.exe" ] && [ -x "$llvm/lld-link.exe" ] || { echo "no LLVM on this runner" >&2; exit 1; }
  cygpath -w "$llvm" >>"$GITHUB_PATH"
  echo "BLOOD_CC=$(cygpath -w "$llvm/clang.exe")" >>"$GITHUB_ENV"
  cygpath -w "$bin" >>"$GITHUB_PATH"
else
  tar -xzf "$archive" -C "$dest"
  echo "$bin" >>"$GITHUB_PATH"
fi
rm "$archive"

if [ "$(uname -s)" = Linux ] && ! command -v clang >/dev/null; then
  sudo apt-get update -qq
  sudo apt-get install -y -qq --no-install-recommends clang lld
fi

# Known places for what the build needs and what packaging reads.
packages="$temp/blood-pkgs"
if command -v cygpath >/dev/null; then packages="$(cygpath -w "$packages")"; fi
{
  echo "BLOOD_HOME_DIR=$dest"
  echo "BLOOD_PKG_CACHE=$packages"
} >>"$GITHUB_ENV"
"$bin/blood" --version
