"""Export selected Blender objects, Actions, and used textures as an FBX ZIP.

Use the Faidlix sidebar button to open the export dialog; configure FBX, Action,
Unity loop, material, and texture options there before exporting. FBX: Include
groups scope counts and optional object type filters in collapsible sections.
Animation is enabled only for animated export targets. Texture export
packs included images and saves the .blend before producing the ZIP.
"""

bl_info = {
    "name": "Faidlix_Fbx ZipExporter",
    "author": "Faidlix",
    "version": (1, 8, 15),
    "blender": (5, 2, 0),
    "location": "View3D > Sidebar > Faidlix",
    "description": "Export FBX with adjustable Blender FBX options and package used textures into a ZIP.",
    "category": "Import-Export",
}

import hashlib
import json
import os
import shutil
import tempfile
import time
import zipfile
from datetime import datetime
from urllib.parse import urlsplit, urlunsplit

import bpy
from bpy.props import (
    BoolProperty,
    CollectionProperty,
    EnumProperty,
    FloatProperty,
    IntProperty,
    PointerProperty,
    StringProperty,
)
from bpy.types import Menu, Operator, Panel, PropertyGroup, UIList
from bpy_extras.io_utils import ExportHelper
from bl_operators.presets import AddPresetBase


ADDON_VERSION = (1, 8, 15)
PACKAGE_ID = "faidlix_fbx_zip_exporter"
ACTION_LOOP_KEY = "_faidlix_action_loop"
REPOSITORY_URL = (
    "https://raw.githubusercontent.com/Faidlix/"
    "BlenderAddons/main/repository/index.json"
)
_UPDATE_STATUS = ""
_UPDATE_STATUS_GENERATION = 0


class _ExportProgress:
    """Show package progress in Blender's native status bar."""

    def __init__(self, context):
        self.window_manager = context.window_manager
        self.workspace = getattr(context, "workspace", None)
        self.active = False

    def begin(self, text="準備打包"):
        self.window_manager.progress_begin(0, 100)
        self.active = True
        self.update(0, text)

    def update(self, value, text):
        if not self.active:
            return
        value = max(0, min(100, int(value)))
        self.window_manager.progress_update(value)
        if self.workspace:
            self.workspace.status_text_set(
                f"Faidlix FBX ZIP：{text}  {value}%"
            )

    def end(self):
        if not self.active:
            return
        try:
            self.window_manager.progress_end()
        finally:
            if self.workspace:
                self.workspace.status_text_set(None)
            self.active = False


def _redraw_ui():
    for window in getattr(bpy.context.window_manager, "windows", ()):
        for area in window.screen.areas:
            area.tag_redraw()


def _set_update_status(text, clear_after=4.0):
    global _UPDATE_STATUS, _UPDATE_STATUS_GENERATION
    _UPDATE_STATUS = text
    _UPDATE_STATUS_GENERATION += 1
    generation = _UPDATE_STATUS_GENERATION
    _redraw_ui()
    if clear_after:
        def clear_status():
            global _UPDATE_STATUS
            if generation == _UPDATE_STATUS_GENERATION:
                _UPDATE_STATUS = ""
                _redraw_ui()
            return None
        bpy.app.timers.register(clear_status, first_interval=clear_after)


def _normalized_url(value):
    parts = urlsplit(value or "")
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), "", ""))


def _fresh_repository_url():
    return f"{REPOSITORY_URL}?cache={int(time.time())}"


def _repository(context):
    for index, repo in enumerate(context.preferences.extensions.repos):
        if _normalized_url(repo.remote_url) == _normalized_url(REPOSITORY_URL):
            return index, repo
    return None, None


def _ensure_repository(context):
    index, repo = _repository(context)
    if repo is not None:
        repo.enabled = True
        repo.use_sync_on_startup = True
        repo.remote_url = _fresh_repository_url()
        return index, repo
    result = bpy.ops.preferences.extension_repo_add(
        name="Faidlix Blender Add-ons",
        remote_url=_fresh_repository_url(),
        use_sync_on_startup=True,
        type='REMOTE',
    )
    return _repository(context) if result == {'FINISHED'} else (None, None)


def _version(value):
    try:
        return tuple(int(part) for part in value.split("."))
    except (AttributeError, TypeError, ValueError):
        return ()


def _repository_index(repo):
    path = os.path.join(repo.directory, ".blender_ext", "index.json")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {"data": []}


def _latest_version(index_data):
    versions = [
        _version(item.get("version"))
        for item in index_data.get("data", [])
        if item.get("id") == PACKAGE_ID
    ]
    return max((version for version in versions if version), default=())


def _object_images(objects):
    return list(dict.fromkeys(node.image for node in _used_image_nodes(objects)))


def _material_slots(objects):
    """Yield material slots that are actually assigned to exported geometry."""
    for obj in objects:
        used_slots = None
        if obj.type == 'MESH' and obj.data.polygons:
            used_slots = {polygon.material_index for polygon in obj.data.polygons}
        for slot_index, slot in enumerate(getattr(obj, "material_slots", ())):
            if used_slots is not None and slot_index not in used_slots:
                continue
            if slot.material:
                yield slot.material


def _all_image_nodes(objects):
    result = []
    seen_nodes = set()

    def visit_tree(tree):
        for node in tree.nodes:
            pointer = node.as_pointer()
            if pointer in seen_nodes:
                continue
            seen_nodes.add(pointer)
            if node.type == 'GROUP' and node.node_tree:
                visit_tree(node.node_tree)
            if getattr(node, "image", None):
                result.append(node)

    seen_materials = set()
    for material in _material_slots(objects):
        if material.as_pointer() in seen_materials:
            continue
        seen_materials.add(material.as_pointer())
        if material.use_nodes and material.node_tree:
            visit_tree(material.node_tree)
    return result


def _all_material_images(objects):
    return list(dict.fromkeys(node.image for node in _all_image_nodes(objects)))


def _used_image_nodes(objects):
    """Walk backwards from active material outputs, including nested groups."""
    result, visited = [], set()

    def socket_walk(socket, parents=()):
        for link in socket.links:
            if not getattr(link, 'is_valid', True) or getattr(link, 'is_muted', False):
                continue
            node, output = link.from_node, link.from_socket
            key = (node.as_pointer(), output.identifier, tuple(n.as_pointer() for n in parents))
            if key in visited:
                continue
            visited.add(key)
            if node.mute:
                for internal in node.internal_links:
                    if internal.to_socket == output:
                        socket_walk(internal.from_socket, parents)
                continue
            if node.type == 'GROUP' and node.node_tree:
                for group_output in node.node_tree.nodes:
                    if group_output.type == 'GROUP_OUTPUT' and group_output.is_active_output:
                        index = list(node.outputs).index(output)
                        if index < len(group_output.inputs):
                            socket_walk(group_output.inputs[index], parents + (node,))
                continue
            if node.type == 'GROUP_INPUT' and parents:
                index = list(node.outputs).index(output)
                if index < len(parents[-1].inputs):
                    socket_walk(parents[-1].inputs[index], parents[:-1])
                continue
            if getattr(node, 'image', None) and node not in result:
                result.append(node)
            for input_socket in node.inputs:
                socket_walk(input_socket, parents)

    for material in _material_slots(objects):
        if not material or not material.use_nodes or not material.node_tree:
            continue
        for node in material.node_tree.nodes:
            if node.type == 'OUTPUT_MATERIAL' and node.is_active_output:
                for input_socket in node.inputs:
                    socket_walk(input_socket)
    return result


_OBJECT_TYPES = (
    ("EMPTY", "Empty", ""),
    ("CAMERA", "Camera", ""),
    ("LIGHT", "Light", ""),
    ("ARMATURE", "Armature", ""),
    ("MESH", "Mesh", ""),
    ("OTHER", "Other", ""),
)


def _effective_object_types(operator):
    return operator.object_types or {identifier for identifier, _, _ in _OBJECT_TYPES}


def _update_export_scope(operator, context):
    if getattr(getattr(context, "space_data", None), "type", None) != 'FILE_BROWSER':
        return
    objects = _export_objects(context, operator)
    _refresh_action_items(context.window_manager, objects, preserve=True)
    _refresh_material_items(context.window_manager, objects, preserve=True)
    _refresh_texture_items(context.window_manager, objects, operator.package_all_textures, preserve=True)


def _object_type_checkbox(identifier, label):
    def set_enabled(operator, enabled):
        types = operator.object_types
        if enabled:
            types.add(identifier)
        else:
            types.discard(identifier)
        operator.object_types = types

    return BoolProperty(
        name=label,
        get=lambda operator: identifier in operator.object_types,
        set=set_enabled,
        options={'SKIP_SAVE'},
    )


def _include_scope_counts(view_layer):
    selected = visible = 0
    for obj in view_layer.objects:
        selected += obj.select_get(view_layer=view_layer)
        visible += obj.visible_get(view_layer=view_layer)
    active = view_layer.active_layer_collection
    return selected, visible, len(active.collection.all_objects) if active else 0


def _export_objects(context, operator):
    collection = (context.view_layer.active_layer_collection.collection
                  if operator.use_active_collection else bpy.data.collections.get(operator.collection))
    objects = list(collection.all_objects) if collection else list(context.view_layer.objects)
    if operator.use_selection:
        objects = [obj for obj in objects if obj.select_get()]
    if operator.use_visible:
        objects = [obj for obj in objects if obj.visible_get()]
    types = _effective_object_types(operator)
    return [obj for obj in objects if obj.type in types
            or (obj.type not in {'EMPTY', 'CAMERA', 'LIGHT', 'ARMATURE', 'MESH'} and 'OTHER' in types)]


def _has_animation(objects, action_items):
    if action_items:
        return True
    for obj in objects:
        data = obj.data
        for owner in (obj, data, getattr(data, "shape_keys", None)):
            anim = getattr(owner, "animation_data", None)
            if anim and (anim.action or any(track.strips for track in anim.nla_tracks) or anim.drivers):
                return True
    return False


def _input(node, *names):
    for name in names:
        if node.inputs.get(name):
            return node.inputs.get(name)
    return None


def _linked_image(socket):
    if not socket or not socket.is_linked:
        return None
    node = socket.links[0].from_node
    image = getattr(node, "image", None)
    if image:
        return image
    if node.bl_idname == "ShaderNodeNormalMap":
        return _linked_image(node.inputs.get("Color"))
    return None


def _named_image(material, keywords):
    for node in material.node_tree.nodes:
        image = getattr(node, "image", None)
        label = f"{node.name} {node.label}".lower()
        if image and any(keyword in label for keyword in keywords):
            return image
    return None


def _prepare_unity_standard_materials(objects):
    """Temporarily replace object materials with Unity Standard-friendly nodes."""
    restore = []
    copied_by_material = {}
    for obj in objects:
        if not hasattr(obj, "material_slots"):
            continue
        for slot_index, slot in enumerate(obj.material_slots):
            source = slot.material
            if not source:
                continue
            if source.name not in copied_by_material:
                copied = source.copy()
                copied.use_nodes = True
                tree = copied.node_tree
                tree.nodes.clear()
                output = tree.nodes.new("ShaderNodeOutputMaterial")
                bsdf = tree.nodes.new("ShaderNodeBsdfPrincipled")
                tree.links.new(bsdf.outputs.get("BSDF"), output.inputs.get("Surface"))

                source_tree = source.node_tree if source.use_nodes and source.node_tree else None
                source_bsdf = next((n for n in source_tree.nodes if n.bl_idname == "ShaderNodeBsdfPrincipled"), None) if source_tree else None
                mappings = {
                    "Base Color": (("Base Color",), ("base", "albedo", "diffuse", "color")),
                    "Metallic": (("Metallic",), ("metal",)),
                    "Roughness": (("Roughness",), ("rough",)),
                    "Emission Color": (("Emission Color", "Emission"), ("emission", "glow")),
                    "Alpha": (("Alpha",), ("alpha", "opacity")),
                }
                for target_name, (source_names, keywords) in mappings.items():
                    target = _input(bsdf, target_name)
                    image = _linked_image(_input(source_bsdf, *source_names)) if source_bsdf else None
                    if image and target:
                        tex = tree.nodes.new("ShaderNodeTexImage")
                        tex.image = image
                        tex.name = f"Unity_{target_name.replace(' ', '_')}"
                        tree.links.new(tex.outputs.get("Color"), target)
                    elif source_bsdf and target:
                        source_input = _input(source_bsdf, *source_names)
                        if source_input and not source_input.is_linked:
                            target.default_value = source_input.default_value

                normal_image = _linked_image(_input(source_bsdf, "Normal")) if source_bsdf else None
                normal_input = _input(bsdf, "Normal")
                if normal_image and normal_input:
                    tex = tree.nodes.new("ShaderNodeTexImage")
                    tex.image = normal_image
                    tex.name = "Unity_Normal"
                    normal = tree.nodes.new("ShaderNodeNormalMap")
                    tree.links.new(tex.outputs.get("Color"), normal.inputs.get("Color"))
                    tree.links.new(normal.outputs.get("Normal"), normal_input)
                copied_by_material[source.name] = copied
            restore.append((obj, slot_index, source))
            obj.material_slots[slot_index].material = copied_by_material[source.name]
    return restore


def _restore_materials(restore):
    for obj, slot_index, material in reversed(restore):
        if slot_index < len(obj.material_slots):
            obj.material_slots[slot_index].material = material


_SYNC_PROPERTIES = (
    "use_selection", "use_visible", "use_active_collection", "collection", "object_types", "global_scale",
    "apply_unit_scale", "apply_scale_options", "axis_forward", "axis_up", "use_space_transform",
    "bake_space_transform", "use_mesh_modifiers", "use_mesh_modifiers_render", "mesh_smooth_type",
    "colors_type", "prioritize_active_color", "use_subsurf", "use_mesh_edges", "use_tspace", "use_triangles",
    "use_custom_props", "add_leaf_bones", "primary_bone_axis", "secondary_bone_axis", "use_armature_deform_only",
    "armature_nodetype", "bake_anim", "bake_anim_use_all_bones", "bake_anim_use_nla_strips", "bake_anim_use_all_actions",
    "bake_anim_force_startend_keying", "bake_anim_step", "bake_anim_simplify_factor", "path_mode", "embed_textures",
    "batch_mode", "use_batch_own_dir", "use_metadata",
)


def _native_fbx_properties():
    return bpy.context.window_manager.operator_properties_last("EXPORT_SCENE_OT_fbx")


def _sync_from_native(operator):
    native = _native_fbx_properties()
    copied = 0
    for name in _SYNC_PROPERTIES:
        if hasattr(operator, name) and hasattr(native, name):
            try:
                setattr(operator, name, getattr(native, name))
                copied += 1
            except (TypeError, ValueError):
                pass
    return copied


def _sync_to_native(operator):
    native = _native_fbx_properties()
    copied = 0
    for name in _SYNC_PROPERTIES:
        if hasattr(operator, name) and hasattr(native, name):
            try:
                setattr(native, name, _effective_object_types(operator) if name == "object_types" else getattr(operator, name))
                copied += 1
            except (TypeError, ValueError):
                pass
    return copied


def _preset_dir():
    try:
        scripts = bpy.utils.user_resource("SCRIPTS", create=False)
        path = os.path.join(scripts, "presets", "fbx_zip")
        os.makedirs(path, exist_ok=True)
        return path
    except (OSError, PermissionError):
        # A portable/locked Blender install may not allow writing to its
        # scripts directory. Keep presets beside this add-on in that case.
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "presets")
        os.makedirs(path, exist_ok=True)
        return path


def _preset_path(name):
    safe = "".join(c for c in name.strip() if c.isalnum() or c in "-_ ").strip()
    if not safe:
        raise ValueError("預設集名稱不能為空")
    return os.path.join(_preset_dir(), safe + ".json")


def _preset_data(operator):
    data = {}
    for name in _SYNC_PROPERTIES:
        value = getattr(operator, name, None)
        if isinstance(value, set):
            value = sorted(value)
        data[name] = value
    data.update({
        "package_textures": getattr(operator, "package_textures", True),
        "package_all_textures": getattr(operator, "package_all_textures", False),
        "keep_fbx": getattr(operator, "keep_fbx", True),
        "select_actions": getattr(operator, "select_actions", True),
    })
    return data


def _apply_preset(operator, data):
    for name, value in data.items():
        if not hasattr(operator, name):
            continue
        try:
            if name == "object_types":
                value = set(value)
            setattr(operator, name, value)
        except (TypeError, ValueError):
            pass


def _default_texture_name(image):
    raw = os.path.basename(bpy.path.abspath(image.filepath)) or image.name
    raw = raw.replace("\\", "_").replace("/", "_")
    if image.source in {'GENERATED', 'VIEWER'} or image.is_dirty:
        raw = os.path.splitext(raw)[0] + '.png'
    if not os.path.splitext(raw)[1]:
        raw += ".png"
    return raw


def _safe_output_name(value, fallback="texture.png"):
    name = os.path.basename((value or "").strip()).replace("\\", "_").replace("/", "_")
    if not name:
        name = fallback
    fallback_ext = os.path.splitext(fallback)[1] or ".png"
    stem, extension = os.path.splitext(name)
    if not extension or extension.lower() != fallback_ext.lower():
        name = (stem or name) + fallback_ext
    return name


def _write_packed_image(image, destination):
    copied = None
    try:
        if image.packed_file and not image.is_dirty:
            with open(destination, 'wb') as handle:
                handle.write(image.packed_file.data)
        else:
            copied = image.copy()
            copied.file_format = 'PNG'
            copied.filepath_raw = destination
            copied.save()
        return os.path.isfile(destination)
    finally:
        if copied:
            bpy.data.images.remove(copied)


def _save_blend_with_packed_textures(output_zip):
    if bpy.data.filepath:
        result = bpy.ops.wm.save_mainfile(filepath=bpy.data.filepath)
    else:
        stem = os.path.splitext(output_zip)[0]
        blend_path = stem + ".blend"
        number = 1
        while os.path.lexists(blend_path):
            blend_path = f"{stem}_{number:03d}.blend"
            number += 1
        result = bpy.ops.wm.save_as_mainfile(filepath=blend_path)
    if result != {'FINISHED'}:
        raise RuntimeError("無法儲存 .blend，已取消 ZIP 匯出")


_ACTION_LOOP_UPDATE = False


def _action_loop_state(action):
    """Read the loop flag shared with Faidlix Action Editor."""
    if action is None:
        return False
    return bool(action.get(ACTION_LOOP_KEY, getattr(action, "use_cyclic", False)))


def _store_action_loop_state(action, enabled):
    """Persist one Action loop flag without importing another Faidlix add-on."""
    if action is None or not getattr(action, "is_editable", action.library is None):
        return False
    enabled = bool(enabled)
    action[ACTION_LOOP_KEY] = enabled
    action.use_cyclic = enabled
    action.update_tag()
    return True


def _update_action_loop(item, context):
    """Save UI changes and keep duplicate rows for the same Action synchronized."""
    global _ACTION_LOOP_UPDATE
    if _ACTION_LOOP_UPDATE:
        return
    action = bpy.data.actions.get(item.action_name)
    if not _store_action_loop_state(action, item.unity_loop_pose):
        return
    window_manager = getattr(context, "window_manager", None)
    if window_manager is None:
        return
    _ACTION_LOOP_UPDATE = True
    try:
        for sibling in window_manager.fbxzip_action_items:
            if sibling != item and sibling.action_name == item.action_name:
                sibling.unity_loop_pose = item.unity_loop_pose
    finally:
        _ACTION_LOOP_UPDATE = False


class FBXZIP_PG_action_item(PropertyGroup):
    action_name: StringProperty(name="Action")
    object_name: StringProperty(name="Object")
    slot_identifier: StringProperty(name="Slot")
    include: BoolProperty(name="", default=True)
    export_name: StringProperty(name="Unity Clip")
    unity_loop_pose: BoolProperty(name="Loop Pose", default=False, update=_update_action_loop)
    loop_read_only: BoolProperty(default=False)
    frame_start: FloatProperty()
    frame_end: FloatProperty()


class FBXZIP_PG_texture_item(PropertyGroup):
    image_name: StringProperty(name="Image")
    include: BoolProperty(name="", default=True)
    output_name: StringProperty(name="ZIP Filename")
    default_name: StringProperty()


_MATERIAL_NAME_UPDATE = False


def _update_material_name(item, _context):
    global _MATERIAL_NAME_UPDATE
    if _MATERIAL_NAME_UPDATE:
        return
    material = item.material
    if not material or material.library:
        return
    requested = item.output_name.strip()
    if not requested:
        requested = material.name
    material.name = requested
    if item.output_name != material.name:
        _MATERIAL_NAME_UPDATE = True
        try:
            item.output_name = material.name
        finally:
            _MATERIAL_NAME_UPDATE = False


class FBXZIP_PG_material_item(PropertyGroup):
    material: PointerProperty(type=bpy.types.Material)
    default_name: StringProperty(name="Original Material")
    output_name: StringProperty(name="Material Name", update=_update_material_name)
    read_only: BoolProperty(default=False)


class FBXZIP_UL_actions(UIList):
    def draw_item(self, context, layout, _data, item, _icon, _active_data, _active_propname, index=0):
        row = layout.row(align=True)
        row.prop(item, "include", text="")
        row.label(text=item.object_name, icon="ARMATURE_DATA")
        row.label(text=item.action_name, icon="ACTION")
        row.prop(item, "export_name", text="")
        row.label(text=f"{item.frame_start:g}-{item.frame_end:g}")
        operator = _active_export_operator(context)
        unity_enabled = bool(operator and operator.unity_settings)
        loop_pose = row.row(align=True)
        loop_pose.enabled = unity_enabled and not item.loop_read_only
        loop_pose.prop(item, "unity_loop_pose", text="Loop Pose", toggle=True)


class FBXZIP_UL_textures(UIList):
    def draw_item(self, _context, layout, _data, item, _icon, _active_data, _active_propname, index=0):
        row = layout.row(align=True)
        row.prop(item, "include", text="")
        row.label(text=item.image_name, icon="IMAGE_DATA")
        row.prop(item, "output_name", text="")


class FBXZIP_UL_materials(UIList):
    def draw_item(self, _context, layout, _data, item, _icon, _active_data, _active_propname, index=0):
        row = layout.row(align=True)
        material = item.material
        row.label(text=item.default_name, icon="MATERIAL")
        name_row = row.row(align=True)
        name_row.enabled = bool(material) and not item.read_only
        name_row.prop(item, "output_name", text="")
        if item.read_only:
            row.label(text="Library", icon="LOCKED")


def _active_export_operator(context):
    space = getattr(context, "space_data", None)
    operator = getattr(space, "active_operator", None)
    if operator and operator.bl_idname == FBXZIP_OT_export.bl_idname:
        return operator
    operator = getattr(context, "active_operator", None)
    return operator if operator and operator.bl_idname == FBXZIP_OT_export.bl_idname else None


def _action_slot_for_object(action, obj):
    animation_data = obj.animation_data
    if animation_data and animation_data.action == action:
        return getattr(animation_data, "action_slot", None) or True

    # Blender 4.4+ Actions explicitly identify their target through slots.
    # Prefer that ownership information over resolving every F-Curve path: an
    # otherwise valid Action can contain curves for bones that were removed
    # from the current rig, and one unresolved path must not hide the Action.
    known_identifiers = set()
    if animation_data:
        current_slot = getattr(animation_data, "action_slot", None)
        if current_slot:
            known_identifiers.add(current_slot.identifier)
        for track in animation_data.nla_tracks:
            for strip in track.strips:
                strip_slot = getattr(strip, "action_slot", None)
                if strip_slot:
                    known_identifiers.add(strip_slot.identifier)
    expected_identifier = f"OB{obj.name}" if obj.id_type == 'OBJECT' else ""
    for slot in getattr(action, "slots", ()):
        if getattr(slot, "target_id_type", None) != obj.id_type:
            continue
        if slot.identifier in known_identifiers or slot.identifier == expected_identifier:
            return slot

    found_curve = False
    for layer in getattr(action, "layers", ()):
        for strip in getattr(layer, "strips", ()):
            for channelbag in getattr(strip, "channelbags", ()):
                curves = tuple(getattr(channelbag, "fcurves", ()))
                if not curves:
                    continue
                found_curve = True
                for curve in curves:
                    path = curve.data_path
                    if curve.array_index:
                        path = f"{path}[{curve.array_index}]"
                    try:
                        obj.path_resolve(path)
                    except (ValueError, TypeError):
                        break
                else:
                    return getattr(channelbag, "slot", None) or True
    curves = tuple(getattr(action, "fcurves", ()))
    if curves:
        found_curve = True
        for curve in curves:
            try:
                obj.path_resolve(curve.data_path)
            except (ValueError, TypeError):
                return None
        return True
    return True if not found_curve and action == getattr(animation_data, "action", None) else None


def _action_target(action, objects):
    targets = _action_targets(action, objects)
    if targets:
        return targets[0]
    return None, None


def _action_targets(action, objects):
    """Return every selected object/slot pair owned by an Action."""
    result = []
    seen = set()
    ordered = sorted(objects, key=lambda obj: (obj.type != 'ARMATURE', obj.name.lower()))
    for obj in ordered:
        slot = _action_slot_for_object(action, obj)
        if not slot:
            continue
        identifier = getattr(slot, "identifier", "") if slot is not True else ""
        key = (obj.as_pointer(), identifier)
        if key not in seen:
            seen.add(key)
            result.append((obj, slot))
    return result


def _unique_name(value, used):
    base = (value or "Action").strip() or "Action"
    candidate = base
    index = 1
    while candidate.lower() in used:
        candidate = f"{base}_{index:03d}"
        index += 1
    used.add(candidate.lower())
    return candidate


def _refresh_action_items(window_manager, objects, preserve=True):
    global _ACTION_LOOP_UPDATE
    previous = {
        (item.action_name, item.object_name, item.slot_identifier): (
            item.include,
            item.export_name,
        )
        for item in window_manager.fbxzip_action_items
    } if preserve else {}
    rows = []
    for action in bpy.data.actions:
        for target, slot in _action_targets(action, objects):
            rows.append((action, target, slot))
    rows.sort(key=lambda row: (row[1].name.lower(), row[0].name.lower(), getattr(row[2], 'identifier', '')))
    _ACTION_LOOP_UPDATE = True
    try:
        window_manager.fbxzip_action_items.clear()
        for action, target, slot in rows:
            slot_identifier = getattr(slot, "identifier", "") if slot is not True else ""
            key = (action.name, target.name, slot_identifier)
            item = window_manager.fbxzip_action_items.add()
            item.action_name = action.name
            item.object_name = target.name
            item.slot_identifier = slot_identifier
            item.frame_start, item.frame_end = action.frame_range
            include, export_name = previous.get(key, (True, action.name))
            item.include = include
            item.export_name = export_name
            item.unity_loop_pose = _action_loop_state(action)
            item.loop_read_only = not getattr(action, "is_editable", action.library is None)
    finally:
        _ACTION_LOOP_UPDATE = False


def _unity_yaml_string(value):
    """Return a YAML-safe scalar while retaining Unicode clip names."""
    return json.dumps(str(value), ensure_ascii=False)


def _stable_unity_id(value):
    digest = hashlib.sha256(value.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def _unity_clip_rows(action_items):
    """Merge duplicate multi-rig rows into the clips Unity imports by name."""
    clips = {}
    for item in action_items:
        name = (item.export_name or item.action_name).strip() or item.action_name
        clip = clips.setdefault(
            name,
            {
                "name": name,
                "first_frame": item.frame_start,
                "last_frame": item.frame_end,
                "loop_pose": False,
            },
        )
        clip["first_frame"] = min(clip["first_frame"], item.frame_start)
        clip["last_frame"] = max(clip["last_frame"], item.frame_end)
        clip["loop_pose"] = clip["loop_pose"] or item.unity_loop_pose
    return list(clips.values())


def _unity_meta_text(fbx_name, action_items, source_path=""):
    clips = _unity_clip_rows(action_items)
    guid_seed = f"{os.path.abspath(source_path)}|{fbx_name}".lower()
    guid = hashlib.sha256(guid_seed.encode("utf-8")).hexdigest()[:32]
    clip_lines = []
    for clip in clips:
        name = _unity_yaml_string(clip["name"])
        internal_id = _stable_unity_id(f"{guid}|{clip['name']}")
        clip_lines.extend([
            "    - serializedVersion: 16",
            f"      name: {name}",
            f"      takeName: {name}",
            f"      internalID: {internal_id}",
            f"      firstFrame: {clip['first_frame']:g}",
            f"      lastFrame: {clip['last_frame']:g}",
            "      wrapMode: 0",
            "      orientationOffsetY: 0",
            "      level: 0",
            "      cycleOffset: 0",
            "      loop: 0",
            "      hasAdditiveReferencePose: 0",
            f"      loopTime: {int(clip['loop_pose'])}",
            f"      loopBlend: {int(clip['loop_pose'])}",
            "      loopBlendOrientation: 0",
            "      loopBlendPositionY: 0",
            "      loopBlendPositionXZ: 0",
            "      keepOriginalOrientation: 0",
            "      keepOriginalPositionY: 1",
            "      keepOriginalPositionXZ: 0",
            "      heightFromFeet: 0",
            "      mirror: 0",
            "      bodyMask: 01000000010000000100000001000000010000000100000001000000010000000100000001000000010000000100000001000000",
            "      curves: []",
            "      events: []",
            "      transformMask: []",
            "      maskType: 3",
            "      maskSource: {instanceID: 0}",
            "      additiveReferencePoseFrame: 0",
        ])
    clip_block = "    clipAnimations: []" if not clip_lines else "    clipAnimations:\n" + "\n".join(clip_lines)
    return f"""fileFormatVersion: 2
guid: {guid}
ModelImporter:
  serializedVersion: 22200
  internalIDToNameTable: []
  externalObjects: {{}}
  materials:
    materialImportMode: 1
    materialName: 0
    materialSearch: 1
    materialLocation: 1
  animations:
    legacyGenerateAnimations: 4
    bakeSimulation: 0
    resampleCurves: 1
    optimizeGameObjects: 0
    removeConstantScaleCurves: 0
    motionNodeName:
    animationImportErrors:
    animationImportWarnings:
    animationRetargetingWarnings:
    animationDoRetargetingWarnings: 0
    importAnimatedCustomProperties: 0
    importConstraints: 0
    animationCompression: 1
    animationRotationError: 0.5
    animationPositionError: 0.5
    animationScaleError: 0.5
    animationWrapMode: 0
    extraExposedTransformPaths: []
    extraUserProperties: []
{clip_block}
    isReadable: 0
  meshes:
    lODScreenPercentages: []
    globalScale: 1
    meshCompression: 0
    addColliders: 0
    useSRGBMaterialColor: 1
    sortHierarchyByName: 1
    importPhysicalCameras: 1
    importVisibility: 1
    importBlendShapes: 1
    importCameras: 0
    importLights: 0
    nodeNameCollisionStrategy: 1
    fileIdsGeneration: 2
    swapUVChannels: 0
    generateSecondaryUV: 0
    useFileUnits: 1
    keepQuads: 0
    weldVertices: 1
    bakeAxisConversion: 0
    preserveHierarchy: 0
    skinWeightsMode: 0
    maxBonesPerVertex: 4
    minBoneWeight: 0.001
    optimizeBones: 1
    meshOptimizationFlags: -1
    indexFormat: 0
    secondaryUVAngleDistortion: 8
    secondaryUVAreaDistortion: 15.000001
    secondaryUVHardAngle: 88
    secondaryUVMarginMethod: 1
    secondaryUVMinLightmapResolution: 40
    secondaryUVMinObjectScale: 1
    secondaryUVPackMargin: 4
    useFileScale: 1
    strictVertexDataChecks: 0
  tangentSpace:
    normalSmoothAngle: 60
    normalImportMode: 0
    tangentImportMode: 3
    normalCalculationMode: 4
    legacyComputeAllNormalsFromSmoothingGroupsWhenMeshHasBlendShapes: 0
    blendShapeNormalImportMode: 1
    normalSmoothingSource: 0
  referencedClips: []
  importAnimation: 1
  humanDescription:
    serializedVersion: 3
    human: []
    skeleton: []
    armTwist: 0.5
    foreArmTwist: 0.5
    upperLegTwist: 0.5
    legTwist: 0.5
    armStretch: 0.05
    legStretch: 0.05
    feetSpacing: 0
    globalScale: 1
    rootMotionBoneName:
    hasTranslationDoF: 0
    hasExtraRoot: 0
    skeletonHasParents: 1
  lastHumanDescriptionAvatarSource: {{instanceID: 0}}
  autoGenerateAvatarMappingIfUnspecified: 1
  animationType: 2
  humanoidOversampling: 1
  avatarSetup: 0
  addHumanoidExtraRootOnlyWhenUsingAvatar: 1
  importBlendShapeDeformPercent: 1
  remapMaterialsIfMaterialImportModeIsNone: 0
  additionalBone: 0
  userData:
  assetBundleName:
  assetBundleVariant:
"""


def _used_materials(objects):
    result = []
    seen = set()
    for material in _material_slots(objects):
        pointer = material.as_pointer()
        if pointer not in seen:
            seen.add(pointer)
            result.append(material)
    return result


def _refresh_material_items(window_manager, objects, preserve=True):
    previous = {
        item.material.as_pointer(): (item.default_name, item.output_name)
        for item in window_manager.fbxzip_material_items
        if item.material
    } if preserve else {}
    window_manager.fbxzip_material_items.clear()
    for material in _used_materials(objects):
        item = window_manager.fbxzip_material_items.add()
        item.material = material
        default_name, output_name = previous.get(material.as_pointer(), (material.name, material.name))
        item.default_name = default_name
        item.output_name = material.name if material.name != output_name else output_name
        item.read_only = material.library is not None


def _refresh_texture_items(window_manager, objects, include_all=False, preserve=True):
    previous = {
        item.image_name: (item.include, item.output_name)
        for item in window_manager.fbxzip_texture_items
    } if preserve else {}
    images = _all_material_images(objects) if include_all else _object_images(objects)
    window_manager.fbxzip_texture_items.clear()
    for image in images:
        item = window_manager.fbxzip_texture_items.add()
        item.image_name = image.name
        item.default_name = _default_texture_name(image)
        item.include, item.output_name = previous.get(image.name, (True, item.default_name))


def _action_conflicts(items):
    groups = {}
    for item in items:
        if item.include:
            groups.setdefault(item.export_name.strip().lower(), []).append(item)
    return [
        group for key, group in groups.items()
        if not key or len({item.action_name for item in group}) > 1
    ]


def _dedupe_action_names(items):
    used = set()
    names_by_action = {}
    for item in items:
        if item.include:
            if item.action_name not in names_by_action:
                names_by_action[item.action_name] = _unique_name(item.export_name, used)
            item.export_name = names_by_action[item.action_name]


def _texture_conflicts(items):
    groups = {}
    for item in items:
        if item.include:
            name = _safe_output_name(item.output_name, item.default_name).lower()
            groups.setdefault(name, []).append(item)
    return [group for group in groups.values() if len(group) > 1]


def _image_metadata(image):
    source = bpy.path.abspath(image.filepath, library=image.library) if image.filepath else ""
    width, height = tuple(image.size) if len(image.size) == 2 else (0, 0)
    if source and os.path.isfile(source):
        stat = os.stat(source)
        date_text = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M")
        size_text = f"{stat.st_size / 1024:.1f} KB"
    else:
        date_text = "Packed / Generated" if image.packed_file or image.source in {'GENERATED', 'VIEWER'} else "No source file"
        size_text = "--"
    return source or image.source, date_text, f"{width} x {height}", size_text


def _setup_action_strips(objects, items):
    states = []
    try:
        for item in items:
            if not item.include:
                continue
            action = bpy.data.actions.get(item.action_name)
            target = bpy.data.objects.get(item.object_name)
            if not action or not target or target not in objects:
                continue
            slot = None
            if item.slot_identifier:
                slot = next(
                    (candidate for candidate in getattr(action, 'slots', ())
                     if candidate.identifier == item.slot_identifier),
                    None,
                )
            slot = slot or _action_slot_for_object(action, target)
            if not slot:
                continue
            state = next((entry for entry in states if entry['object'] == target), None)
            if state is None:
                created = target.animation_data is None
                animation_data = target.animation_data_create()
                tweak = getattr(animation_data, "use_tweak_mode", False)
                if getattr(animation_data, "is_property_readonly", lambda _name: False)('action') and tweak:
                    animation_data.use_tweak_mode = False
                state = {
                    'object': target,
                    'created': created,
                    'action': animation_data.action,
                    'action_slot': getattr(animation_data, "action_slot", None),
                    'tweak': tweak,
                    'track_mutes': [(track, track.mute) for track in animation_data.nla_tracks],
                    'strip_names': [
                        (strip, strip.name)
                        for track in animation_data.nla_tracks
                        for strip in track.strips
                    ],
                    'tracks': [],
                }
                states.append(state)
                animation_data.action = None
                for track in animation_data.nla_tracks:
                    track.mute = True
                for index, (strip, _name) in enumerate(state['strip_names']):
                    strip.name = f"__FAIDLIX_ORIGINAL_STRIP__{index:03d}"
            track = target.animation_data.nla_tracks.new()
            track.name = f"__FAIDLIX_FBXZIP_TEMP__{len(state['tracks']):03d}"
            state['tracks'].append(track)
            start = int(action.frame_range[0])
            strip = track.strips.new(item.export_name, start, action)
            strip.name = item.export_name
            if slot is not True and hasattr(strip, "action_slot_handle"):
                try:
                    strip.action_slot_handle = slot.handle
                except (TypeError, ValueError, AttributeError):
                    pass
            elif slot is not True and hasattr(strip, "action_slot"):
                try:
                    strip.action_slot = slot
                except (TypeError, ValueError, AttributeError):
                    pass
        return states
    except Exception:
        _restore_action_strips(states)
        raise


def _restore_action_strips(states):
    for state in reversed(states):
        obj = state['object']
        animation_data = obj.animation_data
        if not animation_data:
            continue
        for track in reversed(state['tracks']):
            if track in animation_data.nla_tracks[:]:
                animation_data.nla_tracks.remove(track)
        for strip, name in state['strip_names']:
            strip.name = name
        for existing, muted in state['track_mutes']:
            if existing in animation_data.nla_tracks[:]:
                existing.mute = muted
        animation_data.action = state['action']
        if state['action'] and state['action_slot'] and hasattr(animation_data, "action_slot"):
            try:
                animation_data.action_slot = state['action_slot']
            except (TypeError, ValueError, AttributeError):
                pass
        if hasattr(animation_data, "use_tweak_mode"):
            animation_data.use_tweak_mode = state['tweak']
        if state['created'] and not animation_data.action and not animation_data.nla_tracks:
            obj.animation_data_clear()


class FBXZIP_OT_action_select(Operator):
    bl_idname = "export_scene.fbx_zip_action_select"
    bl_label = "Select Actions"
    bl_options = {'INTERNAL'}

    mode: EnumProperty(items=[('ALL', "All", ""), ('NONE', "None", ""), ('CURRENT', "Current", "")])

    def execute(self, context):
        current = {
            (obj.name, data.action.name, getattr(getattr(data, 'action_slot', None), 'identifier', ''))
            for obj in context.selected_objects
            if (data := obj.animation_data) and data.action
        }
        for item in context.window_manager.fbxzip_action_items:
            item.include = self.mode == 'ALL' or (
                self.mode == 'CURRENT'
                and (item.object_name, item.action_name, item.slot_identifier) in current
            )
        return {'FINISHED'}


class FBXZIP_OT_material_names_reset(Operator):
    bl_idname = "export_scene.fbx_zip_material_names_reset"
    bl_label = "還原材質名稱"
    bl_options = {'INTERNAL'}

    def execute(self, context):
        for item in context.window_manager.fbxzip_material_items:
            if item.material and not item.read_only:
                item.output_name = item.default_name
        return {'FINISHED'}


class FBXZIP_OT_texture_list_action(Operator):
    bl_idname = "export_scene.fbx_zip_texture_list_action"
    bl_label = "Texture Selection"
    bl_options = {'INTERNAL'}

    mode: EnumProperty(items=[('ALL', "All", ""), ('NONE', "None", ""), ('RESET', "Reset", "")])

    def execute(self, context):
        for item in context.window_manager.fbxzip_texture_items:
            if self.mode == 'RESET':
                item.include = True
                item.output_name = item.default_name
            else:
                item.include = self.mode == 'ALL'
        return {'FINISHED'}


class FBXZIP_OT_texture_choose(Operator):
    bl_idname = "export_scene.fbx_zip_texture_choose"
    bl_label = "Use This Texture"
    bl_options = {'INTERNAL'}

    keep_image: StringProperty()
    drop_image: StringProperty()

    def execute(self, context):
        for item in context.window_manager.fbxzip_texture_items:
            if item.image_name == self.keep_image:
                item.include = True
            elif item.image_name == self.drop_image:
                item.include = False
        return {'FINISHED'}


class FBXZIP_OT_texture_settings(Operator):
    bl_idname = "export_scene.fbx_zip_texture_settings"
    bl_label = "貼圖設定"
    bl_options = {'INTERNAL'}

    def invoke(self, context, _event):
        operator = _active_export_operator(context)
        if operator:
            objects = _export_objects(context, operator)
            _refresh_texture_items(context.window_manager, objects, operator.package_all_textures, preserve=True)
        return context.window_manager.invoke_props_dialog(self, width=760)

    def draw(self, context):
        layout = self.layout
        items = context.window_manager.fbxzip_texture_items
        conflicts = _texture_conflicts(items)
        if conflicts:
            group = conflicts[0]
            box = layout.box()
            box.label(text="同名貼圖：請選擇要保留的版本", icon="ERROR")
            row = box.row(align=True)
            for item, other in ((group[0], group[1]), (group[1], group[0])):
                column = row.column(align=True)
                image = bpy.data.images.get(item.image_name)
                if image:
                    image.preview_ensure()
                    column.template_icon(icon_value=image.preview.icon_id, scale=6.0)
                    source, date_text, dimensions, file_size = _image_metadata(image)
                    column.label(text=item.image_name)
                    column.label(text=dimensions)
                    column.label(text=file_size)
                    column.label(text=date_text)
                    column.label(text=os.path.basename(source) or source)
                choose = column.operator(FBXZIP_OT_texture_choose.bl_idname, text="使用這張", depress=True)
                choose.keep_image = item.image_name
                choose.drop_image = other.image_name
            layout.separator()
        row = layout.row(align=True)
        row.operator(FBXZIP_OT_texture_list_action.bl_idname, text="全部勾選").mode = 'ALL'
        row.operator(FBXZIP_OT_texture_list_action.bl_idname, text="全部取消").mode = 'NONE'
        row.operator(FBXZIP_OT_texture_list_action.bl_idname, text="還原預設", icon="LOOP_BACK").mode = 'RESET'
        layout.template_list(FBXZIP_UL_textures.__name__, "", context.window_manager, "fbxzip_texture_items", context.window_manager, "fbxzip_texture_index", rows=8)

    def execute(self, context):
        return {'FINISHED'}


class FBXZIP_OT_action_conflicts(Operator):
    bl_idname = "export_scene.fbx_zip_action_conflicts"
    bl_label = "Unity Clip 名稱"
    bl_options = {'INTERNAL'}

    def invoke(self, context, _event):
        return context.window_manager.invoke_props_dialog(self, width=620)

    def draw(self, context):
        layout = self.layout
        layout.label(text="重複名稱已加上流水號，可直接修改後再輸出。", icon="INFO")
        for item in context.window_manager.fbxzip_action_items:
            if item.include:
                row = layout.row(align=True)
                row.label(text=item.object_name, icon="ARMATURE_DATA")
                row.label(text=item.action_name, icon="ACTION")
                row.prop(item, "export_name", text="")

    def execute(self, context):
        if _action_conflicts(context.window_manager.fbxzip_action_items):
            self.report({'ERROR'}, "Unity Clip 名稱仍有重複")
            return {'CANCELLED'}
        return {'FINISHED'}


class FBXZIP_OT_export(Operator, ExportHelper):
    bl_idname = "export_scene.fbx_zip"
    bl_label = "Export FBX + ZIP"
    bl_options = {"REGISTER", "UNDO"}

    filename_ext = ".zip"
    filter_glob: StringProperty(default="*.zip", options={"HIDDEN"})

    use_selection: BoolProperty(name="Selected Objects", default=True, update=_update_export_scope)
    use_visible: BoolProperty(name="Visible Objects", default=False, update=_update_export_scope)
    use_active_collection: BoolProperty(name="Active Collection", default=False, update=_update_export_scope)
    collection: StringProperty(name="Collection", default="", update=_update_export_scope)
    object_types: EnumProperty(
        name="Object Types",
        options={"ENUM_FLAG"},
        items=_OBJECT_TYPES,
        default=set(),
        update=_update_export_scope,
    )
    for identifier, label, _description in _OBJECT_TYPES:
        __annotations__[f"include_type_{identifier.lower()}"] = _object_type_checkbox(identifier, label)
    global_scale: FloatProperty(name="Scale", default=1.0, min=0.001, max=1000.0)
    apply_unit_scale: BoolProperty(name="Apply Unit", default=False)
    apply_scale_options: EnumProperty(
        name="Apply Scalings",
        items=[
            ("FBX_SCALE_NONE", "All Local", ""),
            ("FBX_SCALE_UNITS", "FBX Units Scale", ""),
            ("FBX_SCALE_CUSTOM", "Custom", ""),
            ("FBX_SCALE_ALL", "FBX All", ""),
        ],
        default="FBX_SCALE_NONE",
    )
    axis_forward: EnumProperty(
        name="Forward", items=[("X", "X", ""), ("Y", "Y", ""), ("Z", "Z", ""), ("-X", "-X", ""), ("-Y", "-Y", ""), ("-Z", "-Z", "")], default="-Z"
    )
    axis_up: EnumProperty(
        name="Up", items=[("X", "X", ""), ("Y", "Y", ""), ("Z", "Z", ""), ("-X", "-X", ""), ("-Y", "-Y", ""), ("-Z", "-Z", "")], default="Y"
    )
    use_space_transform: BoolProperty(name="Use Space Transform", default=True)
    bake_space_transform: BoolProperty(name="Apply Transform", default=False)
    use_mesh_modifiers: BoolProperty(name="Apply Modifiers", default=True)
    use_mesh_modifiers_render: BoolProperty(name="Use Render Modifiers", default=False)
    mesh_smooth_type: EnumProperty(
        name="Smoothing",
        items=[("OFF", "Normals Only", ""), ("FACE", "Face", ""), ("EDGE", "Edge", "")],
        default="OFF",
    )
    colors_type: EnumProperty(
        name="Vertex Colors", items=[("NONE", "None", ""), ("SRGB", "sRGB", ""), ("LINEAR", "Linear", "")], default="SRGB"
    )
    prioritize_active_color: BoolProperty(name="Prioritize Active Color", default=False)
    use_subsurf: BoolProperty(name="Export Subdivision Surface", default=False)
    use_mesh_edges: BoolProperty(name="Loose Edges", default=False)
    use_tspace: BoolProperty(name="Tangent Space", default=False)
    use_triangles: BoolProperty(name="Triangulate", default=False)
    use_custom_props: BoolProperty(name="Custom Properties", default=False)
    add_leaf_bones: BoolProperty(name="Add Leaf Bones", default=True)
    primary_bone_axis: EnumProperty(name="Primary Bone Axis", items=[(x, x, "") for x in ("X", "Y", "Z", "-X", "-Y", "-Z")], default="Y")
    secondary_bone_axis: EnumProperty(name="Secondary Bone Axis", items=[(x, x, "") for x in ("X", "Y", "Z", "-X", "-Y", "-Z")], default="X")
    use_armature_deform_only: BoolProperty(name="Only Deform Bones", default=False)
    armature_nodetype: EnumProperty(name="Armature Node", items=[("NULL", "Null", ""), ("ROOT", "Root", ""), ("LIMBNODE", "Limb Node", "")], default="NULL")
    bake_anim: BoolProperty(name="Bake Animation", default=True)
    unity_settings: BoolProperty(name="帶入 Unity 設定", default=True)
    bake_anim_use_all_bones: BoolProperty(name="Key All Bones", default=True)
    bake_anim_use_nla_strips: BoolProperty(name="NLA Strips", default=True)
    bake_anim_use_all_actions: BoolProperty(name="All Actions", default=True)
    bake_anim_force_startend_keying: BoolProperty(name="Force Start/End Keying", default=True)
    bake_anim_step: FloatProperty(name="Sampling Rate", default=1.0, min=0.01)
    bake_anim_simplify_factor: FloatProperty(name="Simplify", default=1.0, min=0.0)
    path_mode: EnumProperty(
        name="Path Mode",
        items=[("AUTO", "Auto", ""), ("ABSOLUTE", "Absolute", ""), ("RELATIVE", "Relative", ""), ("MATCH", "Match", ""), ("STRIP", "Strip Path", ""), ("COPY", "Copy", "")],
        default="AUTO",
    )
    embed_textures: BoolProperty(name="Embed Textures", default=False)
    batch_mode: EnumProperty(name="Batch Mode", items=[("OFF", "Off", ""), ("GROUP", "Group", ""), ("SCENE", "Scene", "")], default="OFF")
    use_batch_own_dir: BoolProperty(name="Batch Own Directory", default=False)
    use_metadata: BoolProperty(name="Metadata", default=True)
    package_textures: BoolProperty(name="打包貼圖", default=True)
    package_all_textures: BoolProperty(name="收集全部貼圖", default=False)
    package_used_textures: BoolProperty(
        name="只收集有用到的",
        get=lambda self: not self.package_all_textures,
        set=lambda self, value: setattr(self, "package_all_textures", not value),
        options={'SKIP_SAVE'},
    )
    keep_fbx: BoolProperty(name="Keep FBX in ZIP", default=True)
    select_actions: BoolProperty(name="選擇要打包的 Actions", default=True)

    for section in ("include", "scope", "types", "package", "materials",
                    "transform", "mesh", "animation", "files"):
        __annotations__[f"show_{section}"] = BoolProperty(default=True, options={'SKIP_SAVE'})

    def _section(self, layout, identifier, title):
        box = layout.box()
        prop = f"show_{identifier}"
        expanded = getattr(self, prop)
        box.prop(self, prop, text=title, emboss=False,
                 icon='TRIA_DOWN' if expanded else 'TRIA_RIGHT', toggle=True)
        return box.column() if expanded else None

    def invoke(self, context, event):
        _sync_from_native(self)
        self.object_types = set()
        objects = _export_objects(context, self)
        _refresh_action_items(context.window_manager, objects, preserve=False)
        _refresh_texture_items(context.window_manager, objects, self.package_all_textures, preserve=False)
        _refresh_material_items(context.window_manager, objects, preserve=False)
        return ExportHelper.invoke(self, context, event)

    def draw(self, context):
        layout = self.layout
        row = layout.row(align=True)
        row.menu("FBXZIP_MT_presets", text=FBXZIP_MT_presets.bl_label)
        row.operator("export_scene.fbx_zip_preset_add", text="", icon="ADD")
        remove = row.operator("export_scene.fbx_zip_preset_add", text="", icon="REMOVE")
        remove.remove_active = True
        layout.operator("export_scene.fbx_zip_sync_native", icon="FILE_REFRESH")
        include_box = self._section(layout, "include", "FBX: Include")
        if include_box is not None:
            scopes = self._section(include_box, "scope", "輸出範圍")
            if scopes is not None:
                counts = _include_scope_counts(context.view_layer)
                for prop, label, count in zip(
                    ("use_selection", "use_visible", "use_active_collection"),
                    ("Selected Objects", "Visible Objects", "Active Collection"),
                    counts,
                ):
                    unit = "object" if count == 1 else "objects"
                    scopes.prop(self, prop, text=f"{label} ({count} {unit})")
            types = self._section(include_box, "types", "物件類型")
            if types is not None:
                for identifier, _label, _description in _OBJECT_TYPES:
                    types.prop(self, f"include_type_{identifier.lower()}", toggle=False)
        box = self._section(layout, "package", "Package")
        if box is not None:
            row = box.row(align=True)
            row.prop(self, "package_textures", text="打包貼圖")
            options = row.row(align=True)
            options.enabled = self.package_textures
            options.prop(self, "package_used_textures", toggle=False)
            options.prop(self, "package_all_textures", toggle=False)
            options.operator(FBXZIP_OT_texture_settings.bl_idname, text="貼圖設定…")
            box.prop(self, "keep_fbx")
        material_box = self._section(layout, "materials", "材質球名稱（直接修改 Blender 原檔）")
        if material_box is not None:
            if context.window_manager.fbxzip_material_items:
                material_box.template_list(
                    FBXZIP_UL_materials.__name__, "", context.window_manager,
                    "fbxzip_material_items", context.window_manager,
                    "fbxzip_material_index", rows=6,
                )
                material_box.operator(
                    FBXZIP_OT_material_names_reset.bl_idname,
                    text="還原開啟輸出視窗時的名稱",
                    icon="LOOP_BACK",
                )
            else:
                material_box.label(text="選取的輸出模型沒有已使用材質", icon="INFO")
        box = self._section(layout, "transform", "FBX: Transform")
        if box is not None:
            box.prop(self, "global_scale")
            box.prop(self, "apply_unit_scale")
            box.prop(self, "apply_scale_options")
            box.prop(self, "axis_forward")
            box.prop(self, "axis_up")
            box.prop(self, "use_space_transform")
            box.prop(self, "bake_space_transform")
        box = self._section(layout, "mesh", "FBX: Mesh / Armature")
        if box is not None:
            for name in ("use_mesh_modifiers", "use_mesh_modifiers_render", "mesh_smooth_type", "colors_type", "prioritize_active_color", "use_subsurf", "use_mesh_edges", "use_tspace", "use_triangles", "use_custom_props", "add_leaf_bones", "primary_bone_axis", "secondary_bone_axis", "use_armature_deform_only", "armature_nodetype"):
                box.prop(self, name)
        box = self._section(layout, "animation", "FBX: Animation")
        action_items = context.window_manager.fbxzip_action_items
        has_animation = _has_animation(_export_objects(context, self), action_items)
        if box is not None and not has_animation:
            box.enabled = False
            box.label(text="沒有可匯出的動畫", icon="INFO")
        elif box is not None:
            row = box.row(align=True)
            row.prop(self, "bake_anim")
            unity_row = row.row(align=True)
            unity_row.enabled = self.bake_anim and self.select_actions and self.keep_fbx
            unity_row.prop(self, "unity_settings")
            action_box = box.column()
            action_box.enabled = self.bake_anim
            action_box.prop(self, "select_actions")
            if self.select_actions and action_items:
                action_box.template_list(FBXZIP_UL_actions.__name__, "", context.window_manager, "fbxzip_action_items", context.window_manager, "fbxzip_action_index", rows=7)
                row = action_box.row(align=True)
                row.operator(FBXZIP_OT_action_select.bl_idname, text="全部選取").mode = 'ALL'
                row.operator(FBXZIP_OT_action_select.bl_idname, text="全部取消").mode = 'NONE'
                row.operator(FBXZIP_OT_action_select.bl_idname, text="目前 Action").mode = 'CURRENT'
            else:
                action_box.prop(self, "bake_anim_use_nla_strips")
                action_box.prop(self, "bake_anim_use_all_actions")
            for name in ("bake_anim_use_all_bones", "bake_anim_force_startend_keying", "bake_anim_step", "bake_anim_simplify_factor"):
                box.prop(self, name)
        box = self._section(layout, "files", "FBX: Files")
        if box is not None:
            box.prop(self, "path_mode")
            box.prop(self, "embed_textures")
            box.prop(self, "batch_mode")
            box.prop(self, "use_batch_own_dir")
            box.prop(self, "use_metadata")

    def _fbx_options(self, filepath):
        names = (
            "use_selection", "use_visible", "use_active_collection", "collection", "object_types", "global_scale", "apply_unit_scale", "apply_scale_options", "axis_forward", "axis_up",
            "use_space_transform", "bake_space_transform", "use_mesh_modifiers", "use_mesh_modifiers_render", "mesh_smooth_type",
            "use_subsurf", "colors_type", "prioritize_active_color", "use_mesh_edges", "use_tspace", "use_triangles", "use_custom_props", "add_leaf_bones", "primary_bone_axis",
            "secondary_bone_axis", "use_armature_deform_only", "armature_nodetype", "bake_anim", "bake_anim_use_all_bones",
            "bake_anim_use_nla_strips", "bake_anim_use_all_actions", "bake_anim_force_startend_keying", "bake_anim_step",
            "bake_anim_simplify_factor", "path_mode", "embed_textures", "batch_mode", "use_batch_own_dir", "use_metadata",
        )
        return {name: getattr(self, name) for name in names} | {
            "filepath": filepath, "object_types": _effective_object_types(self),
        }

    def execute(self, context):
        if not self.filepath.lower().endswith(".zip"):
            self.filepath += ".zip"
        if self.batch_mode != 'OFF':
            self.report({'ERROR'}, 'ZIP 暫不支援批次匯出，請使用 Batch Mode: Off')
            return {'CANCELLED'}
        objects = _export_objects(context, self)
        if not objects:
            self.report({"ERROR"}, "沒有可輸出的物件")
            return {"CANCELLED"}
        _refresh_material_items(context.window_manager, objects, preserve=True)
        _refresh_action_items(context.window_manager, objects, preserve=True)
        has_animation = _has_animation(objects, context.window_manager.fbxzip_action_items)
        if self.bake_anim and self.select_actions and context.window_manager.fbxzip_action_items:
            selected_actions = [item for item in context.window_manager.fbxzip_action_items if item.include]
            if not selected_actions:
                self.report({"ERROR"}, "請至少勾選一個 Action")
                return {"CANCELLED"}
            if _action_conflicts(selected_actions):
                _dedupe_action_names(selected_actions)
                bpy.ops.export_scene.fbx_zip_action_conflicts('INVOKE_DEFAULT')
                self.report({"WARNING"}, "請確認 Unity Clip 名稱後再輸出")
                return {"CANCELLED"}
        else:
            selected_actions = []
        texture_items = []
        if self.package_textures:
            _refresh_texture_items(context.window_manager, objects, self.package_all_textures, preserve=True)
            if _texture_conflicts(context.window_manager.fbxzip_texture_items):
                bpy.ops.export_scene.fbx_zip_texture_settings('INVOKE_DEFAULT')
                self.report({"WARNING"}, "請在貼圖設定中選擇同名貼圖後再輸出")
                return {"CANCELLED"}
            texture_items = [item for item in context.window_manager.fbxzip_texture_items if item.include]
        output_zip = os.path.abspath(self.filepath)
        os.makedirs(os.path.dirname(output_zip), exist_ok=True)
        # Keep Blender's native FBX exporter defaults in sync with the settings
        # used for this package export.
        _sync_to_native(self)
        node_restore, temporary_images, action_states = [], [], []
        progress = _ExportProgress(context)
        with tempfile.TemporaryDirectory(prefix="faidlix_fbxzip_") as temp_dir:
            fbx_path = os.path.join(temp_dir, os.path.splitext(os.path.basename(output_zip))[0] + ".fbx")
            progress.begin("準備輸出資料")
            try:
                progress.update(5, "檢查材質與 Actions")
                nodes = _all_image_nodes(objects)
                packaged = []
                if self.package_textures:
                    textures_to_save = []
                    texture_total = max(1, len(texture_items))
                    for texture_index, item in enumerate(texture_items, 1):
                        progress.update(
                            8 + int(27 * (texture_index - 1) / texture_total),
                            f"收集貼圖 {texture_index}/{len(texture_items)}",
                        )
                        image = bpy.data.images.get(item.image_name)
                        if not image:
                            raise RuntimeError(f"找不到貼圖：{item.image_name}")
                        if image.library:
                            raise RuntimeError(f"請先將外部資料庫貼圖轉為本機資料：{image.name}")
                        name = _safe_output_name(item.output_name, item.default_name)
                        destination = os.path.join(temp_dir, name)
                        source = bpy.path.abspath(image.filepath, library=image.library) if image.filepath else ""
                        if image.packed_file or image.source in {"GENERATED", "VIEWER"}:
                            ok = _write_packed_image(image, destination)
                        elif image.is_dirty or (not source or not os.path.isfile(source)) and image.has_data:
                            ok = _write_packed_image(image, destination)
                        elif source and os.path.isfile(source):
                            shutil.copy2(source, destination)
                            ok = True
                        else:
                            ok = False
                        if not ok:
                            raise RuntimeError(f'無法收集貼圖：{image.name}（{source or image.source}）')
                        packaged.append(destination)
                        textures_to_save.append((image, destination))
                    if textures_to_save:
                        progress.update(35, "封裝貼圖並儲存 .blend")
                        for image, destination in textures_to_save:
                            if not image.packed_file or image.is_dirty:
                                try:
                                    with open(destination, "rb") as handle:
                                        data = handle.read()
                                    image.pack(data=data, data_len=len(data))
                                except RuntimeError as exc:
                                    raise RuntimeError(f"無法封裝貼圖：{image.name}（{exc}）") from exc
                            if not image.packed_file:
                                raise RuntimeError(f"無法封裝貼圖：{image.name}")
                        _save_blend_with_packed_textures(output_zip)
                    for image, destination in textures_to_save:
                        staged = bpy.data.images.load(destination, check_existing=False)
                        staged.colorspace_settings.name = image.colorspace_settings.name
                        staged.alpha_mode = image.alpha_mode
                        temporary_images.append(staged)
                        for node in nodes:
                            if node.image == image:
                                node_restore.append((node, image))
                                node.image = staged
                    progress.update(35, f"已收集 {len(packaged)} 張貼圖")
                if selected_actions:
                    progress.update(38, "準備動畫 Actions")
                    action_states = _setup_action_strips(objects, selected_actions)
                options = self._fbx_options(fbx_path)
                options["bake_anim"] = self.bake_anim and has_animation
                if selected_actions:
                    options['bake_anim_use_all_actions'] = False
                    options['bake_anim_use_nla_strips'] = True
                if self.package_textures:
                    # Portable references; the original graph and image datablocks are restored.
                    options['path_mode'] = 'COPY' if self.embed_textures else 'STRIP'
                progress.update(42, "輸出 FBX")
                result = bpy.ops.export_scene.fbx(**options)
                if "FINISHED" not in result or not os.path.isfile(fbx_path):
                    raise RuntimeError("FBX 匯出失敗")
                progress.update(75, "FBX 輸出完成")
                unity_meta_path = ""
                if self.unity_settings and selected_actions and self.keep_fbx:
                    progress.update(76, "建立 Unity 動畫設定")
                    unity_meta_path = fbx_path + ".meta"
                    with open(unity_meta_path, "w", encoding="utf-8", newline="\n") as handle:
                        handle.write(_unity_meta_text(
                            os.path.basename(fbx_path),
                            selected_actions,
                            bpy.data.filepath,
                        ))
                temporary_zip = output_zip + '.partial'
                archive_entries = [
                    (full, os.path.basename(full))
                    for full in (
                        ([fbx_path, unity_meta_path] if unity_meta_path else ([fbx_path] if self.keep_fbx else []))
                        + packaged
                    )
                ]
                # Native COPY references the companion .fbm directory.
                if self.package_textures and self.embed_textures:
                    media_dir = os.path.splitext(fbx_path)[0] + '.fbm'
                    if os.path.isdir(media_dir):
                        for directory, _, filenames in os.walk(media_dir):
                            for filename in filenames:
                                full = os.path.join(directory, filename)
                                archive_entries.append((full, os.path.relpath(full, temp_dir)))
                with zipfile.ZipFile(temporary_zip, "w", zipfile.ZIP_DEFLATED) as archive:
                    archive_total = max(1, len(archive_entries))
                    for archive_index, (full, archive_name) in enumerate(archive_entries, 1):
                        progress.update(
                            78 + int(20 * (archive_index - 1) / archive_total),
                            f"壓縮 ZIP {archive_index}/{len(archive_entries)}",
                        )
                        archive.write(full, archive_name)
                os.replace(temporary_zip, output_zip)
                progress.update(100, "打包完成")
            except Exception as exc:
                self.report({"ERROR"}, f"FBX ZIP 匯出失敗：{exc}")
                return {"CANCELLED"}
            finally:
                try:
                    _restore_action_strips(action_states)
                    for node, image in reversed(node_restore):
                        node.image = image
                    for image in temporary_images:
                        bpy.data.images.remove(image)
                finally:
                    progress.end()
        self.report({"INFO"}, f"已輸出：{output_zip}")
        return {"FINISHED"}


class FBXZIP_MT_presets(Menu):
    bl_idname = "FBXZIP_MT_presets"
    bl_label = "Operator Presets"
    preset_subdir = "operator/export_scene.fbx"
    preset_operator = "script.execute_preset"

    @staticmethod
    def post_cb(context, filepath):
        operator = context.active_operator
        if operator and operator.bl_idname == 'EXPORT_SCENE_OT_fbx_zip':
            _sync_to_native(operator)

    def draw(self, context):
        self.layout.operator("wm.operator_defaults")
        self.layout.separator()
        self.draw_preset(context)


class FBXZIP_OT_preset_add(AddPresetBase, Operator):
    bl_idname = 'export_scene.fbx_zip_preset_add'
    bl_label = 'Save FBX Preset'
    preset_menu = 'FBXZIP_MT_presets'
    preset_subdir = 'operator/export_scene.fbx'
    preset_defines = ['op = bpy.context.active_operator']
    preset_values = ['op.' + name for name in _SYNC_PROPERTIES] + [
        'op.package_textures', 'op.package_all_textures', 'op.keep_fbx', 'op.select_actions',
        'op.unity_settings'
    ]


def _preset_items(self, context):
    items = [("", "Choose Preset", "")]
    for filename in sorted(os.listdir(_preset_dir())):
        if filename.lower().endswith(".json"):
            name = os.path.splitext(filename)[0]
            items.append((name, name, ""))
    return items


class FBXZIP_OT_save_preset(Operator):
    bl_idname = "export_scene.fbx_zip_save_preset"
    bl_label = "Save FBX Preset"

    name: StringProperty(name="Preset Name", default="My FBX Preset")

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        try:
            native = _native_fbx_properties()
            with open(_preset_path(self.name), "w", encoding="utf-8") as handle:
                json.dump(_preset_data(native), handle, ensure_ascii=False, indent=2)
        except Exception as exc:
            self.report({"ERROR"}, f"儲存預設集失敗：{exc}")
            return {"CANCELLED"}
        self.report({"INFO"}, f"已儲存 FBX 預設集：{self.name}")
        return {"FINISHED"}


class FBXZIP_OT_load_preset(Operator):
    bl_idname = "export_scene.fbx_zip_load_preset"
    bl_label = "Load FBX Preset"

    preset: EnumProperty(name="Preset", items=_preset_items)

    def execute(self, context):
        if not self.preset:
            self.report({"ERROR"}, "請先選擇預設集")
            return {"CANCELLED"}
        try:
            with open(_preset_path(self.preset), "r", encoding="utf-8") as handle:
                data = json.load(handle)
            native = _native_fbx_properties()
            _apply_preset(native, data)
        except Exception as exc:
            self.report({"ERROR"}, f"載入預設集失敗：{exc}")
            return {"CANCELLED"}
        self.report({"INFO"}, f"已載入 FBX 預設集：{self.preset}")
        return {"FINISHED"}


class FBXZIP_OT_sync_native(Operator):
    bl_idname = "export_scene.fbx_zip_sync_native"
    bl_label = "Sync FBX Defaults"

    def execute(self, context):
        operator = context.space_data.active_operator if context.area and context.area.type == 'FILE_BROWSER' else context.active_operator
        if operator and operator.bl_idname == 'EXPORT_SCENE_OT_fbx_zip':
            count = _sync_from_native(operator)
        else:
            count = len([name for name in _SYNC_PROPERTIES if hasattr(_native_fbx_properties(), name)])
        self.report({"INFO"}, f"已同步 Blender 原生 FBX 選項：{count} 項")
        return {"FINISHED"}


class FBXZIP_OT_online_update(Operator):
    bl_idname = "export_scene.fbx_zip_online_update"
    bl_label = "線上更新"
    bl_description = "從 Faidlix/BlenderAddons 檢查並安裝最新版"
    bl_options = {'INTERNAL'}

    force: BoolProperty(default=False, options={'HIDDEN'})

    def execute(self, context):
        context.preferences.system.use_online_access = True
        _set_update_status("檢查更新中…", clear_after=0)
        repo_index, repo = _ensure_repository(context)
        if repo is None:
            message = "無法建立更新來源"
            _set_update_status(message)
            self.report({'ERROR'}, message)
            return {'CANCELLED'}
        try:
            sync_result = bpy.ops.extensions.repo_sync(repo_index=repo_index)
        except RuntimeError as exc:
            message = f"更新失敗：{exc}"
            _set_update_status(message)
            self.report({'ERROR'}, message)
            return {'CANCELLED'}
        if sync_result != {'FINISHED'}:
            message = "更新同步未完成"
            _set_update_status(message)
            self.report({'ERROR'}, message)
            return {'CANCELLED'}
        latest = _latest_version(_repository_index(repo))
        if not latest:
            message = "索引中找不到外掛"
            _set_update_status(message)
            self.report({'ERROR'}, message)
            return {'CANCELLED'}
        if latest <= ADDON_VERSION and not self.force:
            message = f"已是最新版 {'.'.join(map(str, ADDON_VERSION))}"
            _set_update_status(message)
            bpy.ops.wm.save_userpref()
            self.report({'INFO'}, message)
            return {'FINISHED'}

        version_text = ".".join(map(str, latest))

        def install_after_operator_returns():
            try:
                result = bpy.ops.extensions.package_install(
                    repo_index=repo_index,
                    pkg_id=PACKAGE_ID,
                    enable_on_install=True,
                )
                if result != {'FINISHED'}:
                    raise RuntimeError(str(result))
                _set_update_status(f"更新完成 {version_text}")
                bpy.ops.wm.save_userpref()
            except Exception as exc:
                _set_update_status(f"更新失敗：{exc}")
                print(f"Faidlix_Fbx ZipExporter update failed: {exc}")
            return None

        bpy.app.timers.register(install_after_operator_returns, first_interval=0.1)
        message = f"準備安裝 {version_text}…"
        _set_update_status(message, clear_after=0)
        self.report({'INFO'}, message)
        return {'FINISHED'}


class FBXZIP_PT_panel(Panel):
    bl_label = "Faidlix_Fbx ZipExporter"
    bl_idname = "FBXZIP_PT_panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Faidlix"
    bl_order = 20
    bl_options = {'DEFAULT_CLOSED'}

    def draw_header_preset(self, _context):
        row = self.layout.row(align=True)
        row.alignment = "RIGHT"
        row.label(text=f"v{'.'.join(map(str, ADDON_VERSION))}")

    def draw(self, context):
        layout = self.layout
        row = layout.row(align=True)
        row.operator(FBXZIP_OT_export.bl_idname, text="Export FBX + ZIP", icon="EXPORT")
        row.operator(FBXZIP_OT_online_update.bl_idname, text=_UPDATE_STATUS or "線上更新", icon="FILE_REFRESH")


classes = (
    FBXZIP_PG_action_item,
    FBXZIP_PG_texture_item,
    FBXZIP_PG_material_item,
    FBXZIP_UL_actions,
    FBXZIP_UL_textures,
    FBXZIP_UL_materials,
    FBXZIP_MT_presets,
    FBXZIP_OT_preset_add,
    FBXZIP_OT_action_select,
    FBXZIP_OT_material_names_reset,
    FBXZIP_OT_texture_list_action,
    FBXZIP_OT_texture_choose,
    FBXZIP_OT_texture_settings,
    FBXZIP_OT_action_conflicts,
    FBXZIP_OT_export,
    FBXZIP_OT_save_preset,
    FBXZIP_OT_load_preset,
    FBXZIP_OT_sync_native,
    FBXZIP_OT_online_update,
    FBXZIP_PT_panel,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.WindowManager.fbxzip_action_items = CollectionProperty(type=FBXZIP_PG_action_item)
    bpy.types.WindowManager.fbxzip_action_index = IntProperty(default=0)
    bpy.types.WindowManager.fbxzip_texture_items = CollectionProperty(type=FBXZIP_PG_texture_item)
    bpy.types.WindowManager.fbxzip_texture_index = IntProperty(default=0)
    bpy.types.WindowManager.fbxzip_material_items = CollectionProperty(type=FBXZIP_PG_material_item)
    bpy.types.WindowManager.fbxzip_material_index = IntProperty(default=0)


def unregister():
    for name in (
        "fbxzip_action_items",
        "fbxzip_action_index",
        "fbxzip_texture_items",
        "fbxzip_texture_index",
        "fbxzip_material_items",
        "fbxzip_material_index",
    ):
        if hasattr(bpy.types.WindowManager, name):
            delattr(bpy.types.WindowManager, name)
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)


if __name__ == "__main__":
    register()
