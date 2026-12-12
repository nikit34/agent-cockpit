#!/bin/sh
set -eu
here=$(cd "$(dirname "$0")" && pwd)
root=$(dirname "$here")
out="$root/dist"
app="$out/Claude Switchboard.app"
rm -rf "$app" "$out/AppIcon.iconset" "$out/make-icon"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources" "$out/AppIcon.iconset"
swiftc -O -swift-version 5 "$here/Switchboard.swift" -o "$app/Contents/MacOS/ClaudeSwitchboard"
swiftc -O -swift-version 5 "$here/make-icon.swift" -o "$out/make-icon"
"$out/make-icon" "$out/AppIcon.iconset"
iconutil -c icns "$out/AppIcon.iconset" -o "$app/Contents/Resources/AppIcon.icns"
cp "$root/switchboard" "$app/Contents/Resources/switchboard"
chmod 755 "$app/Contents/Resources/switchboard"
cp "$here/Info.plist" "$app/Contents/Info.plist"
codesign --force --deep --sign - "$app"
echo "Собрано: $app"
if [ "${1:-}" = "--install" ]; then
    mkdir -p "$HOME/Applications"
    rm -rf "$HOME/Applications/Claude Switchboard.app"
    cp -R "$app" "$HOME/Applications/"
    rm -rf "$app"
    echo "Установлено: $HOME/Applications/Claude Switchboard.app"
fi
