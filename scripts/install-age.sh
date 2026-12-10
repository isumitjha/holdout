#!/usr/bin/env bash
# Install the pinned age release into the folder given as the only argument, after checking the
# archive against its SHA-256. Used by the action and by CI.
set -euo pipefail

version=v1.4.0
case "$(uname -s)-$(uname -m)" in
  Linux-x86_64)
    platform=linux-amd64
    sha256=63d2f666efd5456eff86c956449ecb322f2b6eb6c5a5af4714ebb318650867cd
    ;;
  Linux-aarch64 | Linux-arm64)
    platform=linux-arm64
    sha256=2d6f8a8c3eb30f365103993601a71fce71e57eeccf6a4c43c42192f899eab436
    ;;
  Darwin-x86_64)
    platform=darwin-amd64
    sha256=1e85787809b37cd1917f67029f47f47ee9c9940545beb1f60e08ee5feac3fade
    ;;
  Darwin-arm64)
    platform=darwin-arm64
    sha256=4df1e454ac5385da12332df159e74c1c834cd59aac80dc084d0dcac3a9ce4876
    ;;
  *)
    echo "::error title=holdout::no pinned age release for $(uname -s) $(uname -m)" >&2
    exit 1
    ;;
esac

folder=$1
mkdir -p "$folder"
archive="$folder/age-$version-$platform.tar.gz"
curl --fail --silent --show-error --location --proto '=https' --tlsv1.2 --retry 3 \
  --max-time 300 --output "$archive" \
  "https://github.com/FiloSottile/age/releases/download/$version/age-$version-$platform.tar.gz"
if command -v sha256sum >/dev/null; then
  actual=$(sha256sum "$archive")
else
  actual=$(shasum -a 256 "$archive")
fi
if [[ ${actual%% *} != "$sha256" ]]; then
  echo "::error title=holdout::age-$version-$platform.tar.gz does not match its pinned SHA-256" >&2
  exit 1
fi
tar -xzf "$archive" -C "$folder" --strip-components=1 age/age age/age-keygen
rm "$archive"
