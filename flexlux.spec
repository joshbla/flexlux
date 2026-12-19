# -*- mode: python ; coding: utf-8 -*-
import sys
import os

block_cipher = None


def read_version(init_path):
    """VERSION from flexlux/__init__.py, parsed without importing the package
    (importing it would set up the app's logging)."""
    import ast
    with open(init_path, encoding='utf-8') as f:
        tree = ast.parse(f.read(), init_path)
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == 'VERSION' for t in node.targets):
            return ast.literal_eval(node.value)
    raise SystemExit(f'VERSION not found in {init_path}')


VERSION = read_version(os.path.join(SPECPATH, 'flexlux', '__init__.py'))

# Determine the correct separator for data files based on the platform
if sys.platform.startswith('win'):
    data_separator = ';'
else:
    data_separator = ':'

a = Analysis(
    ['flexlux/__main__.py'],
    pathex=[],
    binaries=[],
    datas=[('assets/icon.png', 'assets')],
    hiddenimports=[
        'screen_brightness_control',
        'flexlux.brightness.mac',
        'flexlux.brightness.mac_keys',
        'flexlux.brightness.sbc_backend',
        'flexlux.gamma.mac',
        'flexlux.gamma.windows',
        'flexlux.gamma.x11',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

# Single-file executable for Windows and Linux
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name='flexlux',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='assets/icon.png' if os.path.exists('assets/icon.png') else None,
)

# Create .app bundle for macOS
if sys.platform == 'darwin':
    app = BUNDLE(
        exe,
        name='flexlux.app',
        icon='assets/icon.png' if os.path.exists('assets/icon.png') else None,
        bundle_identifier='com.flexlux.app',
        version=VERSION,
        info_plist={
            'CFBundleVersion': VERSION,
            'NSHighResolutionCapable': 'True',
            'LSUIElement': '1',  # Hide from dock since it's a menu bar app
        }
    )
