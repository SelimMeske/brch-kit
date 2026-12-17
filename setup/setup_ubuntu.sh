#!/usr/bin/env bash
# One-time setup of a fresh Ubuntu 22.04 or 24.04 server for the study.
#
#   bash setup/setup_ubuntu.sh            # run as your normal user; it asks for sudo when needed
#
# Installs: git, tmux, Python, Temurin JDK 21 and 17, the Android SDK command-line tools
# (licences accepted), the Python packages for the analysis, and optionally R with lme4.
# It also switches the CPU to the "performance" governor and stops the automatic system
# updates, the scheduled disk jobs (RAID check, SSD trim) and Ubuntu's smaller periodic jobs,
# so that nothing else works on the machine during measurements.
#
# Safe to run again: every step checks whether it is already done.
set -euo pipefail

KIT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ANDROID_HOME_DIR="${ANDROID_HOME:-$HOME/android-sdk}"
WITH_R="${WITH_R:-1}"
SUDO="sudo"
[ "$(id -u)" = "0" ] && SUDO=""

say() { printf '\n== %s\n' "$*"; }

say "System packages"
$SUDO apt-get update -y
$SUDO DEBIAN_FRONTEND=noninteractive apt-get install -y git unzip zip curl wget ca-certificates gnupg tmux python3 python3-venv python3-pip

say "JDK 21 and 17 (Eclipse Temurin)"
if ! ls /usr/lib/jvm 2>/dev/null | grep -q "temurin-21"; then
  if $SUDO mkdir -p /etc/apt/keyrings \
     && wget -qO- https://packages.adoptium.net/artifactory/api/gpg/key/public | $SUDO gpg --dearmor --yes -o /etc/apt/keyrings/adoptium.gpg \
     && echo "deb [signed-by=/etc/apt/keyrings/adoptium.gpg] https://packages.adoptium.net/artifactory/deb $(. /etc/os-release && echo "$VERSION_CODENAME") main" | $SUDO tee /etc/apt/sources.list.d/adoptium.list >/dev/null \
     && $SUDO apt-get update -y \
     && $SUDO DEBIAN_FRONTEND=noninteractive apt-get install -y temurin-21-jdk temurin-17-jdk; then
    echo "Temurin installed."
  else
    echo "Temurin repository not available; installing Ubuntu's OpenJDK 21 and 17 instead."
    $SUDO DEBIAN_FRONTEND=noninteractive apt-get install -y openjdk-21-jdk-headless openjdk-17-jdk-headless
  fi
fi
JAVA21="$(ls -d /usr/lib/jvm/*21* 2>/dev/null | grep -v '\.jinfo' | head -1 || true)"
[ -n "$JAVA21" ] || { echo "No JDK 21 under /usr/lib/jvm. Install one and run this script again." >&2; exit 1; }
echo "JDK 21: $JAVA21"

say "Android SDK in $ANDROID_HOME_DIR"
SDKMANAGER="$ANDROID_HOME_DIR/cmdline-tools/latest/bin/sdkmanager"
if [ ! -x "$SDKMANAGER" ]; then
  mkdir -p "$ANDROID_HOME_DIR/cmdline-tools"
  TMPZIP="$(mktemp --suffix=.zip)"
  OK=0
  # Google changes the file name with every release; the first name is the current scheme.
  for name in commandlinetools-linux_latest.zip commandlinetools-linux-13114758_latest.zip commandlinetools-linux-11076708_latest.zip; do
    if curl -fsSL -o "$TMPZIP" "https://dl.google.com/android/repository/$name" && unzip -tq "$TMPZIP" >/dev/null 2>&1; then OK=1; echo "Downloaded $name"; break; fi
  done
  if [ "$OK" = "1" ]; then
    rm -rf "$ANDROID_HOME_DIR/cmdline-tools/latest" "$ANDROID_HOME_DIR/cmdline-tools/cmdline-tools"
    unzip -q "$TMPZIP" -d "$ANDROID_HOME_DIR/cmdline-tools"
    mv "$ANDROID_HOME_DIR/cmdline-tools/cmdline-tools" "$ANDROID_HOME_DIR/cmdline-tools/latest"
  else
    echo "Could not download the command-line tools automatically."
    echo "Download 'Command line tools only' for Linux from https://developer.android.com/studio ,"
    echo "unzip it so that $SDKMANAGER exists, then run this script again."
    rm -f "$TMPZIP"
    exit 1
  fi
  rm -f "$TMPZIP"
fi
export JAVA_HOME="$JAVA21" ANDROID_HOME="$ANDROID_HOME_DIR"
yes | "$SDKMANAGER" --sdk_root="$ANDROID_HOME_DIR" --licenses >/dev/null || true
"$SDKMANAGER" --sdk_root="$ANDROID_HOME_DIR" "platform-tools" >/dev/null
echo "Licences accepted. The Android Gradle plugin downloads the platforms and build tools each project needs."

say "Python packages for the analysis (in work/venv)"
mkdir -p "$KIT/work"
[ -x "$KIT/work/venv/bin/python" ] || python3 -m venv "$KIT/work/venv"
"$KIT/work/venv/bin/pip" install --quiet --upgrade pip
"$KIT/work/venv/bin/pip" install --quiet -r "$KIT/analysis/requirements.txt"

if [ "$WITH_R" = "1" ]; then
  say "R with lme4 (for analysis/rq3_mixed_models.R; skip with WITH_R=0)"
  $SUDO DEBIAN_FRONTEND=noninteractive apt-get install -y r-base-core r-cran-lme4 r-cran-lmertest || echo "R was not installed; the Python analysis still works."
fi

say "Quiet machine"
# Fixed CPU frequency policy, if the machine exposes one.
if ls /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor >/dev/null 2>&1; then
  for g in /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor; do echo performance | $SUDO tee "$g" >/dev/null || true; done
  echo "CPU governor: $(cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor) (reset after a reboot; run this script again)"
else
  echo "No CPU frequency control visible (normal on some servers and on virtual machines)."
fi
# No automatic package updates in the middle of a measurement. Undo with: systemctl enable --now <unit>
for unit in apt-daily.timer apt-daily-upgrade.timer unattended-upgrades.service; do
  $SUDO systemctl disable --now "$unit" >/dev/null 2>&1 || true
done
echo "Automatic updates stopped (apt-daily timers, unattended-upgrades)."
# Background disk work that would land in the middle of a session: the monthly software-RAID
# check (reads both drives for hours; mdcheck_continue resumes it) and the weekly SSD trim.
# Units that do not exist on this machine are skipped. Undo with: systemctl enable --now <unit>
for unit in mdcheck_start.timer mdcheck_continue.timer fstrim.timer; do
  $SUDO systemctl disable --now "$unit" >/dev/null 2>&1 || true
done
echo "Scheduled disk jobs stopped (RAID check, SSD trim)."
# Ubuntu's smaller periodic jobs: system statistics every 10 minutes (sysstat), the manual-page
# index, log rotation, message-of-the-day and update-notifier downloads, the filesystem scrub,
# the dpkg database backup, crash reports, snap repair and the Ubuntu Pro status check.
# The drive-fault monitor (mdmonitor-oneshot) stays on. Undo with: systemctl enable --now <unit>
for unit in sysstat-collect.timer sysstat-summary.timer man-db.timer logrotate.timer motd-news.timer \
            update-notifier-download.timer update-notifier-motd.timer e2scrub_all.timer dpkg-db-backup.timer \
            apport-autoreport.timer snapd.snap-repair.timer ua-timer.timer; do
  $SUDO systemctl disable --now "$unit" >/dev/null 2>&1 || true
done
# The cleanup of temporary files is a "static" timer: it cannot be disabled, only masked.
# Undo with: systemctl unmask systemd-tmpfiles-clean.timer && systemctl start systemd-tmpfiles-clean.timer
$SUDO systemctl mask --now systemd-tmpfiles-clean.timer >/dev/null 2>&1 || true
echo "Small periodic jobs stopped (statistics, man-db, log rotation, motd, update notifier, scrub, backups, temp-file cleanup)."

say "Configure the kit"
cd "$KIT"
./lab init --machine "${LAB_MACHINE_NAME:-server}" --java-home "$JAVA21" --android-home "$ANDROID_HOME_DIR"

cat <<EOF

Setup finished. Next:

  tmux new -s lab            # keeps running when your SSH connection drops
  ./lab pilot                # verifies every build configuration and writes the pilot report

EOF
