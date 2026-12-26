# Ricetta PyInstaller per Traghetto.app (Python, GTK 4 e libadwaita inclusi).
import os
import re

root = os.path.abspath(os.path.join(SPECPATH, "..", ".."))
with open(os.path.join(root, "traghetto", "__init__.py"), encoding="utf-8") as handle:
    version = re.search(r'__version__ = "([^"]+)"', handle.read()).group(1)

a = Analysis(
    [os.path.join(SPECPATH, "launcher.py")],
    pathex=[root],
    hiddenimports=["gi.repository.Adw", "gi.repository.Graphene"],
    hooksconfig={"gi": {
        "module-versions": {"Gtk": "4.0", "Gdk": "4.0"},
        "icons": ["Adwaita"],
        "themes": ["Adwaita"],
        "languages": ["it", "en_GB"],
    }},
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, exclude_binaries=True, name="Traghetto", console=False)
collected = COLLECT(exe, a.binaries, a.datas, name="Traghetto")
app = BUNDLE(
    collected,
    name="Traghetto.app",
    icon=os.environ.get("TRAGHETTO_ICON"),
    bundle_identifier="io.github.traghetto.Traghetto",
    version=version,
    info_plist={"NSHighResolutionCapable": True},
)
