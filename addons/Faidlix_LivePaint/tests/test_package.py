# 功能：驗證本機 ZIP、檔案完整性和隔離安裝的啟用與停用。
# 用法：在外掛資料夾以 Python 執行 tests/test_package.py，第一個參數為 Blender 執行檔。
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

root=Path(__file__).resolve().parents[1]
archive=root.parents[1]/"repository"/"faidlix_live_paint-0.1.1.zip"
with zipfile.ZipFile(archive) as z:
    assert set(z.namelist())=={'README.md','__init__.py','atlas.py','preview.py','bake.py','worker.py','blender_manifest.toml'}
    for name in z.namelist():
        assert z.read(name).replace(b'\r\n',b'\n')==(root/name).read_bytes().replace(b'\r\n',b'\n'),name

probe="""
import bpy, addon_utils
from pathlib import Path
import os
pkg="bl_ext.user_default.faidlix_live_paint"
assert addon_utils.check(pkg)[1]
mod=__import__(pkg,fromlist=['*'])
print('Isolated package',mod.__file__,os.environ['BLENDER_USER_EXTENSIONS'])
assert Path(mod.__file__).parents[2].samefile(os.environ['BLENDER_USER_EXTENSIONS'])
bpy.context.scene.faidlix_lp.size='256'
assert bpy.ops.faidlix.live_paint(action='START')=={'FINISHED'}
assert bpy.context.object.faidlix_lp.layer=="UV4"
assert bpy.context.object.faidlix_lp.work
assert bpy.ops.preferences.addon_disable(module=pkg)=={'FINISHED'}
assert not hasattr(bpy.types.Object,'faidlix_lp')
assert not bpy.app.timers.is_registered(mod.tick)
print("ZIP_INSTALL_ENABLE_DISABLE_PASS")
"""
with tempfile.TemporaryDirectory(prefix='FLP-Test-') as folder:
    env=os.environ.copy()
    env['BLENDER_USER_RESOURCES']=folder
    for kind in ('CONFIG','SCRIPTS','EXTENSIONS','DATAFILES'):
        path=Path(folder)/kind.lower()
        path.mkdir()
        env['BLENDER_USER_'+kind]=str(path)
    cmd=[sys.argv[1],"--background","--offline-mode","--disable-autoexec"]
    subprocess.run(cmd+['--command','extension','install-file','-r','user_default','-e',str(archive)],env=env,check=True)
    subprocess.run(cmd+['--python-exit-code','1','--python-expr',probe],env=env,check=True)
