"""用途：从用户提供的 Blender 整星场景生成仅用于外观展示的模型。
参数：blender -b --factory-startup --disable-autoexec satellite_inorbit.blend --python-exit-code 1 -P scripts/export_blender_display.py
输出：覆盖 src/sat_sim/web/spacecraft-display.glb，保留源场景、参考 CAD 和仿真配置。使用 Blender 5.2 自带的 bpy。
"""

from pathlib import Path
import bpy

root = bpy.data.objects["SAT_root"]
root.animation_data_clear()
root.constraints.clear()
root.location = (0, 0, 0)
root.rotation_mode = "XYZ"
root.rotation_euler = (0, 0, 0)
root.scale = (1, 1, 1)
bpy.context.view_layer.update()
parts = [
    obj
    for obj in root.children_recursive
    if obj.type == "MESH" and not obj.name.startswith("ax")
]
for obj in parts:
    if obj.name.startswith(("cell", "dish", "payload_lens")):
        continue
    if not any(mod.type == "BEVEL" for mod in obj.modifiers):
        bpy.ops.object.select_all(action="DESELECT")
        bpy.context.view_layer.objects.active = obj
        obj.select_set(True)
        bpy.ops.object.transform_apply(location=False, rotation=False, scale=True)
        bevel = obj.modifiers.new("Edge highlights", "BEVEL")
        bevel.width = min(0.035, min(obj.dimensions) * 0.22)
        bevel.segments = 3
        bevel.limit_method = "ANGLE"
        bevel.harden_normals = True
        obj.modifiers.new("Surface normals", "WEIGHTED_NORMAL")


# Presentation-only trim and fasteners, excluded from the CAD and dynamics models.
def metal(name, color, roughness):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    shader = mat.node_tree.nodes.get("Principled BSDF")
    shader.inputs["Base Color"].default_value = (*color, 1)
    shader.inputs["Metallic"].default_value = 0.67
    shader.inputs["Roughness"].default_value = roughness
    return mat


silver = metal("Brushed aluminium", (0.62, 0.69, 0.76), 0.32)
graphite = metal("Anodized trim", (0.08, 0.105, 0.16), 0.28)
for side in (-1, 1):
    for z in (-1.39, 1.39):
        bpy.ops.mesh.primitive_cube_add(size=1, location=(0, 1.215 * side, z))
        rail = bpy.context.object
        rail.dimensions = (3.94, 0.09, 0.104)
        bpy.ops.object.transform_apply(location=False, rotation=False, scale=True)
        bevel = rail.modifiers.new("Trim edge", "BEVEL")
        bevel.width = 0.015
        bevel.segments = 3
        rail.data.materials.append(silver)
        parts.append(rail)
        for x in (-1.84, -0.92, 0, 0.92, 1.84):
            bpy.ops.mesh.primitive_cylinder_add(
                vertices=12,
                radius=0.032,
                depth=0.02,
                location=(x, 1.267 * side, z),
                rotation=(1.5707963268, 0, 0),
            )
            bolt = bpy.context.object
            bolt.data.materials.append(graphite)
            parts.append(bolt)
bpy.ops.object.select_all(action="DESELECT")
for obj in parts:
    obj.select_set(True)
root.select_set(True)
target = Path(__file__).resolve().parents[1] / "src/sat_sim/web/spacecraft-display.glb"
bpy.ops.export_scene.gltf(
    filepath=str(target),
    export_format="GLB",
    use_selection=True,
    export_apply=True,
    export_animations=False,
    export_cameras=False,
    export_lights=False,
)
print("Exported", len(parts), target.stat().st_size)
