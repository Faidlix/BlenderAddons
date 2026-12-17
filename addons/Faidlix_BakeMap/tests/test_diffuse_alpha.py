"""Run Blender --background --factory-startup --python this file.

Bake a constant-color cube and verify Roughness in Diffuse Alpha, rebake reuse,
and switching back to Separate or Metallic Alpha.
"""

import runpy
from pathlib import Path
import bpy

addon = runpy.run_path(str(Path(__file__).resolve().parents[1] / "__init__.py"))
addon["register"]()
source = bpy.context.object
mat = bpy.data.materials.new("Source")
mat.use_nodes = True
bsdf = next(n for n in mat.node_tree.nodes if n.type == 'BSDF_PRINCIPLED')
bsdf.inputs["Base Color"].default_value = (0.4, 0.2, 0.1, 1)
bsdf.inputs["Roughness"].default_value = 0.65
bsdf.inputs["Metallic"].default_value = 0.3
source.data.materials.clear()
source.data.materials.append(mat)
target = source.copy()
target.data = source.data.copy()
bpy.context.collection.objects.link(target)
settings = bpy.context.scene.faidlix_bakemap
settings.reference_object = source
settings.target_object = target
for _, _, prop in addon["BAKE_PASSES"]:
    setattr(settings, prop, False)
settings.bake_roughness = True
settings.roughness_output = 'DIFFUSE_ALPHA'
settings.roughness_size = 'CUSTOM'
settings.roughness_width = settings.roughness_height = 32
settings.diffuse_size = '256'
assert addon["_settings_map_size"](settings, 'Diffuse') == (32, 32)
assert [p[0] for p in addon["_selected_passes"](settings)] == ['Diffuse', 'Roughness']
mapping = settings.material_mappings.add()
addon["_ensure_mapping_outputs"](mapping, settings)
assert addon["_mapping_map_size"](mapping, 'Diffuse', settings) == (32, 32)
for attempt in range(2):
    assert bpy.ops.faidlix.bake() == {'FINISHED'}
    output = target.data.materials[0]
    diffuse = addon["_existing_bake_image"](output, 'Diffuse')
    rough = addon["_existing_bake_image"](output, 'Roughness')
    if attempt == 0:
        original = diffuse
    assert original == diffuse
    assert tuple(diffuse.size) == (32, 32)
    assert diffuse.alpha_mode == 'CHANNEL_PACKED'
    pixels = list(diffuse.pixels)
    pixel = next(pixels[i:i+4] for i in range(0, len(pixels), 4) if pixels[i] > 0.2)
    assert pixel[0] > pixel[1] > pixel[2] and abs(pixel[3] - 0.65) < 0.03, pixel
    principled = addon["_principled_node"](output)
    assert principled.inputs['Base Color'].links[0].from_node.image == diffuse
    link = principled.inputs['Roughness'].links[0]
    assert link.from_socket.name == 'Alpha' and link.from_node.image == diffuse
    assert rough.get('faidlix_intermediate_map')
settings.roughness_output = 'SEPARATE'
settings.bake_diffuse = True
addon["_connect_selected_results"]([output], settings)
assert not rough.get('faidlix_intermediate_map')
assert principled.inputs['Roughness'].links[0].from_node.image == rough
settings.roughness_output = 'METALLIC_ALPHA'
assert bpy.ops.faidlix.bake() == {'FINISHED'}
link = addon["_principled_node"](target.data.materials[0]).inputs['Roughness'].links[0]
assert link.from_socket.name == 'Alpha'
assert link.from_node.image == addon["_existing_bake_image"](target.data.materials[0], 'Metallic')
cards = list(addon["_rebake_cards"](target, 'PARTIAL'))
assert [(name, bool(alpha)) for _, name, _, alpha in cards] == [('Diffuse', False), ('Metallic', True)]
packed_image = link.from_node.image
addon["_rebake_preview"](diffuse)
addon["_rebake_preview"](packed_image, alpha=True)
before = list(diffuse.pixels)
assert bpy.ops.faidlix.toggle_rebake_map(key="PARTIAL:0:Diffuse") == {'FINISHED'}
bsdf.inputs["Base Color"].default_value = (0.1, 0.5, 0.1, 1)
bsdf.inputs["Roughness"].default_value = 0.25
assert bpy.ops.faidlix.bake(use_map_selection=True) == {'FINISHED'}
assert list(diffuse.pixels) == before
assert principled.inputs["Base Color"].links[0].from_node.image == diffuse
assert any(abs(value - 0.25) < 0.03 for value in list(packed_image.pixels)[3::4])
print("DIFFUSE_ALPHA_BAKE_REBAKE_SWITCH_PASS")
