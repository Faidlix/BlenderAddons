# 功能：在獨立 Blender 5.2 程序驗證工作圖與貼圖轉換。用法：--background --factory-startup --python tests/test_live.py
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import bpy
import numpy as np
from Faidlix_LivePaint import bake as b, atlas as a

ctx = bpy.context
bpy.ops.mesh.primitive_plane_add()
obj = ctx.object
mesh = obj.data
mat = bpy.data.materials.new("Original")
mat.use_nodes = True
b.shader(mat).inputs[b.BASE].default_value = (0.8,0.05,0.15,1)
mesh.materials.append(mat)
uv, m = a.layout(np.array([4]), 64)
a.set_uv(mesh, 'UV4', uv)
im = b.image('test',64,b.BASE)
b.bake(mesh,[mat],'UVMap','UV4',im,b.BASE,m)
print('RESULT',b.pixels(im)[32,32])
assert np.allclose(b.pixels(im)[32,32,:3], [.8,.05,.15], atol=.005)

import Faidlix_LivePaint as lp
lp.register()
s = obj.faidlix_lp
cfg = ctx.scene.faidlix_lp
lp.tick()
lp.start(obj,256)
print("WORK",s.layer, b.pixels(b.maps(s.work)[b.BASE])[128,128])
assert s.work and s.original[0].mat == mat
assert s.original_uv == 'UVMap'
base = b.maps(s.work)[b.BASE]
arr = b.pixels(base)
assert np.allclose(arr[2,2,:3],[.8,.05,.15],atol=.002)
arr[:,:,:3] = 0
arr[:,:128,0]=1
arr[:,128:,2]=1
b.write(base,arr)
bpy.ops.object.mode_set(mode='EDIT')
bpy.ops.mesh.select_all(action='SELECT')
bpy.ops.mesh.subdivide(number_cuts=1)
bpy.ops.object.mode_set(mode='OBJECT')
assert lp.changed(obj)
lp.synchronize(obj)
assert not lp.changed(obj)
cfg.output_size='256'
out = lp.export(obj, cfg)
data=b.pixels(b.maps(out)[b.BASE])
print("EXPORT",data[100,64],data[100,192])
assert data[100,64,0]>.95 and data[100,192,2]>.95
cfg.mode='HYBRID'
lp.relief(obj,cfg)
lp.relief(obj,cfg)
print("MODS",list(obj.modifiers))
assert len(obj.modifiers)==2
cfg.mode='NORMAL'
lp.relief(obj,cfg)
assert not obj.modifiers
lp.paint(ctx,obj,b.HEIGHT,cfg)
print("brush",ctx.tool_settings.image_paint.brush)
bpy.ops.object.mode_set(mode='OBJECT')

import time
def flush():
    end = time.monotonic()+80
    while lp._job:
        assert time.monotonic()<end
        time.sleep(.2)
        lp.collect()
bpy.ops.object.mode_set(mode='EDIT')
bpy.ops.mesh.select_all(action='SELECT')
bpy.ops.mesh.subdivide(number_cuts=1)
bpy.ops.object.mode_set(mode='OBJECT')
lp.enqueue(obj,0)
lp.tick()
assert lp._job
arr=b.pixels(base)
arr[0,0,0]=.4
b.write(base,arr)
flush()
print(s.message)
assert lp.changed(obj) and '捨棄' in s.message
lp.launch(obj)
flush()
print(s.message)
assert not lp.changed(obj)
lp.unregister()
print('LIVE_PAINT_PASS')
