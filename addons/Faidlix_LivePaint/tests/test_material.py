# 功能：檢查多材質、法線、重建與儲存接續。用法：乾淨 Blender 背景程序執行本測試。
from pathlib import Path
import sys
import tempfile
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
import bpy
import numpy as np
import Faidlix_LivePaint as lp
from Faidlix_LivePaint import bake as b, atlas as a
lp.register()
ctx=bpy.context
cfg=ctx.scene.faidlix_lp
cfg.output_size='256'
bpy.ops.mesh.primitive_grid_add(x_subdivisions=2,y_subdivisions=1)
o=ctx.object
mesh=o.data
s=o.faidlix_lp
normal=b.image("normal",64,b.NORMAL,(.5,.5,1.))
for i in range(2):
    ma=b.material('original','UVMap',{b.NORMAL:normal})
    node=b.shader(ma)
    node.inputs['Roughness'].default_value=.2+.6*i
    node.inputs[b.BASE].default_value=(i,1-i,.1,1)
    mesh.materials.append(ma)
    mesh.polygons[i].material_index=i
lp.start(o,256)
ims=b.maps(s.work)
assert 'Roughness' in ims and b.NORMAL in ims
print('TRANSFER',[(k,b.pixels(v)[64,64],b.pixels(v)[64,192]) for k,v in ims.items()])
assert abs(b.pixels(ims['Roughness'])[64,64,0]-.2)<.005
assert abs(b.pixels(ims['Roughness'])[64,192,0]-.8)<.005
assert np.allclose(b.pixels(ims[b.NORMAL])[64,64,:3],[.5,.5,1],atol=.01)
arr=b.pixels(ims[b.BASE])
arr[10:20,10:20]=(.13,.45,.42,1)
b.write(ims[b.BASE],arr)
lp.pack_dirty()
assert ims[b.BASE].packed_file
with tempfile.TemporaryDirectory() as tmp:
    name=o.name
    path=str(Path(tmp)/'lp.blend')
    bpy.ops.wm.save_as_mainfile(filepath=path)
    bpy.ops.wm.open_mainfile(filepath=path)
    o=ctx.scene.objects[name]
    s=o.faidlix_lp
    assert s.work and s.snapshot
    print("RELOAD",b.pixels(b.maps(s.work)[b.BASE])[15,15])
    assert abs(b.pixels(b.maps(s.work)[b.BASE])[15,15,1]-.45)<.005
    o.data.uv_layers.remove(o.data.uv_layers[s.layer])
    lp.synchronize(o)
    assert not lp.changed(o)
    im=b.pixels(b.maps(s.work)[b.BASE])
    print('REPROJECT',im[64,64],im[64,192])
    assert im[64,64,1]>.95 and im[64,192,0]>.95
    lp.channel(o,b.HEIGHT)
    mat=lp.export(o,ctx.scene.faidlix_lp)
    assert b.HEIGHT in b.maps(mat) and b.NORMAL in b.maps(mat)
lp.unregister()
print('MULTI_PASS')
