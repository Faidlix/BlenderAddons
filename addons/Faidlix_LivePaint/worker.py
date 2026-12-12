# 功能：在獨立 Blender 程序處理改面後的重投影。入口由主程式傳入暫存資料夾。
# 用法：blender --background --factory-startup --disable-autoexec --python worker.py -- <目錄>
import sys
from pathlib import Path
import numpy as np
import bpy

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import atlas as a
    import bake as b
else:
    from . import atlas as a, bake as b


def rebuild(g, name):
    mesh = bpy.data.meshes.new(name)
    mesh.vertices.add(len(g['xyz']))
    mesh.vertices.foreach_set("co", g['xyz'].ravel())
    mesh.loops.add(len(g['vi']))
    mesh.loops.foreach_set('vertex_index', g['vi'])
    mesh.polygons.add(len(g['count']))
    starts = np.cumsum(g['count'], dtype=np.int32) - g['count']
    mesh.polygons.foreach_set('loop_start', starts)
    mesh.polygons.foreach_set('use_smooth', g['smooth'])
    mesh.update(calc_edges=True)
    a.set_uv(mesh, "Source", g['uv'])
    return mesh


def fill_misses(mesh, new, size, old, rgba, dst, key):
    """只修補射線沒有命中的像素，黑色筆畫的 Alpha 為 1，必須原樣保留。"""
    from mathutils.bvhtree import BVHTree
    from mathutils import Vector
    grid = int(np.ceil(np.sqrt(len(new['count']))))
    pitch = size // grid
    n = len(new['count'])
    # 先排除圖集右方、下方和最後一排的空格。
    usable = grid*pitch
    mask = dst[:usable,:usable,3] < .5
    mask[(n//grid)*pitch:, (n%grid)*pitch:] = False
    if not mask.any():
        return
    if key == b.NORMAL:
        dst[:usable,:usable][mask] = (.5,.5,1.,1.)
        return
    starts = np.cumsum(new['count'])-new['count']
    tree = None
    for row in range(grid):
        offset = row*pitch
        y,x = np.nonzero(mask[offset:offset+pitch])
        if not len(x):
            continue
        ids, inverse = np.unique(row*grid+x//pitch,return_inverse=True)
        if tree is None:
            centers = np.add.reduceat(new['xyz'][new['vi']],starts,axis=0)/new['count'][:,None]
            tri = a.read(mesh.loop_triangles,'loops',3)
            vi = old['vi'][tri]
            tree = BVHTree.FromPolygons(old['xyz'].tolist(),vi.tolist(),all_triangles=True)
            texel = np.clip((old['uv'][tri].mean(1)*size).astype(int),0,size-1)
        nearest = [tree.find_nearest(Vector(centers[f]))[2] for f in ids]
        u,v=texel[nearest].T
        dst[offset+y,x] = rgba[v,u][inverse]


def transfer(old, new, layers, ray):
    """以保留的面角 UV 重新取樣，UV 已破壞時使用舊幾何作為射線來源。"""
    size = next(iter(layers.values())).shape[0]
    uv, margin = a.layout(new['count'], size)
    valid = a.inherited(old, new, size)
    missing = np.flatnonzero(~valid)
    borders = a.edge_sources(old, new, missing) if len(missing) and valid.any() else {}
    project = (len(missing) > len(borders))
    # 格距未變時保留逐面完全一致的像素，避免反覆轉圖造成模糊。
    grid = int(np.ceil(np.sqrt(len(new['count']))))
    w = size // grid
    exact = np.zeros(len(new['count']), dtype=bool)
    if size // int(np.ceil(np.sqrt(len(old['count'])))) == w:
        starts = np.cumsum(new['count']) - new['count']
        equal = (new['uv'] == uv).all(1)
        exact = valid & np.logical_and.reduceat(equal, starts)
    if borders and np.count_nonzero(exact) + len(borders) == len(exact):
        for key, rgba in layers.items():
            dst = rgba.copy()
            patch(key, rgba, dst, borders, uv, len(exact))
            yield key, dst
        return
    mesh = rebuild(new, 'LP Current')
    previous = rebuild(old, 'LP Last') if project else None
    a.set_uv(mesh, "Target", uv)
    dist = ray or max(.00001, float(np.linalg.norm(np.ptp(old['xyz'],axis=0))) * .025)
    try:
        for key, rgba in layers.items():
            src = b.image("Source", size, key)
            out = bpy.data.images.new("Destination",size,size,alpha=True,float_buffer=True)
            out.colorspace_settings.name=src.colorspace_settings.name
            b.write(src, rgba)
            mat = b.material("Working", "Source", {key:src} if key != "AO" else
                             {b.BASE:src, key:src})
            try:
                b.bake(mesh, [mat], 'Source', 'Target', out, key, margin, previous, dist)
                dst = b.pixels(out)
                if project:
                    fill_misses(previous,new,size,old,rgba,dst,key)
                if exact.any():
                    # 分列處理，避免一次建立整張 4K 圖的額外暫存副本。
                    for row in range(grid):
                        columns = np.flatnonzero(exact[row*grid:(row+1)*grid])
                        if columns.size:
                            x = (columns[:,None]*w + np.arange(w)).ravel()
                            sl = slice(row*w, (row+1)*w)
                            dst[sl, x] = rgba[sl, x]
                if borders:
                    patch(key, rgba, dst, borders, uv, len(exact))
                yield key, dst
            finally:
                bpy.data.materials.remove(mat)
                bpy.data.images.remove(src)
                bpy.data.images.remove(out)
    finally:
        bpy.data.meshes.remove(mesh)
        if previous:
            bpy.data.meshes.remove(previous)


def patch(key, rgba, dst, borders, uv, count):
    if key != b.NORMAL:
        a.fill_edges(rgba, dst, borders, uv, count)
        return
    grid = int(np.ceil(np.sqrt(count)))
    w = dst.shape[0] // grid
    for f in borders:
        y, x = divmod(f, grid)
        dst[y*w:(y+1)*w, x*w:(x+1)*w] = (.5,.5,1.,1.)


def run(folder):
    with np.load(folder / "mesh.npz", allow_pickle=False) as z:
        old = {k[4:]: z[k] for k in z.files if k.startswith("old_")}
        new = {k[4:]: z[k] for k in z.files if k.startswith("new_")}
        layers = {k: np.load(folder / (k + ".npy"), mmap_mode='r', allow_pickle=False)
                  for k in b.DEFAULT if (folder / (k + ".npy")).exists()}
        for key, dst in transfer(old, new, layers, float(z['ray'])):
            np.save(folder / ('out_' + key + '.npy'), dst, allow_pickle=False)


if __name__ == '__main__':
    run(Path(sys.argv[-1]))
