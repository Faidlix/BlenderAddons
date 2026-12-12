# 功能：測量獨立視窗原生筆刷與重繪的幀率。限啟動新的測試程序，完成後自動關閉該程序。
# 用法：blender --factory-startup --disable-autoexec --python tests/test_viewport.py -- <新紀錄路徑>
from pathlib import Path
import bpy
import sys
import time
import traceback
import numpy as np
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
import Faidlix_LivePaint as lp

if bpy.data.filepath or '--factory-startup' not in sys.argv or bpy.app.background:
    raise RuntimeError("只能在全新測試視窗執行")
log = Path(sys.argv[-1]).open('x', encoding='utf8')


def report(*args):
    print(*args,file=log,flush=True)


def measure():
    ctx=bpy.context
    try:
        import gpu
        report(bpy.app.version_string,gpu.platform.renderer_get())
        lp.register()
        win = ctx.window_manager.windows[0]
        area = next(a for a in win.screen.areas if a.type=='VIEW_3D')
        region = next(r for r in area.regions if r.type=='WINDOW')
        with ctx.temp_override(window=win,area=area,region=region):
            n, size=(316,2048) if '--dense' in sys.argv else (100,1024)
            report('faces',n*n,'image',size,'backend',gpu.platform.backend_type_get())
            bpy.ops.mesh.primitive_grid_add(x_subdivisions=n,y_subdivisions=n,size=4,location=(0,0,2))
            obj = ctx.object
            obj.faidlix_lp.auto=True
            lp.start(obj,size,False)
            bpy.ops.view3d.view_axis(type='TOP')
            view = area.spaces.active
            view.region_3d.view_location=obj.location
            view.region_3d.view_distance=5
            view.overlay.show_overlays=False
            view.region_3d.view_rotation=(1,0,0,0)
            view.region_3d.view_perspective='ORTHO'
            lp.paint(ctx,obj,lp.b.BASE,ctx.scene.faidlix_lp)
            if '--no-bleed' in sys.argv:
                ctx.tool_settings.image_paint.seam_bleed=0
            report('bleed',ctx.tool_settings.image_paint.seam_bleed)
            canvas=ctx.tool_settings.image_paint.canvas
            report('CANVAS',ctx.tool_settings.image_paint.canvas.name,'REGION',region.width,region.height)
            brush=ctx.tool_settings.image_paint.brush
            brush.color=(1.,0.,0.)
            view.shading.type='SOLID'
            view.shading.color_type='TEXTURE'
            view.shading.light='FLAT'
            ctx.preferences.view.show_splash=False
            baseline='--baseline' in sys.argv
            if baseline:
                lp.unregister()
                report('Native baseline after unregister')
            phases=iter([('SOLID',False),('SOLID',True),('MATERIAL',False),('MATERIAL',True)])
            stamps=[]
            state={'phase':next(phases),'wait':False,'start':time.perf_counter()}
            def draw():
                if bpy.context.region==region and state['wait']:
                    stamps.append(time.perf_counter())
                    state['wait']=False
            handle=bpy.types.SpaceView3D.draw_handler_add(draw,(),'WINDOW','POST_PIXEL')
            def advance():
                try:
                    if time.perf_counter()-state['start']>100:
                        raise RuntimeError('timeout')
                    if state['wait']:
                        return .0001
                    if len(stamps)>=141:
                        delta=np.diff(stamps[20:])
                        report(state['phase'],'fps',round(1/delta.mean(),2),'p50/p95/max ms',
                               np.round(np.percentile(delta,[50,95,100])*1000,2))
                        if state['phase'][1]:
                            rgba=lp.b.pixels(canvas)
                            report('changed pixels',int((rgba[:,:,1]<.7).sum()))
                            assert (rgba[:,:,1]<.7).any()
                        state['phase']=next(phases,None)
                        if not state['phase']:
                            report('FINISHED')
                            return finish()
                        stamps.clear()
                        view.shading.type=state['phase'][0]
                    i=len(stamps)
                    if state['phase'][1]:
                        pos=(region.width/2+(i%35-17)*4,region.height/2+(i//35-2)*22)
                        stroke=[dict(name='LP',location=(0.,0.,0.),mouse=pos,mouse_event=pos,
                                 is_start=True,pressure=1.,size=20.,time=0.,x_tilt=0.,y_tilt=0.)]
                        with ctx.temp_override(window=win,area=area,region=region):
                            result=bpy.ops.paint.image_paint(stroke=stroke,mode='NORMAL')
                            assert 'FINISHED' in result
                    else:
                        view.region_3d.view_distance=5.+i/500.
                    state['wait']=True
                    region.tag_redraw()
                    return 0.
                except Exception:
                    report(traceback.format_exc())
                    return finish()

            def finish():
                bpy.types.SpaceView3D.draw_handler_remove(handle,'WINDOW')
                log.close()
                bpy.ops.wm.quit_blender()
                return None

            bpy.app.timers.register(advance,first_interval=1.)
    except Exception:
        report(traceback.format_exc())
        log.close()
        bpy.ops.wm.quit_blender()
    return None


bpy.app.timers.register(measure,first_interval=1)
