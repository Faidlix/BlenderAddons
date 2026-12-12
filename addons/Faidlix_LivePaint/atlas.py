# 功能：建立互不重疊的工作 UV，追蹤拓撲並修補新面。
# 用法：由 Live Paint 主程式及背景重投影程序呼叫，所有座標皆為物件空間。
import math
import zlib
import numpy as np


def read(items, prop, width=1, dtype=np.int32):
    a = np.empty(len(items) * width, dtype=dtype)
    items.foreach_get(prop, a)
    return a.reshape(-1, width) if width != 1 else a


def uv_array(mesh, name):
    return read(mesh.uv_layers[name].uv, 'vector', 2, np.float32)


def geometry(mesh, name):
    return dict(xyz=read(mesh.vertices, 'co', 3, np.float32),
                vi=read(mesh.loops, 'vertex_index'),
                count=read(mesh.polygons, 'loop_total'),
                smooth=read(mesh.polygons, 'use_smooth', 1, np.bool_),
                uv=uv_array(mesh, name) if name in mesh.uv_layers else
                np.zeros((len(mesh.loops), 2), np.float32))


def signature(g, include_coords=False):
    keys = ('vi', 'count', 'uv', 'xyz', 'smooth') if include_coords else ('vi', 'count', 'uv')
    return tuple((len(g[k]), zlib.crc32(g[k])) for k in keys)


def set_uv(mesh, name, xy):
    layer = mesh.uv_layers.get(name) or mesh.uv_layers.new(name=name, do_init=False)
    if not layer or layer.name != name:
        raise ValueError("無法建立工作 UV，請檢查可用的 UV 層數")
    layer.uv.foreach_set('vector', np.ascontiguousarray(xy, np.float32).ravel())
    mesh.update()


def layout(count, size):
    """每面一格，像素中心對齊。保留至少一圈像素，避免小面反轉。"""
    if not len(count):
        raise ValueError("模型沒有面")
    grid = math.ceil(math.sqrt(len(count)))
    pitch = size // grid
    if pitch < 4:
        raise ValueError(f"{size} 貼圖空間不足，請提高解析度或分割物件")
    margin = min(3, max(1, pitch // 8))
    starts = np.cumsum(count) - count
    face = np.repeat(np.arange(len(count)), count)
    corner = np.arange(len(face)) - starts[face]
    # 四邊形與三角形直接查表，其他多邊形映射到凸多邊形。
    unit = np.array(((0, 0), (1, 0), (1, 1), (0, 1)), np.float32)[corner % 4]
    unit[(count[face] == 3) & (corner == 2)] = (0.5, 1)
    ng = count[face] > 4
    if ng.any():
        angle = corner[ng] * (2 * np.pi) / count[face[ng]]
        unit[ng] = np.stack((np.cos(angle), np.sin(angle)), axis=1) * .5 + .5
    origin = np.stack((face % grid, face // grid), axis=1) * pitch
    uv = (origin + margin + .5 + unit * (pitch - 2 * margin - 1)) / size
    return uv.astype(np.float32), margin


def inherited(old, new, size):
    # 判斷每個新面是否仍在單一舊格內，細分或翻面後可直接沿用其插值座標。
    n = len(old['count'])
    grid = math.ceil(math.sqrt(n))
    step = size // grid
    p = new['uv'] * size
    starts = np.cumsum(new['count']) - new['count']
    lo, hi = (op.reduceat(p, starts, axis=0) for op in (np.minimum, np.maximum))
    tiles = np.floor(lo / step)
    valid = ((tiles == np.floor(hi / step)).all(1) & (tiles >= 0).all(1)
             & (tiles < grid).all(1) & (tiles[:, 0] + grid * tiles[:, 1] < n))
    nxt = np.arange(len(p)) + 1
    nxt[np.cumsum(new['count']) - 1] = starts
    cross = p[:, 0].astype(float) * p[nxt, 1] - p[:, 1].astype(float) * p[nxt, 0]
    return valid & (abs(np.add.reduceat(cross, starts)) > .00001)


def edge_sources(old, new, missing):
    """找出補面邊界與舊面的對應，優先使用未變的位置，避免重編索引造成誤配。"""
    if not len(missing):
        return {}
    def keys(g):
        return [v.tobytes() for v in g['xyz']]
    def edges(g, start, length):
        for j in range(length):
            yield start + j, start + (j + 1) % length
    prev, now = keys(old), keys(new)
    edges_uv = {}
    for a, n in zip(np.cumsum(old['count']) - old['count'], old['count']):
        for i, j in edges(old, a, n):
            k = prev[old['vi'][i]], prev[old['vi'][j]]
            edges_uv[k] = (old['uv'][i], old['uv'][j])
            edges_uv[k[::-1]] = edges_uv[k][::-1]
    borders = {}
    starts = np.cumsum(new['count']) - new['count']
    for f in missing:
        links = []
        for i, j in edges(new, starts[f], new['count'][f]):
            k = now[new['vi'][i]], now[new['vi'][j]]
            if k in edges_uv:
                links.append((i, j, *edges_uv[k]))
        if links:
            borders[f] = links
    return borders


def fill_edges(src, dst, borders, uv, count):
    """依到各邊的距離加權取樣，讓 Bridge 的顏色沿邊逐點延續。"""
    size = dst.shape[0]
    grid = math.ceil(math.sqrt(count))
    w = size // grid
    for face, links in borders.items():
        a, b = face % grid * w, face // grid * w
        for row in range(b, b+w, 64):
            x, y = np.meshgrid(np.arange(a, a+w), np.arange(row, min(row+64, b+w)))
            p = np.stack((x, y), -1) + .5
            col = np.zeros((*x.shape, 4), np.float32)
            total = np.zeros((*x.shape, 1), np.float32)
            for i, j, u, v in links:
                edge = (uv[j] - uv[i]) * size
                delta = p - uv[i] * size
                t = np.clip((delta @ edge) / max(1e-9, edge @ edge), 0, 1)[..., None]
                weight = 1 / (np.linalg.norm(delta - t * edge, axis=-1, keepdims=True) + .001)
                pix = np.clip(((u + t * (v-u)) * size).astype(int), 0, size-1)
                col += src[pix[..., 1], pix[..., 0]] * weight
                total += weight
            dst[y, x] = col / total
