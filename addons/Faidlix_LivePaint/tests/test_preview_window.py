# 功能：在獨立 Blender 視窗量測實色貼圖預覽是否顯示紅色。只用新測試程序，以 --factory-startup 啟動。
import bpy,sys,traceback,numpy as np
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
import Faidlix_LivePaint as lp
if '--factory-startup' not in sys.argv or bpy.data.filepath: raise RuntimeError()
log=Path(sys.argv[-1]).open('x')
def main():
    try:
        ctx=bpy.context
        lp.register()
        win=ctx.window_manager.windows[0]
        area=next(a for a in win.screen.areas if a.type=='VIEW_3D')
        region=next(r for r in area.regions if r.type=='WINDOW')
        with ctx.temp_override(window=win,area=area,region=region):
            ctx.object.hide_set(True)
            bpy.ops.mesh.primitive_monkey_add()
            obj=ctx.object
            lp.start(obj,512,False)
            im=lp.b.maps(obj.faidlix_lp.work)[lp.b.BASE]
            rgba=lp.b.pixels(im)
            rgba[:]=(.95,.02,.01,1)
            lp.b.write(im,rgba)
            v=area.spaces.active
            v.shading.type='SOLID'
            v.shading.color_type='TEXTURE'
            v.shading.light='FLAT'
            v.overlay.show_overlays=False
            v.region_3d.view_location=(0,0,0)
            lp.channel(obj,lp.b.BASE)
            v.region_3d.view_distance=4
            v.region_3d.view_rotation=(.7071068,.7071068,0,0)
            v.region_3d.view_perspective='ORTHO'
            import gpu
            import mathutils
            surface=gpu.types.GPUOffScreen(512,512)
            for i in range(3):
                if i==1:
                    m=obj.modifiers.new('R','REMESH')
                    m.mode='SMOOTH'
                    m.octree_depth=4
                    ctx.view_layer.update()
                    lp.synchronize(obj,True)
                if i==2:
                    m.show_viewport=False
                    ctx.view_layer.update()
                    lp.launch(obj)
                ctx.view_layer.update()
                ev=obj.evaluated_get(ctx.evaluated_depsgraph_get())
                print('UV',[(l.name,l.active_render,l.active) for l in ev.data.uv_layers],ev.active_material.node_tree.nodes.active.image.name,file=log)
                camera=mathutils.Matrix.Translation((0,-5,0)) @ mathutils.Matrix.Rotation(1.5707963,4,'X')
                proj=mathutils.Matrix.Diagonal((.6,.6,-.1,1.))
                with surface.bind():
                    surface.draw_view3d(ctx.scene,ctx.view_layer,v,region,camera.inverted(),proj,do_color_management=True)
                    buf=gpu.state.active_framebuffer_get().read_color(0,0,512,512,4,0,'UBYTE')
                    buf.dimensions=512*512*4
                    arr=np.array(buf.to_list()).reshape(-1,4)
                red=np.count_nonzero((arr[:,0]>130)&(arr[:,1]<110))
                print('phase',i,'red pixels',red,arr.mean(0),arr.max(0),file=log,flush=True)
                assert red>10000
            surface.free()
            print('WINDOW_PASS',file=log)
    except Exception:
        print(traceback.format_exc(),file=log)
    finally:
        log.close()
        bpy.ops.wm.quit_blender()
bpy.app.timers.register(main,first_interval=1)
