# 功能：驗證跨物件、原圖轉入、保護 UV4 及橋接插值。用法：隔離 Blender 執行此檔。
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import bpy
import numpy as np
import Faidlix_LivePaint as lp
from Faidlix_LivePaint import bake as b, atlas as a
ctx=bpy.context
lp.register()
cfg=ctx.scene.faidlix_lp
cfg.size='256'
cfg.output_size='256'
bpy.ops.mesh.primitive_plane_add()
one=ctx.object
m=one.data
original=a.uv_array(m,"UVMap")
src=b.image("stripe",64,b.BASE)
stripe=b.pixels(src)
stripe[:,:32]=(.75,.1,.2,1)
stripe[:,32:]=(.1,.2,.9,1)
b.write(src,stripe)
mat=b.material('input','UVMap',{b.BASE:src})
m.materials.append(mat)
assert bpy.ops.faidlix.live_paint(action="START")=={'FINISHED'}
s=one.faidlix_lp
assert s.layer=="UV4" and m.uv_layers[3].name=="UV4"
assert np.array_equal(original,a.uv_array(m,'UVMap'))
arr=b.pixels(b.maps(s.work)[b.BASE])
print('IMPORT',arr[128,64],arr[128,192])
assert arr[128,64,0]>.74 and arr[128,192,2]>.89
lp.show_work(one,False)
assert one.active_material==mat
lp.show_work(one,True)
bpy.ops.mesh.primitive_plane_add(location=(2,0,0))
two=ctx.object
for i in range(2,5):
    two.data.uv_layers.new(name=f'UV{i}')
lp.start(two,256)
assert two.faidlix_lp.layer!='UV4' and two.data.uv_layers[3].name=='UV4'
one.select_set(True)
proxy=lp.begin_group(ctx,[one,two],b.BASE)
assert proxy.mode=='TEXTURE_PAINT' and one.hide_get() and two.hide_get()
print('GROUP',[(i.name,[j.name for j in i.texture_paint_images or []]) for i in proxy.data.materials])
assert len(proxy.data.materials)==2 and len(proxy.data.polygons)==2
assert all(any(j == b.maps(o.faidlix_lp.work)[b.BASE] for j in i.texture_paint_images or []) for o,i in zip((one,two),proxy.data.materials))
lp.end_group(ctx,proxy)
assert not one.hide_get() and not two.hide_get()
mesh=bpy.data.meshes.new("Bridge")
verts=[(x,y,0) for x in (0,1,2,3) for y in (0,1)]
mesh.from_pydata(verts,[],[(0,2,3,1),(4,6,7,5)])
o=bpy.data.objects.new("Bridge",mesh)
ctx.collection.objects.link(o)
lp.start(o,256,False)
image=b.maps(o.faidlix_lp.work)[b.BASE]
rgba=b.pixels(image)
rgba[:,:128]=(1,0,0,1)
rgba[:,128:]=(0,0,1,1)
b.write(image,rgba)
import bmesh
bm=bmesh.new()
bm.from_mesh(mesh)
bm.verts.ensure_lookup_table()
bm.faces.new([bm.verts[i] for i in (2,4,5,3)])
bm.to_mesh(mesh)
bm.free()
lp.synchronize(o)
data=b.pixels(image)
print('BRIDGE',data[190,10],data[190,64],data[190,115])
assert data[190,10,0]>.85 and data[190,115,2]>.85 and abs(data[190,64,2]-.5)<.05
cfg.stamp=src
lp.paint(ctx,two,b.HEIGHT,cfg)
assert ctx.tool_settings.image_paint.brush.mask_texture.image==src
bpy.ops.object.mode_set(mode='OBJECT')
lp.paint(ctx,two,b.NORMAL,cfg)
assert ctx.tool_settings.image_paint.brush.texture.image==src
bpy.ops.object.mode_set(mode='OBJECT')
lp.paint(ctx,two,b.BASE,cfg)
assert not ctx.tool_settings.image_paint.brush.mask_texture
bpy.ops.object.mode_set(mode='OBJECT')
lp.unregister()
print("GROUP_BRIDGE_PASS")
