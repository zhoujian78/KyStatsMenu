#!/bin/sh
# 构建独立的 UKUI 4.21 原生面板扩展包。
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
version=$(awk '/^Version:/ {print $2}' "$ROOT/pkg/kystatsmenu/DEBIAN/control")
arch=$(dpkg --print-architecture)
output="${1:-$ROOT/kystatsmenu-panel_${version}_${arch}.deb}"
widget="$stage/package/usr/share/ukui/widgets/org.ukui.statmon"

mkdir -p "$stage/package/DEBIAN" "$widget"
cp -R "$ROOT/panel/." "$widget/"
qt_libdir=$(PKG_CONFIG_SYSROOT_DIR= pkg-config --variable=libdir Qt5Core)
qml_dir="$stage/package$qt_libdir/qt5/qml/Org/Ukui"
mkdir -p "$qml_dir"
bridge="$qml_dir/Statmon"
mv "$widget/ui/bridge" "$bridge"
moc="${QT_MOC:-/usr/lib/qt5/bin/moc}"
"$moc" $(pkg-config --cflags-only-I Qt5Qml Qt5DBus) "$bridge/bridge.cpp" -o "$bridge/bridge.moc"
# pkg-config 输出的是多个编译和链接选项。
${CXX:-c++} -std=c++17 -O2 -fPIC -shared $(pkg-config --cflags Qt5Qml Qt5DBus) \
    "$bridge/bridge.cpp" -o "$bridge/libstatmonbridge.so" $(pkg-config --libs Qt5Qml Qt5DBus)
rm "$bridge/bridge.cpp" "$bridge/bridge.moc"

cat > "$stage/package/DEBIAN/control" <<CONTROL
Package: kystatsmenu-panel
Version: $version
Architecture: $arch
Maintainer: zhoujian <zhoujian@localhost>
Depends: kystatsmenu (>= $version), ukui-panel (>= 4.21), libqt5qml5, libqt5dbus5t64 | libqt5dbus5, qml-module-qtquick-controls2, qml-module-qtquick-layouts
Section: utils
Priority: optional
Description: Native UKUI panel widget for KyStatsMenu
 Displays live system metrics in the UKUI panel.
CONTROL
chmod -R u=rwX,go=rX "$stage/package"
dpkg-deb --root-owner-group -b "$stage/package" "$output"
