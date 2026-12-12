# 功能：以 Suzanne 驗證未套用 Remesh 的預覽、切換和套用。用法：原廠背景程序執行本檔。
import sys,time
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
import Faidlix_LivePaint as lp
import bpy,numpy as np
from Faidlix_LivePaint import preview as pv,atlas as a,bake as b
lp.register()
ctx=bpy.context
bpy.ops.mesh.primitive_monkey_add()
o=ctx.object
sub=o.modifiers.new('sub','SUBSURF')
sub.levels=3
bpy.ops.object.modifier_apply(modifier=sub.name)
lp.start(o,2048,False)
s=o.faidlix_lp
im=b.maps(s.work)[b.BASE]
pixels=b.pixels(im)
pixels[:]=(.9,.13,.04,1)
b.write(im,pixels)
m=o.modifiers.new('Remesh','REMESH')
m.mode='SMOOTH'
m.octree_depth=4
m.scale=.9
m.threshold=1.
def wait():
    end=time.monotonic()+110
    while lp._job:
        assert time.monotonic()<end
        time.sleep(.2)
        lp.collect()
def check():
    ctx.view_layer.update()
    ev=o.evaluated_get(ctx.evaluated_depsgraph_get())
    mesh=ev.data
    print('PREVIEW',s.message,len(mesh.polygons),mesh.uv_layers.keys(),mesh.materials.keys(),ev.active_material,flush=True)
    assert s.layer in mesh.uv_layers
    uv=a.uv_array(mesh,s.layer)
    assert uv.max()>.1
    mat=mesh.materials[mesh.polygons[0].material_index]
    assert mat and mat!=s.work
    assert ev.material_slots[mesh.polygons[0].material_index].material.original==mat.original
    if not lp._job:
        assert pv.modifier(o).node_group.get('ready')
        arr=b.pixels(b.maps(mat)[b.BASE])
        pos=uv.reshape(-1,4,2).mean(1)
        x,y=(pos.T*2048).astype(int)
        rate=(arr[y,x,0]>.7).mean()
        print('COLOR HIT',rate,arr[y,x][arr[y,x,0]<.7][:8],flush=True)
        assert rate==1
ctx.view_layer.update()
assert o.session_uid in lp._queue
lp.enqueue(o,0)
lp.tick()
check()
wait()
check()
assert np.array_equal(pixels,b.pixels(im))
m.show_viewport=False
ctx.view_layer.update()
lp.launch(o)
assert not pv.modifier(o)
m.show_viewport=True
m.octree_depth=5
ctx.view_layer.update()
lp.synchronize(o,True)
check()
assert np.array_equal(pixels,b.pixels(im))
bpy.ops.object.modifier_apply(modifier=m.name)
lp.synchronize(o)
assert not pv.modifier(o) and not lp.changed(o)
assert o.active_material==s.work
assert s.layer in o.data.uv_layers
lp.unregister()
print('MODIFIER_PASS')
