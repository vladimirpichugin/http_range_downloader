# -*- mode: python ; coding: utf-8 -*-

# Extract Python modules into this process's temporary directory at startup.
# Late imports must not reopen an EXE that may have been replaced by an update.
a = Analysis(["app.py"], datas=[("resources", "resources")], noarchive=True)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, a.binaries, a.datas, [],
    name="AsyncDownload",
    console=False,
    icon="resources/download.ico",
    upx=False,
)
