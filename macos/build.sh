#!/bin/sh
set -eu
here=$(cd "$(dirname "$0")" && pwd)
root=$(dirname "$here")
out="$root/dist"
app="$out/Claude Switchboard.app"
mode="${1:-}"
rm -rf "$app" "$out/AppIcon.iconset" "$out/make-icon" "$out/dmg"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources" "$out/AppIcon.iconset"
if [ "$mode" = "--dmg" ]; then
    for arch in arm64 x86_64; do
        swiftc -O -swift-version 5 -target "$arch-apple-macos13" "$here/Switchboard.swift" -o "$out/ClaudeSwitchboard-$arch"
    done
    lipo -create "$out/ClaudeSwitchboard-arm64" "$out/ClaudeSwitchboard-x86_64" -output "$app/Contents/MacOS/ClaudeSwitchboard"
    rm -f "$out/ClaudeSwitchboard-arm64" "$out/ClaudeSwitchboard-x86_64"
else
    swiftc -O -swift-version 5 "$here/Switchboard.swift" -o "$app/Contents/MacOS/ClaudeSwitchboard"
fi
swiftc -O -swift-version 5 "$here/make-icon.swift" -o "$out/make-icon"
"$out/make-icon" "$out/AppIcon.iconset"
iconutil -c icns "$out/AppIcon.iconset" -o "$app/Contents/Resources/AppIcon.icns"
cp "$root/switchboard" "$app/Contents/Resources/switchboard"
chmod 755 "$app/Contents/Resources/switchboard"
cp "$here/Info.plist" "$app/Contents/Info.plist"
codesign --force --deep --sign - "$app"
echo "Собрано: $app"
if [ "$mode" = "--install" ]; then
    mkdir -p "$HOME/Applications"
    rm -rf "$HOME/Applications/Claude Switchboard.app"
    cp -R "$app" "$HOME/Applications/"
    rm -rf "$app"
    echo "Установлено: $HOME/Applications/Claude Switchboard.app"
fi
if [ "$mode" = "--dmg" ]; then
    stage="$out/dmg"
    image="$out/Claude-Switchboard.dmg"
    mkdir -p "$stage"
    cp -R "$app" "$stage/"
    ln -s /Applications "$stage/Applications"
    rm -f "$image"
    hdiutil create -volname "Claude Switchboard" -srcfolder "$stage" -fs HFS+ -format UDZO -ov "$image" >/dev/null
    rm -rf "$stage"
    echo "Образ: $image"
fi
