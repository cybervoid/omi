#!/usr/bin/env bash
# Compile the supplied engine itself; no Android SDK, AAR, or device required.
set -euo pipefail
if [[ $# != 1 || ! -f $1 ]]; then
  echo "Usage: bash $0 /path/to/FlautoRecorderEngine.java" >&2
  exit 2
fi
here=$(cd "$(dirname "$0")" && pwd)
classes=$(mktemp -d)
trap 'rm -rf "$classes"' EXIT
java -m jdk.compiler/com.sun.tools.javac.Main -classpath "$classes" -d "$classes" \
  "$1" "$here"/*.java "$here"/android/*/*.java "$here"/android/media/audiofx/*.java
java -ea -cp "$classes" xyz.canardoux.TauEngine.RecorderTest
