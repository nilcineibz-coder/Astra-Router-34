# Windows x64 CPU distribution. Run from the project root.
from PyInstaller.utils.hooks import collect_all

data = [('weaveengine/io/kicad_worker.py','weaveengine/io')]
libs = []
imports = ['weaveengine._core', 'graphlib', 'scipy.sparse.csgraph', 'scipy.spatial', 'PySide6.QtOpenGL',
           'PySide6.QtOpenGLWidgets','scipy.spatial._qhull']
for package in ('numba', 'llvmlite', 'shapely'):
    datas, binaries, hidden = collect_all(package, include_py_files=False,
        filter_submodules=lambda name: not any(s in name.split('.') for s in ('tests','testing','cuda','cuda_tests')))
    data.extend(datas)
    libs.extend(binaries)
    imports.extend(hidden)
a = Analysis(['main.py'], datas=data, binaries=libs, hiddenimports=imports,
    runtime_hooks=['astra41_runtime.py'],
    excludes=['triangle','tkinter','matplotlib','IPython','pytest','cupy','cupy_backends','PySide6.QtWebEngineCore',
              'PySide6.QtQml','PySide6.QtQuick','PySide6.Qt3DCore','PySide6.QtMultimedia','PySide6.QtPdf'])
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name='Astra41', console=False, upx=False, icon='assets/WeaveEngine.ico')
coll = COLLECT(exe, a.binaries, a.datas, name='Astra41', upx=False)
