#!/bin/sh
# install.sh: set up the `tv` command for the current user (Linux with systemd).
# Files are linked from this folder, not copied, so keep the folder where it is. Safe to run again.
set -eu
REPO=$(cd "$(dirname "$0")" && pwd)
D="${TVREMOTE_HOME:-$HOME/.local/share/tvremote}"
BIN="$HOME/.local/bin"
UNITS="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
CERTS_URL=https://raw.githubusercontent.com/tombabolewski/vidaa-control/main/vidaa/certs

mkdir -p "$D/certs" "$D/eyes" "$BIN" "$UNITS"

echo "Python environment..."
[ -x "$D/venv/bin/python" ] || python3 -m venv "$D/venv"
"$D/venv/bin/pip" install -q -r "$REPO/requirements.txt"

echo "Client certificate..."
# The TV only talks to clients that show the VIDAA phone app's certificate. It is downloaded from the
# vidaa-control project (MIT) rather than kept in this repo.
for f in vidaa_client.pem vidaa_client.key; do
    [ -s "$D/certs/$f" ] || curl -fsSL -o "$D/certs/$f" "$CERTS_URL/$f"
done
chmod 600 "$D/certs/vidaa_client.key"

echo "Linking the code..."
ln -sfn "$REPO/tvremote.py" "$D/tvremote.py"
ln -sfn "$REPO/tools/look.sh" "$D/look.sh"
ln -sfn "$REPO/tools/tvcam.sh" "$D/tvcam.sh"
ln -sfn "$REPO/eyes/server.py" "$D/eyes/server.py"
ln -sfn "$REPO/eyes/index.html" "$D/eyes/index.html"
ln -sfn "$REPO/bin/tv" "$BIN/tv"
ln -sfn "$REPO/bin/tv-remote-window" "$BIN/tv-remote-window"
install -m 644 "$REPO/systemd/tvremote.service" "$REPO/systemd/tveyes.service" "$UNITS/"
systemctl --user daemon-reload

if [ ! -s "$D/eyes/key.pem" ]; then
    echo "Certificate for the TV eyes phone page..."
    openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=tv-eyes" \
        -keyout "$D/eyes/key.pem" -out "$D/eyes/cert.pem" 2>/dev/null
    chmod 600 "$D/eyes/key.pem"
fi

echo
if [ -s "$D/state.json" ]; then
    echo "Done. Already paired: try \`tv status\`."
else
    echo "Done. Next:"
    echo "  tv setup <TV-IP>   (TV: Settings > Connection > Network Information shows it)"
    echo "  tv pair            (type the 4-digit code the TV shows)"
fi
case ":$PATH:" in *":$BIN:"* | *":$BIN/:"*) ;; *) echo "Note: add $BIN to your PATH." ;; esac
