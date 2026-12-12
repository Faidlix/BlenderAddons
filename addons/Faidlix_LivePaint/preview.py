# 功能：為未套用的重建修改器提供暫時的獨立 UV 和材質。
# 用法：由 Live Paint 的同步計時器呼叫。來源物件不加入場景，原網格和工作圖維持不變。
import bpy
import numpy as np
from mathutils.bvhtree import BVHTree
from mathutils import Vector
from . import atlas as a, bake as b, worker

TAG = "faidlix_projection"
TYPES = {'REMESH', 'DECIMATE', 'BOOLEAN'}


def modifier(obj):
    return next((m for m in obj.modifiers if m.type=='NODES' and m.node_group
                 and m.node_group.get(TAG)), None)


def needed(obj):
    state = obj.faidlix_lp
    return state.auto and state.preview and any(
        m.show_viewport and m.type in TYPES for m in obj.modifiers)


def evaluated(obj):
    graph = bpy.context.evaluated_depsgraph_get()
    mesh = obj.evaluated_get(graph).data
    g=a.geometry(mesh,obj.faidlix_lp.layer)
    # 評估網格的 UV 可能已被上次預覽覆蓋，必須從基礎網格重新投射。
    g['uv'].fill(0)
    return g


def key(g, obj):
    s = obj.faidlix_lp
    return repr((a.signature(g,True),s.ray,s.snapshot.session_uid,
                 [(k,im.session_uid) for k,im in b.maps(s.work).items()]))


def clear(obj):
    mod = modifier(obj)
    if not mod:
        return
    tree = mod.node_group
    cache = tree.nodes['LP Source'].inputs['Object'].default_value
    mat = tree.nodes['LP Material'].inputs['Material'].default_value
    for slot in obj.material_slots:
        if slot.link=='OBJECT' and slot.material==mat:
            slot.material=obj.faidlix_lp.work
    obj.modifiers.remove(mod)
    if tree.users:
        return
    bpy.data.node_groups.remove(tree)
    if cache and not cache.users:
        mesh = cache.data
        bpy.data.objects.remove(cache)
        if not mesh.users:
            bpy.data.meshes.remove(mesh)
    if mat and not mat.users:
        images = list(b.maps(mat).values())
        bpy.data.materials.remove(mat)
        for im in images:
            if im.get(TAG) and not im.users:
                bpy.data.images.remove(im)


def build(obj, g, coords, result=None):
    """在修改器堆疊末端只附加面角屬性和材質，保留上游幾何。"""
    clear(obj)
    tree = bpy.data.node_groups.new("LP Preview", 'GeometryNodeTree')
    tree[TAG] = True
    tree.interface.new_socket(name='Geometry', in_out='INPUT',socket_type='NodeSocketGeometry')
    tree.interface.new_socket(name='Geometry', in_out='OUTPUT',socket_type='NodeSocketGeometry')
    def node(kind,x,y):
        n = tree.nodes.new(kind)
        n.location = (x,y)
        return n
    link = tree.links.new
    inp = node('NodeGroupInput',-250,300)
    out = node('NodeGroupOutput',650,300)
    src = node('GeometryNodeObjectInfo',-800,40)
    src.name = 'LP Source'
    mesh = worker.rebuild(dict(g,uv=coords), 'LP Preview UV')
    ref = bpy.data.objects.new("LP UV Cache",mesh)
    src.inputs['Object'].default_value = ref
    attr = node('GeometryNodeInputNamedAttribute',-800,-230)
    attr.data_type='FLOAT_VECTOR'
    attr.inputs['Name'].default_value='Source'
    sample = node('GeometryNodeSampleIndex',-460,20)
    sample.domain='CORNER'
    sample.data_type='FLOAT_VECTOR'
    link(src.outputs['Geometry'],sample.inputs['Geometry'])
    link(attr.outputs['Attribute'],sample.inputs['Value'])
    link(node('GeometryNodeInputIndex',-750,-420).outputs[0],sample.inputs['Index'])
    store = node('GeometryNodeStoreNamedAttribute',-30,310)
    store.domain='CORNER'
    store.data_type='FLOAT2'
    name=obj.faidlix_lp.layer
    store.inputs['Name'].default_value=name
    link(inp.outputs[0],store.inputs['Geometry'])
    link(sample.outputs['Value'],store.inputs['Value'])
    mat = obj.faidlix_lp.work.copy()
    mat.name = "LP Preview"
    nodes = mat.node_tree.nodes
    nodes['LP UV'].uv_map = name
    if nodes.get('LP Tangent'):
        nodes['LP Tangent'].uv_map = name
    if result is not None:
        for k,rgba in result.items():
            im = b.image("LP Preview "+k,rgba.shape[0],k)
            im[TAG]=True
            b.write(im,rgba)
            nodes['LP '+k].image=im
        tree['ready']=key(g,obj)
    nodes.active=nodes['LP Base Color']
    assign = node('GeometryNodeSetMaterial',280,310)
    assign.name='LP Material'
    assign.inputs['Material'].default_value=mat
    link(store.outputs[0],assign.inputs['Geometry'])
    link(assign.outputs[0],out.inputs[0])
    mod=obj.modifiers.new("LP 即時預覽（勿套用）",'NODES')
    mod.node_group=tree
    mod.show_render=False
    mod.show_in_editmode=False
    for slot in obj.material_slots:
        if slot.link=='OBJECT' and slot.material==obj.faidlix_lp.work:
            slot.material=mat


def quick(obj, g):
    # 先利用每面中心的最近舊三角形取色。背景工作完成後以逐像素結果替換。
    old=obj.data
    if len(g['count'])>30000:
        return
    tri=a.read(old.loop_triangles,'loops',3)
    vi=a.read(old.loops,'vertex_index')[tri]
    xyz=a.read(old.vertices,'co',3,np.float32)
    tree=BVHTree.FromPolygons(xyz.tolist(),vi.tolist(),all_triangles=True)
    uv=a.uv_array(old,obj.faidlix_lp.layer)[tri].mean(axis=1)
    starts=np.cumsum(g['count'])-g['count']
    centers=np.add.reduceat(g['xyz'][g['vi']],starts,axis=0)/g['count'][:,None]
    ids=[tree.find_nearest(Vector(co))[2] for co in centers]
    build(obj,g,np.repeat(uv[ids],g['count'],axis=0))


def finish(obj,g,result):
    size=next(iter(result.values())).shape[0]
    uv,_=a.layout(g['count'],size)
    build(obj,g,uv,result)
    obj.faidlix_lp.message=f"修改器預覽已同步 {len(g['count'])} 面"
