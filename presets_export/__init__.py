import os

import bpy

from ..core.export_formats import ExportFormats
from importlib import import_module

files = [
    # Add files here
]


def get_blender_version():
    return bpy.app.version


def get_versioned_module(version, preset_type):
    major, minor, _ = version
    if major == 5 and minor >= 3:
        return f".blender_5_3.preset_data_{preset_type}"
    elif major == 5 and minor >= 2:
        return f".blender_5_2.preset_data_{preset_type}"
    elif major == 5 and minor >= 1:
        return f".blender_5_1.preset_data_{preset_type}"
    elif major == 5 and minor >= 0:
        return f".blender_5_0.preset_data_{preset_type}"
    elif major == 4 and minor >= 5:
        return f".blender_4_5.preset_data_{preset_type}"
    else:
        return f".blender_4_2.preset_data_{preset_type}"


def export_preset_file_content(preset_data):
    """Return the text of a Blender operator preset file that sets every value of ``preset_data``."""
    lines = ["import bpy\n\n", "op = bpy.context.active_operator\n\n"]
    for key, value in preset_data.items():
        lines.append(f"op.{key} = {repr(value) if isinstance(value, str) else value}\n")
    return "".join(lines)


def save_export_presets(preset_name, preset_folder, preset_data):
    """
    Save the given preset as a Blender preset.

    Args:
        preset_name (str): The name of the preset.
        preset_folder (str): The folder where the preset should be saved.
        preset_data (dict): The preset containing preference settings.

    Returns:
        None
    """
    if not isinstance(preset_folder, str):
        return

    if not isinstance(preset_data, dict):
        return

    os.makedirs(preset_folder, exist_ok=True)

    preset_file_path = os.path.join(preset_folder, f'{preset_name}.py')

    try:
        with open(preset_file_path, 'w', encoding='utf-8') as preset_file:
            preset_file.write(export_preset_file_content(preset_data))
    except IOError:
        pass  # Handle file write errors silently


def get_fbx_presets_folder():
    export_format = ExportFormats.get("FBX")
    return export_format.preset_folder


def get_gltf_presets_folder():
    export_format = ExportFormats.get("GLTF")
    return export_format.preset_folder


def get_usd_presets_folder():
    export_format = ExportFormats.get("USD")
    return export_format.preset_folder


def get_abc_presets_folder():
    export_format = ExportFormats.get("ABC")
    return export_format.preset_folder


def _file_differs(path, content):
    try:
        with open(path, 'r', encoding='utf-8') as preset_file:
            return preset_file.read() != content
    except (IOError, UnicodeDecodeError):
        return True


def create_export_preset_files(preset_data, preset_folder, saved_preset_files=None):
    """Write the built-in presets, and rewrite any whose file differs from the addon's data.

    Built-in presets belong to the addon, so their files are kept current: a new addon version or Blender version
    can change their values or option names, and a preset folder copied from an older Blender version can hold
    options the running version doesn't have. Presets with other names (the user's own) are never touched.
    ``saved_preset_files`` is unused and kept for compatibility.
    """
    if not preset_folder or not os.path.isdir(preset_folder):
        return

    for preset_name, preset in preset_data.items():
        path = os.path.join(preset_folder, f"{preset_name}.py")
        if _file_differs(path, export_preset_file_content(preset)):
            save_export_presets(preset_name, preset_folder, preset)


def initialize_presets():
    version = get_blender_version()
    for preset_type in ["fbx", "gltf", "usd", "abc"]:
        module_name = get_versioned_module(version, preset_type)
        try:
            presets_module = import_module(module_name, package=__package__)
        except ImportError:
            print(f"Warning: Could not import {module_name} for Blender {version}")
            continue

        preset_folder = globals()[f"get_{preset_type}_presets_folder"]()
        if not preset_folder or not isinstance(preset_folder, str):
            continue

        os.makedirs(preset_folder, exist_ok=True)
        create_export_preset_files(getattr(presets_module, f"presets_{preset_type}"), preset_folder)


def register():
    for file in files:
        file.register()

    initialize_presets()


def unregister():
    for file in reversed(files):
        file.unregister()
