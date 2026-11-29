#!/bin/bash
# Build dist/ccmon-netmon.tar.gz: the bundle you scp to a Pi.
# On the Pi:  tar xzf ccmon-netmon.tar.gz && cd ccmon && sudo ./install.sh ...
set -euo pipefail
cd "$(dirname "$0")/.."
rm -rf dist && mkdir -p dist/ccmon
cp -r install.sh README.md ccmon bin systemd etc dist/ccmon/
find dist/ccmon -name __pycache__ -prune -exec rm -rf {} +
chmod +x dist/ccmon/install.sh dist/ccmon/bin/*
VERSION=$(git describe --tags --always --dirty 2>/dev/null || echo dev)
echo "$VERSION" > dist/ccmon/VERSION
tar -czf dist/ccmon-netmon.tar.gz -C dist ccmon
rm -rf dist/ccmon
echo "Built dist/ccmon-netmon.tar.gz ($VERSION)"
