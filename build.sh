#!/bin/sh
# Build release binaries into dist/. Usage: ./build.sh [version]
set -eu
VERSION="${1:-$(git describe --tags --always --dirty 2>/dev/null || echo dev)}"
export CGO_ENABLED=0
rm -rf dist && mkdir dist
for target in windows/amd64 windows/arm64 darwin/arm64 darwin/amd64 linux/amd64 linux/arm64; do
  os="${target%/*}"; arch="${target#*/}"; ext=""
  [ "$os" = windows ] && ext=".exe"
  GOOS="$os" GOARCH="$arch" go build -trimpath -ldflags "-s -w -X main.version=$VERSION" \
    -o "dist/loe-power-$os-$arch$ext" .
done
(cd dist && sha256sum * > SHA256SUMS)
ls -l dist
