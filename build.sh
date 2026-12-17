#!/bin/zsh
set -eu
cd "$(dirname "$0")"
mkdir -p build
xcrun swiftc -target arm64-apple-macos15.0 -parse-as-library native/*.swift -o build/IndependentAgentWorker
xcrun swiftc -target arm64-apple-macos15.0 -parse-as-library gui/*.swift -o build/IndependentAgent
