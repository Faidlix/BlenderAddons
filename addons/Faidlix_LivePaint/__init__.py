# 功能：獨立工作 UV、跨物件繪色、浮雕、改面重投影與指定 UV 烘焙。
# 用法：3D 視窗 > N > Faidlix > Live Paint，選取網格後按「開始／接續」。
from pathlib import Path
import subprocess
import tempfile
import time
import zlib
import traceback

import bpy
from bpy.app.handlers import persistent
from bpy.props import (BoolProperty, CollectionProperty, EnumProperty, FloatProperty,
                       IntProperty, PointerProperty, StringProperty)
import numpy as np
from . import atlas as a, bake as b, worker, preview as pv

ADDON_VERSION = "0.1.1"
WORK = "Faidlix_PaintUV"
_queue = {}
_job = None
_busy = False


class LP_Slot(bpy.types.PropertyGroup):
    mat: PointerProperty(type=bpy.types.Material)
    object_link: BoolProperty()


class LP_Member(bpy.types.PropertyGroup):
    obj: PointerProperty(type=bpy.types.Object)


class LP_State(bpy.types.PropertyGroup):
    layer: StringProperty()
    original_uv: StringProperty()
    target: StringProperty(name="輸出 UV")
    work: PointerProperty(type=bpy.types.Material)
    output: PointerProperty(type=bpy.types.Material)
    snapshot: PointerProperty(type=bpy.types.Mesh)
    original: CollectionProperty(type=LP_Slot)
    preview: BoolProperty(default=True)
    auto: BoolProperty(name="改面後自動重投影", default=True,update=lambda self,ctx:enqueue(self.id_data))
    message: StringProperty()
    ray: FloatProperty(name="投射距離", min=0, subtype='DISTANCE',
                       description="0 表示以包圍盒對角線的 2.5% 自動估算")
    subdiv_uid: IntProperty(default=-1)
    displace_uid: IntProperty(default=-1)
    relief: PointerProperty(type=bpy.types.Texture)
    proxy: BoolProperty()
    members: CollectionProperty(type=LP_Member)


class LP_Options(bpy.types.PropertyGroup):
    fast: BoolProperty(name="基礎色快速預覽",default=True,
                       description="使用實色貼圖模式，繪製法線與浮雕時仍以材質預覽顯示")
    bleed: BoolProperty(name="下筆時外擴接縫",default=True,
                     description="關閉可加速密集模型的連續點畫，但工作圖縮小時可能有細縫，輸出另設外擴")
    size: EnumProperty(name="工作解析度", items=[(str(i),str(i),"") for i in
                       (256,512,1024,2048,4096,8192)], default='1024')
    output_size: EnumProperty(name="輸出解析度", items=[(str(i),str(i),"") for i in
                              (256,512,1024,2048,4096,8192)], default='2048')
    existing: BoolProperty(name="接續原有材質", default=True)
    channel: EnumProperty(name="繪製通道", items=b.CHANNELS, default=b.BASE)
    depth: FloatProperty(name="浮雕高度", default=.02, min=0, subtype='DISTANCE')
    mode: EnumProperty(name="浮雕模式", items=[('NORMAL','純法線','僅使用凹凸著色'),
                         ('HYBRID','混合','保留部分細節在凹凸節點'),
                         ('MESH','實體浮雕','使用非破壞式位移修改器')])
    levels: IntProperty(name="細分層數", min=0, max=4, default=1)
    threshold: FloatProperty(name="自動貼合起點", min=0, default=.01, subtype='DISTANCE')
    stamp: PointerProperty(name="浮雕圖／筆刷遮罩", type=bpy.types.Image)
    margin: IntProperty(name="輸出外擴像素", default=4, min=0, max=64)
    ao: BoolProperty(name="額外烘焙 AO", default=False)


def active_mesh(obj):
    return obj and obj.type == 'MESH' and obj.faidlix_lp.work and not obj.faidlix_lp.proxy


def size_of(state):
    return b.maps(state.work)[b.BASE].size[0]


def snapshot(obj):
    state = obj.faidlix_lp
    old = state.snapshot
    state.snapshot = obj.data.copy()
    if old and old.users == 0:
        bpy.data.meshes.remove(old)


def show_work(obj, enabled):
    state = obj.faidlix_lp
    pv.clear(obj)
    for i, slot in enumerate(obj.material_slots):
        if enabled:
            slot.link = 'OBJECT'
            slot.material = state.work
        elif i < len(state.original):
            item = state.original[i]
            slot.link = 'OBJECT' if item.object_link else 'DATA'
            if item.object_link:
                slot.material = item.mat
        else:
            slot.link = 'DATA'
    uv = state.layer if enabled else state.original_uv
    if uv in obj.data.uv_layers:
        obj.data.uv_layers.active = obj.data.uv_layers[uv]
    state.preview = enabled
    if enabled and pv.needed(obj):
        enqueue(obj)


def reserve(mesh):
    if len(mesh.uv_layers) >= 8:
        raise ValueError("UV 已滿，請保留一層給繪製工具")
    # 優先使用空的第四層，已有第四層時另建工作層。
    name = "UV4" if len(mesh.uv_layers) <= 3 and "UV4" not in mesh.uv_layers else WORK
    i = 1
    while name in mesh.uv_layers:
        name = f"{WORK}.{i:03d}"
        i += 1
    return name


def check_owner(obj):
    # 複製物件會連帶複製資料指標。禁止以其中一個物件的拓撲覆寫另一個物件的圖。
    s = obj.faidlix_lp
    if obj.data.users > 1 or any(other != obj and other.type == 'MESH' and
            other.faidlix_lp.work == s.work for other in bpy.data.objects):
        raise ValueError("工作資料與其他模型共用，請先將複製品分離後再重投影")


def start(obj, size, existing=True):
    state = obj.faidlix_lp
    if state.work:
        check_owner(obj)
        show_work(obj, True)
        return
    if obj.library or obj.data.library or obj.data.users > 1:
        raise ValueError("請先將共用或連結的網格設成單一使用者")
    mesh = obj.data
    name = reserve(mesh)
    uv, margin = a.layout(a.read(mesh.polygons,'loop_total'), size)
    active = mesh.uv_layers.active.name if mesh.uv_layers.active else ''
    old_layers = len(mesh.uv_layers)
    source = next((l.name for l in mesh.uv_layers if l.active_render), active)
    sources = [s.material for s in obj.material_slots] if existing else []
    values = [b.values(m) for m in sources] or [{}]
    constants, images = {}, {}
    old_slots = len(mesh.materials)
    mat = None
    try:
        while len(mesh.uv_layers)<3:
            mesh.uv_layers.new(name='UV'+str(len(mesh.uv_layers)+1),do_init=False)
        a.set_uv(mesh, name, uv)
        for key, default in b.DEFAULT.items():
            vals = [v.get(key, default) for v in values]
            same = None not in vals and all(v == vals[0] for v in vals)
            if same and key != b.BASE:
                constants[key] = vals[0]
                continue
            im = b.image(obj.name + " LP " + key, size, key, vals[0] if same else None)
            images[key] = im
            if not same:
                b.bake(mesh, sources, source, name, im, key, margin)
            im.pack()
        mat = b.material(obj.name + " Live Paint", name, images, constants)
        if existing and sources and b.shader(sources[0]):
            original = b.shader(sources[0])
            for k in ('IOR','Emission Strength','Specular IOR Level','Transmission Weight',
                      'Coat Weight','Subsurface Weight'):
                if k in original.inputs and not original.inputs[k].is_linked:
                    b.shader(mat).inputs[k].default_value = original.inputs[k].default_value
        state.layer = name
        state.original_uv = active or mesh.uv_layers[0].name
        state.target = mesh.uv_layers[0].name
        for slot in obj.material_slots:
            item = state.original.add()
            item.mat = slot.material
            item.object_link = slot.link == 'OBJECT'
        if not mesh.materials:
            mesh.materials.append(None)
        state.work = mat
        show_work(obj, True)
        snapshot(obj)
        state.message = "工作貼圖已建立"
    except Exception:
        if state.work:
            show_work(obj, False)
        state.work = None
        state.original.clear()
        if not old_slots and mesh.materials:
            mesh.materials.pop(index=0)
        while len(mesh.uv_layers)>old_layers:
            mesh.uv_layers.remove(mesh.uv_layers[-1])
        if mat and not mat.users:
            bpy.data.materials.remove(mat)
        for im in images.values():
            if not im.users:
                bpy.data.images.remove(im)
        raise


def channel(obj, key):
    state = obj.faidlix_lp
    mat = state.work
    tree = mat.node_tree
    node = tree.nodes.get('LP ' + key)
    if not node:
        val = b.values(mat).get(key)
        im = b.image(obj.name + ' LP ' + key, size_of(state), key, val)
        im.pack()
        node = b.add_map(mat, key, im, state.layer)
    for n in tree.nodes:
        n.select = n == node
    tree.nodes.active = node
    for i, im in enumerate(mat.texture_paint_images or []):
        if im == node.image:
            mat.paint_active_slot = i
            break
    return node.image


def validate_target(obj):
    state, mesh = obj.faidlix_lp, obj.data
    if state.target not in mesh.uv_layers or state.target == state.layer:
        raise ValueError(f"{obj.name} 請先指定獨立的正式 UV")
    uv = a.uv_array(mesh, state.target)
    if not np.isfinite(uv).all() or uv.min() < -1e-5 or uv.max() > 1.00001:
        raise ValueError(f"{obj.name} 目標 UV 超出 0–1")
    tri = uv[a.read(mesh.loop_triangles, 'loops', 3)]
    u, v = tri[:,1]-tri[:,0], tri[:,2]-tri[:,0]
    if (np.abs(u[:,0]*v[:,1]-u[:,1]*v[:,0]) < 1e-12).any():
        raise ValueError(f"{obj.name} 目標 UV 有零面積三角形，請重新展開")


def export(obj, settings):
    state = obj.faidlix_lp
    validate_target(obj)
    if changed(obj):
        raise ValueError("工作 UV 尚未同步，請先重新投射")
    keys = list(b.maps(state.work))
    if settings.ao and 'AO' not in keys:
        keys.append('AO')
    if b.HEIGHT in keys and b.NORMAL not in keys:
        keys.append(b.NORMAL)
    images = {}
    try:
        for key in keys:
            im = b.image(obj.name+" Output "+key, int(settings.output_size), key)
            images[key] = im
            kind = 'AO_BAKE' if settings.ao and key == 'AO' else key
            b.bake(obj.data, [state.work]*len(obj.material_slots), state.layer,
                   state.target, im, kind, settings.margin, include_bump=True)
            im.pack()
        out = b.material(obj.name+" Output", state.target, images, b.values(state.work))
        for name in ('IOR','Emission Strength','Specular IOR Level','Transmission Weight',
                     'Coat Weight','Subsurface Weight'):
            if name in b.shader(state.work).inputs:
                b.shader(out).inputs[name].default_value = b.shader(state.work).inputs[name].default_value
        # 高度細節已進入輸出法線，保留高度貼圖但不重複疊加。
        if b.HEIGHT in keys:
            out.node_tree.nodes['LP Bump'].inputs['Strength'].default_value = 0
        state.output = out
        out.use_fake_user = True
        state.message = "已烘焙至 " + out.name
        return out
    except Exception:
        for im in images.values():
            if not im.users:
                bpy.data.images.remove(im)
        raise


def current(obj):
    s = obj.faidlix_lp
    return a.geometry(s.snapshot, s.layer), a.geometry(obj.data, s.layer)


def changed(obj):
    if not obj.faidlix_lp.snapshot:
        raise ValueError("找不到前一版網格，請復原後重試")
    old, new = current(obj)
    return a.signature(old) != a.signature(new)


def commit(obj, new, result):
    check_owner(obj)
    s = obj.faidlix_lp
    maps = b.maps(s.work)
    size = size_of(s)
    uv, _ = a.layout(new['count'], size)
    if set(result) != set(maps) or any(r.shape != (size,size,4) for r in result.values()):
        raise ValueError("背景結果不完整，保留原圖")
    a.set_uv(obj.data, s.layer, uv)
    for k, im in maps.items():
        b.write(im, result[k])
    if s.preview:
        obj.data.uv_layers.active = obj.data.uv_layers[s.layer]
    snapshot(obj)
    if pv.needed(obj):
        enqueue(obj)
    s.message = "已同步 %d 面" % len(new['count'])


def synchronize(obj, force=False):
    check_owner(obj)
    old, new = current(obj)
    if a.signature(old)==a.signature(new) and pv.needed(obj):
        g=pv.evaluated(obj)
        layers={k:b.pixels(im) for k,im in b.maps(obj.faidlix_lp.work).items()}
        pv.finish(obj,g,dict(worker.transfer(old,g,layers,obj.faidlix_lp.ray)))
        return
    pv.clear(obj)
    if not force and a.signature(old) == a.signature(new):
        if not np.array_equal(old['xyz'], new['xyz']):
            snapshot(obj)
        return
    layers = {k:b.pixels(im) for k,im in b.maps(obj.faidlix_lp.work).items()}
    result = dict(worker.transfer(old,new,layers,obj.faidlix_lp.ray))
    commit(obj,new,result)


def enqueue(obj, delay=.35):
    _queue[obj.session_uid] = time.monotonic()+delay


def launch(obj):
    global _job
    s = obj.faidlix_lp
    old, new = current(obj)
    preview=False
    if a.signature(old) == a.signature(new):
        if not np.array_equal(old['xyz'], new['xyz']):
            snapshot(obj)
            old=new
        if not pv.needed(obj):
            if pv.modifier(obj):
                pv.clear(obj)
                s.message="已恢復原工作圖"
            return
        mod=pv.modifier(obj)
        if mod and obj.modifiers[-1]!=mod:
            pv.clear(obj)
            mod=None
        new=pv.evaluated(obj)
        if not len(new['count']):
            pv.clear(obj)
            return
        if mod and mod.node_group.get('ready')==pv.key(new,obj):
            return
        preview=True
    else:
        pv.clear(obj)
    check_owner(obj)
    a.layout(new['count'], size_of(s))
    if preview:
        pv.quick(obj,new)
    tmp = tempfile.TemporaryDirectory(prefix="FaidlixLivePaint-")
    directory = Path(tmp.name)
    data = {prefix+k:v for prefix,g in [('old_',old), ('new_',new)] for k,v in g.items()}
    np.savez(directory/'mesh.npz', **data, ray=s.ray)
    stamps = {}
    for k, im in b.maps(s.work).items():
        rgba = b.pixels(im)
        stamps[k] = (im.session_uid, zlib.crc32(rgba))
        np.save(directory/(k+'.npy'), rgba, allow_pickle=False)
    cmd = [bpy.app.binary_path, '--background','--factory-startup','--disable-autoexec',
           '--threads','2','--python-exit-code','1','--python',worker.__file__,'--',tmp.name]
    with open(directory/'log.txt','w',encoding='utf8') as log:
        proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                                creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    _job = (obj.session_uid, proc, tmp, stamps, a.signature(new,True), s.snapshot.session_uid,preview,s.ray)
    s.message = "正在背景重投影，舊圖保留至完成"


def in_group(obj):
    return any(o.faidlix_lp.proxy and any(member.obj == obj for member in o.faidlix_lp.members)
               for o in bpy.data.objects if o.type == 'MESH')


def lookup(uid):
    return next((o for o in bpy.data.objects if o.session_uid == uid and active_mesh(o)), None)


def collect():
    global _job
    uid, proc, tmp, stamps, expected, previous, preview, ray = _job
    if proc.poll() is None:
        return
    obj = lookup(uid)
    if obj and (obj.mode != 'OBJECT' or in_group(obj)):
        return
    _job = None
    root = Path(tmp.name)
    try:
        if not obj or not obj.faidlix_lp.snapshot or obj.faidlix_lp.snapshot.session_uid != previous:
            return
        if proc.returncode:
            print((root/'log.txt').read_text(encoding='utf8', errors='replace')[-2500:])
            raise ValueError("背景重投影失敗，保留原圖，請查看系統主控台")
        if preview and (not pv.needed(obj) or changed(obj)):
            pv.clear(obj)
            enqueue(obj)
            return
        new = pv.evaluated(obj) if preview else a.geometry(obj.data, obj.faidlix_lp.layer)
        actual = {k:(im.session_uid,zlib.crc32(b.pixels(im))) for k,im in b.maps(obj.faidlix_lp.work).items()}
        if ray!=obj.faidlix_lp.ray or expected != a.signature(new,True) or actual != stamps:
            obj.faidlix_lp.message = "模型或筆畫已變更，已捨棄過期結果"
            enqueue(obj)
            return
        result = {k:np.load(root/('out_'+k+'.npy'), allow_pickle=False) for k in stamps}
        if preview:
            pv.finish(obj,new,result)
        else:
            commit(obj,new,result)
    except Exception as e:
        traceback.print_exc()
        if obj:
            obj.faidlix_lp.message = str(e)
    finally:
        tmp.cleanup()


def tick():
    global _busy
    if _busy or bpy.app.is_job_running('RENDER') or bpy.app.is_job_running('OBJECT_BAKE'):
        return .25
    _busy = True
    try:
        if _job:
            collect()
        if not _job:
            for uid, when in list(_queue.items()):
                if time.monotonic() < when:
                    continue
                obj = lookup(uid)
                if obj and (obj.mode != 'OBJECT' or in_group(obj)):
                    continue
                _queue.pop(uid, None)
                if obj and not obj.faidlix_lp.auto:
                    pv.clear(obj)
                if obj and obj.faidlix_lp.auto and obj.data.polygons:
                    try:
                        launch(obj)
                    except Exception as e:
                        obj.faidlix_lp.message = str(e)
                        traceback.print_exc()
                    break
    finally:
        _busy = False
    return .15 if _queue or _job else .4


@persistent
def watch(scene, graph):
    if _busy:
        return
    for update in graph.updates:
        if not update.is_updated_geometry:
            continue
        obj = update.id.original
        if isinstance(obj,bpy.types.Object) and active_mesh(obj) and obj.faidlix_lp.auto:
            enqueue(obj)


@persistent
def stop_jobs(*args):
    global _job
    _queue.clear()
    if _job:
        proc, tmp = _job[1:3]
        if proc.poll() is None:
            proc.terminate()
            proc.wait()
        tmp.cleanup()
        _job = None


@persistent
def reload_jobs(*args):
    for obj in bpy.data.objects:
        if active_mesh(obj) and obj.faidlix_lp.auto:
            mod=pv.modifier(obj)
            if mod and 'ready' in mod.node_group:
                del mod.node_group['ready']
            enqueue(obj)


@persistent
def pack_dirty(*args):
    for obj in bpy.data.objects:
        if active_mesh(obj):
            for im in b.maps(obj.faidlix_lp.work).values():
                if im.is_dirty or not im.packed_file:
                    im.pack()


def relief(obj, settings):
    s = obj.faidlix_lp
    height = channel(obj,b.HEIGHT)
    bump = s.work.node_tree.nodes['LP Bump']
    depth = settings.depth
    real = depth if settings.mode == 'MESH' else (
        max(0., depth - settings.threshold) if settings.mode == 'HYBRID' else 0.)
    if real > 0 and settings.levels and len(obj.data.polygons)*4**settings.levels > 4_000_000:
        raise ValueError("預估超過四百萬面，請降低細分層數")
    bump.inputs['Distance'].default_value = depth-real
    bump.inputs['Strength'].default_value = 1 if real < depth else 0
    for mod in list(obj.modifiers):
        if (mod.type,mod.persistent_uid) in {('SUBSURF',s.subdiv_uid),('DISPLACE',s.displace_uid)}:
            obj.modifiers.remove(mod)
    s.displace_uid = s.subdiv_uid = -1
    if real <= 0:
        return
    if settings.levels:
        mod = obj.modifiers.new('LP Subdivision','SUBSURF')
        s.subdiv_uid = mod.persistent_uid
        mod.subdivision_type='SIMPLE'
        mod.levels = mod.render_levels = settings.levels
        mod.uv_smooth = 'NONE'
    if not s.relief:
        s.relief = bpy.data.textures.new(obj.name+" LP Relief",type='IMAGE')
    s.relief.image = height
    mod = obj.modifiers.new('LP Displace','DISPLACE')
    s.displace_uid = mod.persistent_uid
    mod.texture = s.relief
    mod.texture_coords = 'UV'
    mod.uv_layer = s.layer
    mod.direction = 'NORMAL'
    mod.mid_level = .5
    mod.strength = real


def paint_margin(obj):
    count = len(obj.data.polygons)
    pitch = size_of(obj.faidlix_lp) // int(np.ceil(np.sqrt(max(1,count))))
    return min(3,max(1,pitch//8))


def paint(ctx, obj, key, settings):
    show_work(obj,True)
    im = channel(obj,key)
    if key == b.HEIGHT:
        relief(obj, settings)
    ctx.view_layer.update()
    tool = ctx.tool_settings.image_paint
    tool.mode = 'IMAGE'
    tool.canvas = im
    tool.seam_bleed = paint_margin(obj) if settings.bleed else 0
    bpy.ops.object.mode_set(mode='TEXTURE_PAINT')
    shading(ctx,settings,key)
    if key in (b.HEIGHT,b.NORMAL):
        setup_brush(tool,settings,key)
    elif tool.brush and tool.brush.get('lp_brush'):
        restore_brush(tool)


def shading(ctx,settings,key):
    if ctx.space_data and ctx.space_data.type=='VIEW_3D':
        sh=ctx.space_data.shading
        if key==b.BASE and settings.fast:
            sh.type='SOLID'
            sh.color_type='TEXTURE'
            sh.light='FLAT'
        else:
            sh.type='MATERIAL'


def restore_brush(tool):
    brush = tool.brush
    if brush.get('lp_relative_asset_identifier'):
        bpy.ops.brush.asset_activate(**{k:brush['lp_'+k] for k in BRUSH_KEYS})
    else:
        brush.mask_texture=None
        brush.texture=None


BRUSH_KEYS = ('asset_library_type','asset_library_identifier','relative_asset_identifier')


def setup_brush(tool,settings,key):
    if tool.brush:
        # 複製原生筆刷，保留原筆刷設定。
        brush = tool.brush
        if not brush.get("lp_brush"):
            previous = brush
            brush = bpy.data.brushes.get("Live Paint Relief")
            if not brush or not brush.get('lp_brush'):
                brush = previous.copy()
            if tool.brush_asset_reference:
                for k in BRUSH_KEYS:
                    brush['lp_'+k] = getattr(tool.brush_asset_reference,k)
            brush.name = "Live Paint Relief"
            brush['lp_brush'] = True
            if not brush.asset_data:
                brush.asset_mark()
            bpy.ops.brush.asset_activate(asset_library_type='LOCAL',relative_asset_identifier="Brush/"+brush.name)
            if tool.brush != brush:
                raise ValueError("請先選取貼圖繪製筆刷")
        brush.color = (1,1,1)
        brush.secondary_color = (0,0,0)
        tex = brush.mask_texture or brush.texture
        brush.mask_texture=None
        brush.texture=None
        if settings.stamp:
            if not tex or not tex.get('lp_stamp'):
                tex = bpy.data.textures.new("LP Stamp", type='IMAGE')
                tex['lp_stamp'] = True
            tex.image = settings.stamp
            if key == b.NORMAL:
                brush.texture = tex
                brush.texture_slot.map_mode = 'STENCIL'
            else:
                brush.mask_texture = tex
                brush.mask_texture_slot.mask_map_mode = 'STENCIL'
        elif key == b.NORMAL:
            brush.color = (.5,.5,1.)


def begin_group(ctx, members, key):
    """只合併臨時繪製表面，原物件各自的圖像直接共用給對應材質。"""
    if any(active_mesh(o) and pv.needed(o) for o in members):
        raise ValueError('請先關閉或套用重建修改器')
    if len(members)<2 or any(not active_mesh(o) or changed(o) for o in members):
        raise ValueError("請先開始繪製並同步至少兩個選取物件")
    vertices, faces, coords, indices, mats = [], [], [], [], []
    offset = 0
    for i, obj in enumerate(members):
        if key == b.HEIGHT:
            relief(obj,ctx.scene.faidlix_lp)
        im = channel(obj,key)
        g = a.geometry(obj.data,obj.faidlix_lp.layer)
        mat = np.array(obj.matrix_world)
        vertices.append(g['xyz'] @ mat[:3,:3].T + mat[:3,3])
        faces.append(g['vi']+offset)
        indices.append(np.full(len(g['count']),i,np.int32))
        coords.append(g['uv'])
        offset += len(g['xyz'])
        copy = obj.faidlix_lp.work.copy()
        copy.node_tree.nodes['LP UV'].uv_map = WORK
        if 'LP Tangent' in copy.node_tree.nodes:
            copy.node_tree.nodes['LP Tangent'].uv_map = WORK
        copy.node_tree.nodes.active = copy.node_tree.nodes['LP '+key]
        mats.append(copy)
    data = dict(xyz=np.concatenate(vertices).astype(np.float32),vi=np.concatenate(faces),
                uv=np.concatenate(coords),count=np.concatenate([a.read(o.data.polygons,'loop_total') for o in members]),
                smooth=np.concatenate([a.read(o.data.polygons,'use_smooth',1,np.bool_) for o in members]))
    mesh = worker.rebuild(data, 'Live Paint Group')
    mesh.uv_layers.active.name = WORK
    proxy = bpy.data.objects.new('Live Paint Group',mesh)
    ctx.collection.objects.link(proxy)
    proxy.hide_render=True
    proxy.faidlix_lp.proxy=True
    for m in mats:
        mesh.materials.append(m)
    mesh.polygons.foreach_set('material_index',np.concatenate(indices))
    for o in members:
        proxy.faidlix_lp.members.add().obj = o
        o.select_set(False)
        o.hide_set(True)
    proxy.select_set(True)
    ctx.view_layer.objects.active=proxy
    ctx.view_layer.update()
    try:
        ctx.tool_settings.image_paint.mode='MATERIAL'
        ctx.tool_settings.image_paint.seam_bleed=min(map(paint_margin,members)) if ctx.scene.faidlix_lp.bleed else 0
        bpy.ops.object.mode_set(mode='TEXTURE_PAINT')
        for m in mats:
            for i, tex in enumerate(m.texture_paint_images or []):
                if b.maps(m)[key] == tex:
                    m.paint_active_slot=i
                    break
        shading(ctx,ctx.scene.faidlix_lp,key)
        tool=ctx.tool_settings.image_paint
        if key in (b.HEIGHT,b.NORMAL):
            setup_brush(tool,ctx.scene.faidlix_lp,key)
        elif tool.brush and tool.brush.get('lp_brush'):
            restore_brush(tool)
    except Exception:
        end_group(ctx,proxy)
        raise
    return proxy


def end_group(ctx,proxy):
    if not proxy.faidlix_lp.proxy:
        raise ValueError("請先選取繪製群組")
    if ctx.object and ctx.object.mode!='OBJECT':
        bpy.ops.object.mode_set(mode='OBJECT')
    members = [i.obj for i in proxy.faidlix_lp.members if i.obj]
    mesh=proxy.data
    mats=list(mesh.materials)
    bpy.data.objects.remove(proxy,do_unlink=True)
    if not mesh.users:
        bpy.data.meshes.remove(mesh)
    for m in mats:
        if m and not m.users:
            bpy.data.materials.remove(m)
    for obj in members:
        if obj.name in ctx.view_layer.objects:
            obj.hide_set(False)
            obj.select_set(True)
            ctx.view_layer.objects.active=obj


class LP_OT_action(bpy.types.Operator):
    bl_idname='faidlix.live_paint'
    bl_label='即時繪色'
    bl_options={'REGISTER','UNDO'}
    action: StringProperty(options={'HIDDEN'})
    hint: StringProperty(options={'HIDDEN'})

    @classmethod
    def description(cls,context,properties):
        return properties.hint or 'Live Paint\n即時繪色'

    def execute(self,ctx):
        global _busy
        _busy=True
        try:
            obj=ctx.object
            opt=ctx.scene.faidlix_lp
            objects=[o for o in ctx.selected_objects if o.type=='MESH']
            if self.action=='END':
                end_group(ctx,next(o for o in ctx.scene.objects if o.faidlix_lp.proxy))
                return {'FINISHED'}
            if not obj or obj.type!='MESH' or obj.faidlix_lp.proxy:
                raise ValueError("請先選取網格")
            if obj.mode!='OBJECT':
                bpy.ops.object.mode_set(mode='OBJECT')
            if self.action=='START':
                for o in objects:
                    start(o,int(opt.size),opt.existing)
                    enqueue(o)
            elif self.action=='GROUP':
                begin_group(ctx,objects,opt.channel)
            elif self.action=='EXPORT':
                targets=[o for o in objects if active_mesh(o)]
                for o in targets:
                    validate_target(o)
                    if changed(o):
                        raise ValueError(o.name+" 請先同步工作 UV")
                for o in targets:
                    export(o,opt)
                self.report({'INFO'},f"已建立 {len(targets)} 組材質及內嵌圖片")
            elif not active_mesh(obj):
                raise ValueError("請先建立工作 UV")
            elif self.action=='SHOW':
                show_work(obj,not obj.faidlix_lp.preview)
            elif self.action=='SYNC':
                synchronize(obj,force=True)
            elif self.action in {'PAINT','RELIEF','DEPTH'}:
                if pv.needed(obj):
                    raise ValueError("請先關閉或套用重建修改器，再繪製工作圖")
                if changed(obj):
                    enqueue(obj,0)
                    raise ValueError("請先完成工作 UV 同步，再開始繪製")
                if self.action=='DEPTH':
                    relief(obj,opt)
                else:
                    paint(ctx,obj,b.HEIGHT if self.action=='RELIEF' else opt.channel,opt)
            else:
                raise ValueError("不支援的操作")
            return {'FINISHED'}
        except Exception as err:
            traceback.print_exc()
            self.report({'ERROR'},str(err))
            return {'CANCELLED'}
        finally:
            _busy=False


def button(layout,action,label,en,help_text,icon='NONE'):
    op=layout.operator(LP_OT_action.bl_idname,text=label,icon=icon)
    op.action=action
    op.hint=en+'\n'+help_text


class LP_PT_main(bpy.types.Panel):
    bl_label='Live Paint 即時繪色'
    bl_idname='FLP_PT_live_paint'
    bl_space_type='VIEW_3D'
    bl_region_type='UI'
    bl_category='Faidlix'
    bl_options={'DEFAULT_CLOSED'}

    def draw_header_preset(self,ctx):
        self.layout.alignment='RIGHT'
        self.layout.label(text=ADDON_VERSION)

    def draw(self,ctx):
        ui=self.layout
        opt=ctx.scene.faidlix_lp
        obj=ctx.object
        if any(o.type=='MESH' and o.faidlix_lp.proxy for o in ctx.scene.objects):
            button(ui,'END','結束跨物件繪製','Exit Group','返回原物件，保留繪製成果','CHECKMARK')
            return
        if not obj or obj.type!='MESH':
            ui.label(text="請選取網格物件")
            return
        s=obj.faidlix_lp
        ui.prop(opt,'existing')
        ui.prop(opt,'size')
        button(ui,'START','開始／接續選取模型','Start Live Paint','保留來源材質，建立獨立工作圖','BRUSH_DATA')
        if not s.work:
            return
        box=ui.box()
        box.label(text=f"{s.layer}  ·  {size_of(s)} px")
        box.prop(s,'auto')
        if s.message:
            box.label(text=s.message)
        if pv.needed(obj):
            box.label(text='套用上游修改器後可繼續繪製',icon='INFO')
        box.prop(s,'ray')
        row=box.row(align=True)
        button(row,'SHOW','檢視原材質' if s.preview else '顯示工作圖','Compare','切換來源與工作材質')
        button(row,'SYNC','立即重投影','Reproject','同步重建目前物件的工作 UV 與貼圖')
        ui.prop(opt,'fast')
        ui.prop(opt,'bleed')
        ui.prop(opt,'channel')
        button(ui,'PAINT','繪製目前通道','Paint','使用 Blender 原生貼圖繪製工具','TPAINT_HLT')
        button(ui,'GROUP','跨物件繪製','Paint Group','暫時整合選取物件，直接繪製各自的工作圖')
        box=ui.box()
        box.label(text='浮雕與法線')
        box.prop(opt,'mode')
        box.prop(opt,'depth')
        if opt.mode!='NORMAL':
            box.prop(opt,'levels')
        if opt.mode=='HYBRID':
            box.prop(opt,'threshold')
        box.label(text='投影圖片（法線或高度遮罩）')
        box.template_ID(opt,'stamp',open='image.open')
        row=box.row(align=True)
        button(row,'RELIEF','浮雕筆刷','Relief Brush','白色凸起，黑色凹陷，可選圖片投影遮罩')
        button(row,'DEPTH','套用強度','Update Relief','調整凹凸節點及非破壞式位移')
        box=ui.box()
        box.label(text='每個模型可各自指定輸出 UV')
        box.prop_search(s,'target',obj.data,'uv_layers')
        box.prop(opt,'output_size')
        box.prop(opt,'margin')
        box.prop(opt,'ao')
        button(box,'EXPORT','烘焙選取模型','Bake Selected','建立獨立輸出材質並內嵌圖片，原材質不變','RENDER_STILL')
        if s.output:
            box.prop(s,'output',text='輸出材質')


_CLASSES = (LP_Slot, LP_Member, LP_State, LP_Options, LP_OT_action, LP_PT_main)


def register():
    for cls in _CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Object.faidlix_lp = PointerProperty(type=LP_State)
    bpy.types.Scene.faidlix_lp = PointerProperty(type=LP_Options)
    for handlers, fn in handlers_list():
        handlers.append(fn)
    bpy.app.timers.register(tick,persistent=True)
    # Blender 啟用擴充套件時限制資料存取，延至啟用完成後才掃描現有物件。
    bpy.app.timers.register(reload_jobs,first_interval=.1)


def handlers_list():
    h = bpy.app.handlers
    return [(h.depsgraph_update_post,watch),(h.load_pre,stop_jobs),(h.load_post,reload_jobs),
            (h.save_pre,pack_dirty),(h.undo_pre,stop_jobs),(h.redo_pre,stop_jobs),
            (h.undo_post,reload_jobs),(h.redo_post,reload_jobs)]


def unregister():
    stop_jobs()
    for obj in getattr(bpy.data,'objects',()):
        if active_mesh(obj) and pv.modifier(obj):
            pv.clear(obj)
    if bpy.app.timers.is_registered(reload_jobs):
        bpy.app.timers.unregister(reload_jobs)
    if bpy.app.timers.is_registered(tick):
        bpy.app.timers.unregister(tick)
    for handlers, fn in handlers_list():
        if fn in handlers:
            handlers.remove(fn)
    del bpy.types.Scene.faidlix_lp
    del bpy.types.Object.faidlix_lp
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
