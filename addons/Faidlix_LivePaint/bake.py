# 功能：將 Principled 材質轉入工作圖，或依指定 UV 烘焙各通道。
# 用法：由面板、重投影及測試呼叫 bake，僅操作隔離副本，不改來源節點。
from contextlib import contextmanager
import bpy
import numpy as np

BASE, NORMAL, HEIGHT = 'Base Color', 'Normal', 'Height'
DEFAULT = {BASE: (.8, .8, .8), 'Roughness': .5, 'Metallic': 0., 'Alpha': 1.,
           'Emission Color': (0., 0., 0.), NORMAL: (.5, .5, 1.), HEIGHT: .5,
           'AO': 1.}
LABELS = ('基礎顏色', '粗糙度', '金屬度', '透明度', '自發光', '法線', '浮雕高度', '環境遮蔽')
CHANNELS = [(k, label, k) for k, label in zip(DEFAULT, LABELS)]


def image(name, size, key, value=None):
    im = bpy.data.images.new(name, size, size, alpha=False, float_buffer=True)
    im.colorspace_settings.name = 'Linear Rec.709' if key in (BASE, 'Emission Color') else 'Non-Color'
    val = DEFAULT[key] if value is None else value
    if value is not None or key in (HEIGHT, NORMAL, 'AO', 'Alpha', 'Roughness'):
        rgba = np.empty((size, size, 4), np.float32)
        rgba[:] = (*(val if isinstance(val, tuple) else (val,)*3), 1)
        write(im, rgba)
    return im


def pixels(im):
    a = np.empty(im.size[0]*im.size[1]*4, np.float32)
    im.pixels.foreach_get(a)
    return a.reshape(im.size[1], im.size[0], 4)


def write(im, a):
    im.pixels.foreach_set(np.ascontiguousarray(a, np.float32).ravel())
    im.update()


def shader(mat):
    if not mat or not mat.use_nodes:
        return None
    out = mat.node_tree.get_output_node('CYCLES')
    if not out or not out.inputs['Surface'].is_linked:
        return None
    node = out.inputs['Surface'].links[0].from_node
    while node.type == 'REROUTE' and node.inputs[0].is_linked:
        node = node.inputs[0].links[0].from_node
    if node.type != 'BSDF_PRINCIPLED':
        raise ValueError(f"{mat.name} 的表面不是直接連接 Principled BSDF，請先轉換或選擇空白")
    return node


def values(mat):
    node = shader(mat)
    if not node:
        if mat:
            return {BASE: tuple(mat.diffuse_color[:3]), 'Roughness': mat.roughness, 'Metallic': mat.metallic}
        return {}
    result = {}
    for key in DEFAULT:
        if key not in node.inputs:
            continue
        sock = node.inputs[key]
        if sock.is_linked:
            result[key] = None
        elif key != NORMAL:
            val = sock.default_value
            result[key] = tuple(val[:3]) if hasattr(val, '__len__') else float(val)
    return result


def add_map(mat, key, im, uv):
    tree = mat.node_tree
    nodes, link = tree.nodes, tree.links.new
    bsdf = shader(mat)
    coord = nodes.get("LP UV")
    if not coord:
        coord = nodes.new('ShaderNodeUVMap')
        coord.name = 'LP UV'
        coord.location = (-1250, 100)
    coord.uv_map = uv
    tex = nodes.new('ShaderNodeTexImage')
    tex.name = "LP " + key
    tex.label = key
    tex.location = (-1020, 520 - list(DEFAULT).index(key)*310)
    tex.image = im
    link(coord.outputs[0], tex.inputs[0])
    if key == NORMAL:
        n = nodes.new('ShaderNodeNormalMap')
        n.name = 'LP Tangent'
        n.uv_map = uv
        n.location = (-690, -410)
        link(tex.outputs[0], n.inputs['Color'])
        bump = nodes.get("LP Bump")
        link(n.outputs[0], (bump or bsdf).inputs['Normal'])
    elif key == HEIGHT:
        n = nodes.new('ShaderNodeBump')
        n.name = "LP Bump"
        n.location = (-460, -420)
        n.inputs['Distance'].default_value = .02
        link(tex.outputs[0], n.inputs['Height'])
        if nodes.get('LP Tangent'):
            link(nodes['LP Tangent'].outputs[0], n.inputs['Normal'])
        link(n.outputs[0], bsdf.inputs['Normal'])
    elif key == 'AO' or (key == BASE and nodes.get('LP AO')):
        mix = nodes.get("LP Occlusion") or nodes.new('ShaderNodeMixRGB')
        mix.name = "LP Occlusion"
        mix.blend_type = 'MULTIPLY'
        mix.location = (-580, 380)
        mix.inputs[0].default_value = 1
        link(nodes['LP Base Color'].outputs[0], mix.inputs[1])
        link(nodes['LP AO'].outputs[0], mix.inputs[2])
        link(mix.outputs[0], bsdf.inputs[BASE])
    else:
        link(tex.outputs[0], bsdf.inputs[key])
    nodes.active = tex
    return tex


def maps(mat):
    return {k: mat.node_tree.nodes['LP '+k].image for k in DEFAULT
            if 'LP '+k in mat.node_tree.nodes}


def material(name, uv, images, constants=None):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    node = shader(mat)
    for key, v in (constants or {}).items():
        if v is not None and key in node.inputs and key != NORMAL:
            node.inputs[key].default_value = (*v, 1.) if isinstance(v, tuple) else v
    for k, im in images.items():
        add_map(mat, k, im, uv)
    return mat


def pin_source(mat, uv):
    """指定原始 UV，避免 Cycles 用目標層讀取未接 Vector 的貼圖。"""
    tree = mat.node_tree
    if not uv:
        return
    coord = tree.nodes.new('ShaderNodeUVMap')
    coord.uv_map = uv
    for n in list(tree.nodes):
        if n.type == 'TEX_IMAGE' and not n.inputs[0].is_linked:
            tree.links.new(coord.outputs[0], n.inputs[0])
        elif n.type == 'TEX_COORD':
            for l in list(n.outputs['UV'].links):
                tree.links.new(coord.outputs[0], l.to_socket)
        elif n.type in {'UVMAP', 'NORMAL_MAP'} and not n.uv_map:
            n.uv_map = uv


def configure(mat, key, target, uv, source, include_bump):
    tree = mat.node_tree
    nodes, link = tree.nodes, tree.links.new
    if source:
        pin_source(mat, source)
    if key == NORMAL and not include_bump and nodes.get('LP Bump'):
        nodes['LP Bump'].inputs['Strength'].default_value = 0
    if key != NORMAL and key != 'AO_BAKE':
        bsdf = shader(mat)
        output = tree.get_output_node('CYCLES')
        emit = nodes.new('ShaderNodeEmission')
        c = emit.inputs['Color']
        if nodes.get('LP '+key):
            link(nodes['LP '+key].outputs[0], c)
        elif key in bsdf.inputs:
            sock = bsdf.inputs[key]
            if sock.is_linked:
                link(sock.links[0].from_socket, c)
            else:
                val = sock.default_value
                c.default_value = tuple(val) if hasattr(val, '__len__') else (val, val, val, 1)
        else:
            c.default_value = (DEFAULT[key],)*3 + (1,)
        link(emit.outputs[0], output.inputs['Surface'])
    if target:
        dest = nodes.new('ShaderNodeTexImage')
        dest.image = target
        nodes.active = dest


@contextmanager
def sandbox():
    # 使用獨立場景，避免使用者的取樣、物件選取和隱藏狀態影響烘焙。
    ctx = bpy.context
    scene = bpy.data.scenes.new("LP Bake")
    scene.render.engine = 'CYCLES'
    scene.cycles.samples = 1
    scene.cycles.use_denoising = False
    scene.render.bake.use_selected_to_active = False
    objects, materials = [], []

    def clone(mesh, sources):
        data = mesh.copy()
        obj = bpy.data.objects.new("LP Scratch", data)
        objects.append(obj)
        scene.collection.objects.link(obj)
        for i, src in enumerate(sources or [None]):
            m = src.copy() if src and shader(src) else material("LP Scratch", '', {}, values(src))
            materials.append(m)
            if i < len(data.materials):
                data.materials[i] = m
            else:
                data.materials.append(m)
        return obj

    try:
        with ctx.temp_override(scene=scene, view_layer=scene.view_layers[0]):
            yield clone
    finally:
        for obj in objects:
            data = obj.data
            bpy.data.objects.remove(obj, do_unlink=True)
            if not data.users:
                bpy.data.meshes.remove(data)
        for mat in materials:
            if not mat.users:
                bpy.data.materials.remove(mat)
        bpy.data.scenes.remove(scene)


def bake(mesh, sources, src_uv, dst_uv, out, key, margin, previous=None,
         distance=0., include_bump=False):
    with sandbox() as clone:
        ctx = bpy.context
        target = clone(mesh, sources if previous is None else [None]*max(1,len(mesh.materials)))
        src = target if previous is None else clone(previous, sources)
        for mat in src.data.materials:
            configure(mat, key, out if src == target else None, dst_uv, src_uv, include_bump)
        if src != target:
            for mat in target.data.materials:
                configure(mat, NORMAL, out, dst_uv, None, False)
        for layer in target.data.uv_layers:
            if layer.name == dst_uv:
                layer.active_render = True
                target.data.uv_layers.active = layer
                break
        else:
            raise ValueError("找不到烘焙目標 UV")
        ctx.view_layer.update()
        ctx.view_layer.objects.active = target
        target.select_set(True)
        src.select_set(True)
        selected = [target] if src == target else [src, target]
        kind = 'NORMAL' if key == NORMAL else 'AO' if key == 'AO_BAKE' else 'EMIT'
        with ctx.temp_override(object=target, active_object=target, selected_objects=selected,
                               selected_editable_objects=selected):
            status = bpy.ops.object.bake(type=kind, target='IMAGE_TEXTURES', uv_layer=dst_uv,
                normal_space='TANGENT', use_clear=True, margin=margin, margin_type='EXTEND',
                use_selected_to_active=(src != target), cage_extrusion=distance,
                max_ray_distance=distance*2)
            if 'FINISHED' not in status:
                raise RuntimeError("烘焙失敗 " + key)
