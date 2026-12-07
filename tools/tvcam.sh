#!/bin/bash
# A phone camera pointed at the TV, so you (or Claude) can see the screen from the computer.
# The newest frame is always $XDG_RUNTIME_DIR/tvcam/latest.jpg. Two ways to fill it:
#   any phone: the tveyes service (eyes/server.py); open its page on the phone and tap Start camera
#   Android:   tvcam.sh start, below (scrcpy streams the back camera; ffmpeg keeps the newest frame)
#   tvcam.sh start [serial]   Android only: start streaming (phone on USB or adb over Wi-Fi)
#   tvcam.sh snap [out.jpg]   copy a frame taken after this call (waits for a fresh one; works for both)
#   tvcam.sh stop
DIR="${XDG_RUNTIME_DIR:-/tmp}/tvcam"
mkdir -p "$DIR"
case "$1" in
start)
    "$0" stop >/dev/null 2>&1
    serial=${2:-$(adb devices | awk 'NR>1 && $2=="device"{print $1; exit}')}
    [ -n "$serial" ] || { echo "no phone connected over adb"; exit 1; }
    rm -f "$DIR/cam.mkv" "$DIR/latest.jpg"
    mkfifo "$DIR/cam.mkv"
    # 2 frames a second is plenty to read a TV menu
    setsid ffmpeg -loglevel error -fflags nobuffer -i "$DIR/cam.mkv" -vf fps=2 -q:v 3 -update 1 -y \
        "$DIR/latest.jpg" >"$DIR/ffmpeg.log" 2>&1 < /dev/null &
    echo $! >"$DIR/ffmpeg.pid"
    setsid scrcpy -s "$serial" --video-source=camera --camera-facing=back --camera-size=1920x1080 \
        --no-audio --no-playback --no-window --record="$DIR/cam.mkv" --record-format=mkv \
        >"$DIR/scrcpy.log" 2>&1 < /dev/null &
    echo $! >"$DIR/scrcpy.pid"
    for _ in $(seq 1 40); do [ -s "$DIR/latest.jpg" ] && { echo "camera streaming"; exit 0; }; sleep 0.5; done
    echo "no frames yet; logs:"; tail -5 "$DIR/scrcpy.log" "$DIR/ffmpeg.log"; exit 1
    ;;
snap)
    out=${2:-$DIR/snap.jpg}
    before=$(stat -c %Y.%N "$DIR/latest.jpg" 2>/dev/null)
    for _ in $(seq 1 20); do
        sleep 0.3
        now=$(stat -c %Y.%N "$DIR/latest.jpg" 2>/dev/null)
        [ -n "$now" ] && [ "$now" != "$before" ] && { cp "$DIR/latest.jpg" "$out"; echo "$out"; exit 0; }
    done
    echo "no fresh frame (is the camera running? $0 start)"; exit 1
    ;;
stop)
    for p in scrcpy ffmpeg; do [ -f "$DIR/$p.pid" ] && kill "$(cat "$DIR/$p.pid")" 2>/dev/null; rm -f "$DIR/$p.pid"; done
    rm -f "$DIR/cam.mkv"; echo stopped
    ;;
*) sed -n 2,8p "$0"; exit 1 ;;
esac
