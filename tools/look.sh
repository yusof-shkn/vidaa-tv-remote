#!/bin/sh
# look.sh [keys...]: press keys on the TV, wait for the screen to settle, then save a fresh camera picture
# (shrunk to 1280 px so it is quick to read) and print its path. Needs the TV eyes camera running
# (tveyes service + phone page, or tvcam.sh start). OUT=path.jpg picks where the picture goes.
DIR="${XDG_RUNTIME_DIR:-/tmp}/tvcam"
OUT="${OUT:-$DIR/look.jpg}"
HERE="$(dirname "$(readlink -f "$0")")"
for k in "$@"; do tv key "$k" || exit 1; sleep 0.45; done
sleep 1.2
"$HERE/tvcam.sh" snap "$DIR/look-full.jpg" >/dev/null || { echo "no fresh camera picture: is TV eyes running?"; exit 1; }
python3 - "$DIR/look-full.jpg" "$OUT" <<'EOF' 2>/dev/null || cp "$DIR/look-full.jpg" "$OUT"
import sys
from PIL import Image
im = Image.open(sys.argv[1])
im.thumbnail((1280, 1280))
im.save(sys.argv[2], quality=85)
EOF
echo "$OUT"
