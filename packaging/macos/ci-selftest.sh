#!/bin/sh
# Prova l'app estratta dal DMG su una macchina di CI usa e getta.
# Nasconde Homebrew, così una libreria dimenticata fuori dal pacchetto fa fallire la prova.
set -eu
[ "${CI:-}" = true ] || { echo "Solo per la CI: sposta /opt/homebrew." >&2; exit 1; }
cd "$(dirname "$0")/../.."
work=$(mktemp -d)

hdiutil attach dist/macos/*.dmg -mountpoint "$work/mount" -nobrowse -quiet
cp -R "$work/mount/Traghetto.app" "$work/"
hdiutil detach "$work/mount" -quiet

ssh-keygen -q -t ed25519 -N '' -f "$work/hostkey"
ssh-keygen -q -t ed25519 -N 'prova-ci' -f "$work/client"
cp "$work/client.pub" "$work/authorized_keys"
cat > "$work/sshd_config" <<EOF
Port 22222
ListenAddress 127.0.0.1
HostKey $work/hostkey
AuthorizedKeysFile $work/authorized_keys
PidFile $work/sshd.pid
StrictModes no
UsePAM no
PasswordAuthentication no
KbdInteractiveAuthentication no
Subsystem sftp /usr/libexec/sftp-server
EOF
/usr/sbin/sshd -f "$work/sshd_config" -E "$work/sshd.log"

cleanup() {
    [ -d /opt/homebrew.nascosto ] && sudo mv /opt/homebrew.nascosto /opt/homebrew
    kill "$(cat "$work/sshd.pid")" 2>/dev/null || cat "$work/sshd.log"
}
trap cleanup EXIT
sudo mv /opt/homebrew /opt/homebrew.nascosto

TRAGHETTO_SELFTEST_PASSPHRASE=prova-ci \
TRAGHETTO_SELFTEST_SITE="{\"host\": \"127.0.0.1\", \"port\": 22222, \"user\": \"$(id -un)\", \"key_file\": \"$work/client\", \"options\": \"-o UserKnownHostsFile=$work/known -o IdentitiesOnly=yes -o IdentityAgent=none\"}" \
    "$work/Traghetto.app/Contents/MacOS/Traghetto" --selftest
