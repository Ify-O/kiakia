#!/usr/bin/env bash
# Builds Kia.app: the desktop assistant with the cartoon-girl icon (macOS).
#
#   ./desktop/make-kia-app.sh
#
# Puts Kia.app in ~/Applications and an alias on your Desktop. Drag either one to the Dock to pin it.
# Clicking Kia starts Kiakia in a Terminal window if it isn't running (./scripts/start.sh),
# then opens Kia in her own window (Chrome app window, or your browser if there's no Chrome).
# Run this script again after moving the kiakia folder.
set -euo pipefail
cd "$(dirname "$0")/.."
KIAKIA_DIR="$PWD"
APP="$HOME/Applications/Kia.app"
CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

say()  { printf "\033[1m%s\033[0m\n" "$*"; }
fail() { printf "\033[31m✖ %s\033[0m\n" "$*" >&2; exit 1; }

[[ "$(uname)" == "Darwin" ]] || fail "Kia.app is for macOS."
for tool in uv npm docker; do command -v "$tool" >/dev/null || fail "$tool is not on your PATH (open a new terminal first)."; done

# Apps opened from the Dock don't get your terminal's PATH, so remember where the tools are now.
TOOL_PATH="$(for t in uv npm docker colima; do command -v "$t" >/dev/null && dirname "$(command -v "$t")"; done | awk '!seen[$0]++' | paste -sd: -)"

say "▶ Building $APP …"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"

# --- Icon: web/public/kia.svg -> kia.icns (rendered by headless Chrome, sized by sips) ---
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
if [[ -x "$CHROME" ]]; then
  printf '<html><body style="margin:0;background:transparent"><img src="file://%s/web/public/kia.svg" width="1024" height="1024"></body></html>' \
    "$KIAKIA_DIR" > "$work/icon.html"
  "$CHROME" --headless=new --disable-gpu --hide-scrollbars --default-background-color=00000000 \
    --window-size=1024,1024 --screenshot="$work/kia-1024.png" "file://$work/icon.html" >/dev/null 2>&1 || true
fi
if [[ -s "$work/kia-1024.png" ]]; then
  mkdir "$work/kia.iconset"
  for size in 16 32 128 256 512; do
    sips -z $size $size "$work/kia-1024.png" --out "$work/kia.iconset/icon_${size}x${size}.png" >/dev/null
    double=$((size * 2))
    sips -z $double $double "$work/kia-1024.png" --out "$work/kia.iconset/icon_${size}x${size}@2x.png" >/dev/null
  done
  iconutil -c icns "$work/kia.iconset" -o "$APP/Contents/Resources/kia.icns"
else
  echo "  (Couldn't draw the icon without Google Chrome: Kia gets the default app icon.)"
fi

cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>Kia</string>
  <key>CFBundleDisplayName</key><string>Kia</string>
  <key>CFBundleIdentifier</key><string>com.kiakia.kia</string>
  <key>CFBundleVersion</key><string>1.0</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleExecutable</key><string>kia</string>
  <key>CFBundleIconFile</key><string>kia</string>
  <key>LSMinimumSystemVersion</key><string>11.0</string>
</dict>
</plist>
PLIST

# --- What runs when you click Kia ---
cat > "$APP/Contents/MacOS/kia" <<SCRIPT
#!/bin/bash
# Kia: start Kiakia if needed, then open the assistant window. Built by desktop/make-kia-app.sh.
export PATH="$TOOL_PATH:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
KIAKIA_DIR="$KIAKIA_DIR"
URL="http://localhost:5173/#kia"
CHROME="/Applications/Google Chrome.app"

up() { curl -sf -o /dev/null http://localhost:8000/health && curl -s -o /dev/null http://localhost:5173/; }
notify() { osascript -e "display notification \"\$1\" with title \"Kia\"" >/dev/null 2>&1 || true; }

if ! up; then
  # macOS doesn't let a new app like Kia open files in ~/Documents, so Terminal starts Kiakia
  # (macOS asks once: allow "Kia" to control "Terminal"). That window shows Kiakia running.
  notify "Starting Kiakia in Terminal… (about 20 seconds)"
  osascript -e "tell application \"Terminal\" to do script \"cd '\$KIAKIA_DIR' && ./scripts/start.sh\"" >/dev/null 2>&1
  for _ in \$(seq 1 120); do up && break; sleep 1; done
  if ! up; then
    osascript -e "display alert \"Kia couldn't start Kiakia\" message \"Look at the Terminal window for the reason, or run ./scripts/start.sh yourself, then open Kia again.\"" >/dev/null 2>&1
    exit 1
  fi
fi

if [[ -d "\$CHROME" ]]; then
  open -na "\$CHROME" --args --app="\$URL" --window-size=480,820
else
  open "\$URL"
fi
SCRIPT
chmod +x "$APP/Contents/MacOS/kia"
touch "$APP"  # make Finder pick up the new icon

# --- An alias on the Desktop ---
rm -f "$HOME/Desktop/Kia"
osascript -e "tell application \"Finder\" to make alias file to (POSIX file \"$APP\") at (path to desktop folder)" \
  -e "tell application \"Finder\" to set name of result to \"Kia\"" >/dev/null 2>&1 \
  || ln -sf "$APP" "$HOME/Desktop/Kia"

say "✓ Kia is ready: double-click Kia on your Desktop. Drag it to the Dock to pin it."
echo "  If Kiakia isn't running, Kia starts it in a Terminal window (macOS asks once to allow that)."
echo "  Closing Kia's window leaves Kiakia running. To stop it: Ctrl+C in that Terminal window."
