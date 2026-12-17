PYTHON ?= python3
PKG := pkg/kystatsmenu
VERSION := $(shell awk '/^Version:/ {print $$2}' $(PKG)/DEBIAN/control)
DEB := kystatsmenu_$(VERSION)_all.deb

.PHONY: all build check verify clean install help

all: build

build:
	@sh ./build.sh

check:
	@$(PYTHON) -m py_compile ukui-statmon.py && echo "语法检查 OK"

verify: build
	@echo "==> 校验 $(DEB)"
	@dpkg-deb -I $(DEB) >/dev/null && dpkg-deb -c $(DEB) >/dev/null
	@test "$$(dpkg-deb --fsys-tarfile $(DEB) | tar -xOf - ./usr/share/kystatsmenu/kystatsmenu.py | md5sum | cut -d' ' -f1)" \
	    = "$$(md5sum ukui-statmon.py | cut -d' ' -f1)" && echo "包内主程序与源码一致 OK"

clean:
	@find pkg -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
	@rm -rf __pycache__
	@echo "已清理 Python 缓存"

install: build
	@echo "请执行：sudo dpkg -i $(DEB)"

help:
	@echo "目标：build / check / verify / clean / install / help"
