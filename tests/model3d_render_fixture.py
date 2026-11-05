"""Blender로만 실행하는 오프라인 렌더 검증용 캐릭터. 운영 콘텐츠를 쓰지 않는다."""
import sys
from pathlib import Path

import bpy


def material(name, color):
    mat = bpy.data.materials.new(name)
    mat.diffuse_color = (*color, 1)
    mat.use_nodes = True
    mat.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value = (*color, 1)
    return mat


def part(name, location, scale, mat, sphere=False):
    if sphere:
        bpy.ops.mesh.primitive_uv_sphere_add(segments=16, ring_count=8, location=location)
    else:
        bpy.ops.mesh.primitive_cube_add(size=1, location=location)
    obj = bpy.context.object
    obj.name, obj.scale = name, scale
    obj.data.materials.append(mat)
    return obj


def main():
    output = Path(sys.argv[sys.argv.index("--") + 1])
    output.parent.mkdir(parents=True, exist_ok=True)
    bpy.ops.object.select_all(action="SELECT")
    bpy.ops.object.delete(use_global=False)
    skin = material("skin", (0.72, 0.43, 0.24))
    blue = material("coat", (0.015, 0.14, 0.65))
    dark = material("hair_and_shoes", (0.025, 0.02, 0.04))
    white = material("eyes", (0.95, 0.95, 0.95))
    part("torso", (0, 0, 1.05), (0.55, 0.32, 0.65), blue)
    part("head", (0, 0, 1.65), (0.25, 0.22, 0.29), skin, True)
    part("hair", (0, 0.01, 1.86), (0.25, 0.21, 0.11), dark, True)
    for x in (-0.09, 0.09):
        part("eye", (x, -0.205, 1.7), (0.036, 0.028, 0.04), white, True)
        part("pupil", (x, -0.231, 1.7), (0.014, 0.012, 0.021), dark, True)
    for x in (-0.4, 0.4):
        part("arm", (x, 0, 1.0), (0.19, 0.24, 0.62), blue)
        part("hand", (x, 0, 0.67), (0.1, 0.12, 0.12), skin, True)
    for x in (-0.15, 0.15):
        part("leg", (x, 0, 0.36), (0.2, 0.25, 0.7), dark)
        part("foot", (x, -0.08, 0.065), (0.23, 0.42, 0.13), dark)
    bpy.ops.export_scene.gltf(filepath=str(output), export_format="GLB", use_selection=False)


if __name__ == "__main__":
    main()
