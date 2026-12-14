#!/usr/bin/env bash
# One-time setup of the laptop (macOS) for the cross-machine measurements.
#
#   bash setup/setup_macos.sh
#
# Needs Homebrew and an Android SDK (the one Android Studio installed is fine).
set -euo pipefail
KIT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if ! /usr/libexec/java_home -v 21 2>/dev/null | grep -qi "temurin"; then
  if command -v brew >/dev/null 2>&1; then
    echo "Installing Temurin JDK 21 with Homebrew"
    brew install --cask temurin@21
  else
    echo "Install Temurin JDK 21 first (https://adoptium.net), then run this script again." >&2
    exit 1
  fi
fi
JAVA21="$(/usr/libexec/java_home -v 21)"
echo "JDK 21: $JAVA21"

SDK="${ANDROID_HOME:-$HOME/Library/Android/sdk}"
[ -d "$SDK" ] || { echo "No Android SDK at $SDK. Set ANDROID_HOME and run again." >&2; exit 1; }

mkdir -p "$KIT/work"
[ -x "$KIT/work/venv/bin/python" ] || python3 -m venv "$KIT/work/venv"
"$KIT/work/venv/bin/pip" install --quiet --upgrade pip
"$KIT/work/venv/bin/pip" install --quiet -r "$KIT/analysis/requirements.txt"

cd "$KIT"
./lab init --machine laptop --java-home "$JAVA21" --android-home "$SDK"

cat <<'EOF'

Setup finished. Before every laptop session:

  - plug the laptop in and close Android Studio, emulators and other heavy apps
  - then:   ./lab pilot      (first time only)
            ./lab run        (the kit keeps the Mac awake while it runs)

EOF
