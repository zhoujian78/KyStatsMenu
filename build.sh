#!/bin/sh
# 一键构建 kystatsmenu Debian 包
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
cd "$ROOT"

PKG="$ROOT/pkg/kystatsmenu"
VERSION=$(awk '/^Version:/ {print $2}' "$PKG/DEBIAN/control")
OUT="$ROOT/kystatsmenu_${VERSION}_all.deb"

echo "==> 构建 kystatsmenu $VERSION"

# 1. 同步顶层主程序（唯一源码）
mkdir -p "$PKG/usr/share/kystatsmenu"
cp "$ROOT/ukui-statmon.py" "$PKG/usr/share/kystatsmenu/kystatsmenu.py"

# 2. 清理打包树里的 Python 缓存
find "$PKG" -name '__pycache__' -type d -prune -exec rm -rf {} +

# 3. 从源文本生成 changelog / manpage（-n 不记录时间戳，保证可复现）
mkdir -p "$PKG/usr/share/doc/kystatsmenu" "$PKG/usr/share/man/man1"
gzip -9 -n -c "$ROOT/packaging/changelog.Debian" \
    > "$PKG/usr/share/doc/kystatsmenu/changelog.Debian.gz"
gzip -9 -n -c "$ROOT/packaging/kystatsmenu.1" \
    > "$PKG/usr/share/man/man1/kystatsmenu.1.gz"
rm -f "$PKG/usr/share/doc/kystatsmenu/changelog"

# 4. 规范权限（Debian 标准：目录 755、普通文件 644、脚本 755）
find "$PKG" -type d -exec chmod 755 {} +
find "$PKG" -type f -exec chmod 644 {} +
chmod 755 "$PKG/DEBIAN/postinst" "$PKG/DEBIAN/prerm" "$PKG/DEBIAN/postrm" \
          "$PKG/usr/bin/kystatsmenu"

# 5. 生成 md5sums（仅数据文件，不含 DEBIAN/）
(cd "$PKG" && find usr etc -type f -print0 | sort -z | xargs -0 md5sum > DEBIAN/md5sums)

# 6. 构建；优先强制 root:root 所有者，无该选项时退回 fakeroot
if dpkg-deb --help 2>&1 | grep -q -- '--root-owner-group'; then
    dpkg-deb --root-owner-group -b "$PKG" "$OUT"
elif command -v fakeroot >/dev/null 2>&1; then
    fakeroot dpkg-deb -b "$PKG" "$OUT"
else
    dpkg-deb -b "$PKG" "$OUT"
fi

echo "==> 已生成 $OUT"
dpkg-deb -I "$OUT" | head -12
