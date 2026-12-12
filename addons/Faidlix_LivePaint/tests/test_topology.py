# 功能：驗證真實面翻轉、體素重建、事件佇列與輸出。用法：隔離 Blender 背景程序執行本檔。
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
import bpy
import numpy as np
import Faidlix_LivePaint as lp
from Faidlix_LivePaint import bake as b, atlas as a
lp.register()
ctx=bpy.context
cfg=ctx.scene.faidlix_lp
cfg.output_size='256'
bpy.ops.mesh.primitive_plane_add()
o=ctx.object
lp.start(o,256,False)
s=o.faidlix_lp
lp._queue.clear()
base=b.maps(s.work)[b.BASE]
rgba=b.pixels(base)
rgba[:,:128]=(1,0,0,1)
rgba[:,128:]=(0,0,1,1)
b.write(base,rgba)
bpy.ops.object.mode_set(mode='EDIT')
bpy.ops.mesh.select_all(action='SELECT')
bpy.ops.mesh.flip_normals()
bpy.ops.object.mode_set(mode='OBJECT')
ctx.view_layer.update()
print('queued',o.session_uid,lp._queue)
assert o.session_uid in lp._queue and lp.changed(o)
lp.synchronize(o)
out=lp.export(o,cfg)
arr=b.pixels(b.maps(out)[b.BASE])
print('FLIP',arr[100,64],arr[100,192])
assert arr[100,64,0]>.99 and arr[100,192,2]>.99
bpy.ops.mesh.primitive_cube_add()
o=ctx.object
lp.start(o,256,False)
s=o.faidlix_lp
base=b.maps(s.work)[b.BASE]
rgba=b.pixels(base)
rgba[:]=(.3,.7,.2,1)
b.write(base,rgba)
o.data.remesh_voxel_size=.18
o.data.use_remesh_preserve_attributes=False
bpy.ops.object.voxel_remesh()
print('REMESH',len(o.data.polygons),o.data.uv_layers.keys(),o.active_material)
assert lp.changed(o)
lp.synchronize(o)
uv=a.uv_array(o.data,s.layer)
p=uv.reshape(-1,4,2).mean(1)
x,y=(p.T*256).astype(int)
check=b.pixels(base)[y,x,:3]
rate=(abs(check[:,1]-.7)<.01).mean()
print('REMESH HIT',rate)
assert rate>.94
assert o.active_material==s.work
lp.unregister()
print("TOPOLOGY_PASS")
