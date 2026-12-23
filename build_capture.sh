#!/bin/bash
set -eu
app="$HOME/Applications/Mac Pilot Capture.app"
mkdir -p "$app/Contents/MacOS"
cat > "$app/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>local.macpilot.capture</string>
<key>CFBundleName</key><string>Mac Pilot Capture</string>
<key>CFBundleExecutable</key><string>Capture</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleVersion</key><string>3</string>
<key>LSUIElement</key><true/>
<key>NSScreenCaptureUsageDescription</key><string>按你的指令截取主屏幕或指定窗口的单张图片，供本人在 Lark 审阅。</string>
</dict></plist>
PLIST
swiftc -parse-as-library Capture.swift -o "$app/Contents/MacOS/Capture"
codesign --force --sign "${SIGN_IDENTITY:--}" "$app"
codesign --verify --strict "$app"
