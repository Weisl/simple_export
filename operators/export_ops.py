import contextlib

import bpy
import os

from .. import __package__ as base_package
from ..functions.collection_layer import (
    set_active_layer_Collection, ensure_layer_collection_included, ViewLayerIsolation,
)
from ..functions.collection_offset import apply_collection_offset
from ..functions.pre_export_ops import (
    apply_triangulate_modifiers, remove_triangulate_modifiers,
    apply_scale_for_export, restore_scale_after_export,
    apply_rotation_for_export, restore_rotation_after_export,
    apply_transform_for_export, restore_transform_after_export,
    apply_pre_rotation, restore_pre_rotation,
)
from ..functions.exporter_funcs import find_exporter, get_exporter_id, add_extension, exporter_bakes_animation
from ..functions.gltf_instance_filter import keep_instanced_collection_content, skip_render_hidden_objects
from ..functions.collection_selection import get_export_collection_list
from ..functions.path_utils import clean_relative_path, ensure_export_folder_exists, make_folder_path_absolute
from ..functions.vallidate_func import (
    validate_collection, post_export_checks, pre_export_checks, check_collection_warnings,
    get_collection_export_statistics,
)


def call_export_popup(export_results, context):
    """Handle cancellation with results."""
    if bpy.app.background:
        return {'CANCELLED'}
    # Store results in WindowManager
    context.window_manager.export_data_info = str(export_results)

    bpy.ops.wm.call_panel(name="SIMPLEEXPORTER_PT_ExportResultsPanel")
    return {'CANCELLED'}


# Operator to export selected collections
class SCENE_OT_ExportCollectionsSelection(bpy.types.Operator):
    bl_idname = "simple_export.export_collections"
    bl_label = "Export Selected"
    bl_description = "Export selected collections with their exporters and settings."
    bl_options = {'REGISTER', 'UNDO', 'PRESET'}

    # Internal Properties   
    outliner: bpy.props.BoolProperty(default=False, options={'HIDDEN'})
    individual_collection: bpy.props.BoolProperty(default=False, options={'HIDDEN'})
    collection_name: bpy.props.StringProperty(name="Collection Name", default='',
                                              description="Name of the collection to process", options={'HIDDEN'})
    # Todo: Overwrite pre export settings like move_by_collection_offset

    def execute(self, context):
        export_results = []
        export_collections = []

        error_count = 0
        success_count = 0
        offset = (0.0, 0.0, 0.0)

        prefs = context.preferences.addons[base_package].preferences
        scene = context.scene

        # Get Export Collections
        collection_list = get_export_collection_list(
            context,
            outliner=self.outliner,
            individual_collection=self.individual_collection,
            collection_name=self.collection_name,
        )

        if not collection_list:
            self.report({'WARNING'}, "No valid collections found for export.")
            return {'CANCELLED'}

        # --- Pre-pass: detect duplicate output paths ---
        # Resolve each collection's export path without modifying exporter state,
        # then flag every collection involved in a conflict so nothing overwrites silently.
        _path_to_col_names = {}  # abs_path -> [collection_name, ...]
        for _col in collection_list:
            if not _col.exporters:
                continue
            _exp = find_exporter(_col)
            if not _exp:
                continue
            _raw_fp = _exp.export_properties.filepath
            if not _raw_fp or (not bpy.data.filepath and _raw_fp.startswith("//")):
                continue
            try:
                _abs = make_folder_path_absolute(clean_relative_path(add_extension(_exp)))
            except Exception:
                continue
            _path_to_col_names.setdefault(_abs, []).append(_col.name)

        # Build per-collection error messages for every path that is shared
        _skip_duplicates = {}  # col_name -> error message string
        for _abs_path, _col_names in _path_to_col_names.items():
            if len(_col_names) > 1:
                _filename = os.path.basename(_abs_path)
                for _col_name in _col_names:
                    _others = ', '.join(f"'{n}'" for n in _col_names if n != _col_name)
                    _skip_duplicates[_col_name] = (
                        f"Duplicate output path '{_filename}' — also targeted by: {_others}. "
                        "Assign unique paths before exporting."
                    )

        # Emit error results for all duplicates up front so they appear in the popup
        for _col_name, _dup_msg in _skip_duplicates.items():
            export_results.append({
                'name': _col_name, 'success': False, 'filepath': '',
                'message': _dup_msg, 'warnings': [],
            })
            _dup_col = bpy.data.collections.get(_col_name)
            if _dup_col:
                _dup_col.last_export_failed = True
            error_count += 1

        total = len(collection_list)

        # Isolation state is captured on the first isolated collection and
        # restored once after the loop (one full-scene re-evaluation, not one
        # per collection).
        isolation = ViewLayerIsolation(context.view_layer, scene)

        # Iterate over export collections
        try:
            for i, collection in enumerate(collection_list):
                print(f"[Simple Export] Exporting {i + 1}/{total}: {collection.name}")
                # Declare backup state before try so finally block can always access them
                scale_backup = {}
                rotation_backup = {}
                transform_backup = {}
                triangulate_backup = {}
                pre_rotate_backup = {}
                ops = None  # per-collection pre-export ops; set inside try after validation
                restore_layer_exclusion = None  # set inside try; re-applies view-layer exclude state

                try:
                    # Skip collections already flagged by the duplicate-path pre-pass
                    if collection.name in _skip_duplicates:
                        continue

                    if not collection.exporters:
                        continue

                    collection = validate_collection(collection.name)
                    if not collection:
                        continue

                    if not collection.all_objects:
                        export_results.append(
                            {'name': collection.name, 'success': False, 'filepath': '',
                             'message': "Collection is empty. Nothing to export.", 'warnings': []})
                        collection.last_export_failed = True
                        error_count += 1
                        continue

                    # An excluded collection (Outliner checkbox unticked) is invisible
                    # to Blender's collection exporters, which then silently write
                    # nothing. Temporarily re-include it (and any excluded ancestor)
                    # so its geometry exports; a warning is surfaced below.
                    #
                    # With isolation, only this collection stays in the view
                    # layer so baked frames don't re-evaluate every other rig in
                    # the scene; isolation re-includes it and restores after the loop.
                    # Once isolating, keep isolating: the rest is already excluded.
                    _isolate_exporter = find_exporter(collection)
                    if _isolate_exporter and (
                            isolation.active
                            or prefs.isolate_during_export == 'ALWAYS'
                            or (prefs.isolate_during_export == 'ANIMATED'
                                and exporter_bakes_animation(_isolate_exporter))):
                        layer_excluded = isolation.isolate(collection.name)
                    else:
                        layer_excluded, restore_layer_exclusion = ensure_layer_collection_included(collection.name)

                    set_active_layer_Collection(collection.name)

                    # bpy.ops.collection.exporter_export() runs against the active
                    # layer collection by index - if the switch above did not take
                    # (e.g. the collection is still not in the view layer), the
                    # export would silently write to whatever collection *is* active.
                    # Fail loudly instead.
                    active_lc = context.view_layer.active_layer_collection
                    if active_lc is None or active_lc.collection != collection:
                        raise ValueError(
                            f"Could not activate '{collection.name}' for export - it may not be "
                            "linked to the current view layer. Link it to the scene and try again."
                        )

                    # Find and validate exporter
                    exporter = find_exporter(collection)

                    if not exporter:
                        continue

                    exporter_id = get_exporter_id(self, collection, exporter)

                    # Pre-export checks
                    raw_filepath = exporter.export_properties.filepath
                    if not raw_filepath:
                        raise ValueError(f"No export path set for '{collection.name}'. Please assign one before exporting.")

                    # Catch relative paths when blend file is not saved
                    if not bpy.data.filepath and raw_filepath.startswith("//"):
                        raise ValueError(
                            f"'{collection.name}' uses a relative export path but the .blend file has not been saved. "
                            "Save the .blend file first, or switch to an absolute export path."
                        )

                    # TODO: Reaply extension based on exporter type
                    export_path = add_extension(exporter)

                    # Apply updates to exporter  (unfortunately necessary for the add extension to work)
                    exporter.export_properties.filepath = export_path

                    export_path = clean_relative_path(export_path)

                    folder_ok, folder_msg = ensure_export_folder_exists(export_path)
                    if not folder_ok:
                        raise ValueError(folder_msg)

                    # Non-blocking pre-export warnings (hidden objects, missing libraries, textures…)
                    pre_export_warnings = check_collection_warnings(collection, exporter)

                    # Optional object/material/UV-set breakdown, gated behind preferences
                    # since it walks all_objects again and most users don't want it.
                    statistics = get_collection_export_statistics(collection) if prefs.show_export_statistics else None

                    if layer_excluded:
                        pre_export_warnings.append({
                            'severity': 'INFO',
                            'message': (
                                "Collection was excluded from the view layer (Outliner checkbox); "
                                "it was temporarily re-enabled so its objects could be exported."
                            ),
                        })

                    # Overwrite settings:
                    # Having use_selection causes unpredictable behavior and is not exposed to the UI.
                    if hasattr(exporter.export_properties, "use_selection"):
                        exporter.export_properties.use_selection = False

                    file_exists_before, file_timestamp_before = pre_export_checks(export_path)

                    # Per-collection pre-export operations
                    ops = collection.pre_export_ops

                    # Apply transforms (apply_transform subsumes scale+rotation)
                    if ops.apply_transform_before_export:
                        transform_backup = apply_transform_for_export(collection)
                    else:
                        if ops.apply_scale_before_export:
                            scale_backup = apply_scale_for_export(collection)
                        if ops.apply_rotation_before_export:
                            rotation_backup = apply_rotation_for_export(collection)

                    # Triangulate (order-independent relative to transform baking)
                    if ops.triangulate_before_export:
                        triangulate_backup = apply_triangulate_modifiers(collection)

                    # Apply collection offset after transform baking
                    if ops.move_by_collection_offset:
                        offset = collection.instance_offset.copy()
                        apply_collection_offset(collection, offset)

                    # Pre-rotate last (rotation offset over final position)
                    if ops.pre_rotate_objects:
                        pre_rotate_backup = apply_pre_rotation(collection, ops.pre_rotate_euler)

                    export_collections.append(collection)

                    # Bail out before calling the exporter if the target file is read-only,
                    # so Blender's internal error popup is never triggered.
                    # Use make_folder_path_absolute because clean_relative_path may leave
                    # Blender-relative "//" prefixes that os.path.exists cannot resolve.
                    _abs_export_path = make_folder_path_absolute(export_path)
                    _abs_export_dir = os.path.dirname(_abs_export_path)
                    if not os.path.exists(_abs_export_dir):
                        raise FileNotFoundError(f"Export directory does not exist: '{_abs_export_dir}'.")
                    if not os.access(_abs_export_dir, os.W_OK):
                        raise PermissionError(f"Export directory is not writable: '{_abs_export_dir}'.")
                    if os.path.exists(_abs_export_path) and not os.access(_abs_export_path, os.W_OK):
                        raise PermissionError(f"Export file is read-only: '{_abs_export_path}'.")

                    # Perform the export
                    with keep_instanced_collection_content(), \
                            skip_render_hidden_objects() if ops.skip_render_hidden_objects else contextlib.nullcontext():
                        bpy.ops.collection.exporter_export(index=exporter_id)

                    # Post-export validation
                    success, message = post_export_checks(export_path, file_exists_before, file_timestamp_before)
                    export_results.append({
                        'name': collection.name, 'success': success, 'filepath': export_path,
                        'message': message, 'warnings': pre_export_warnings, 'statistics': statistics,
                    })
                    collection.last_export_failed = not success
                    if not success:
                        error_count += 1
                    else:
                        success_count += 1


                except Exception as e:
                    # Handle errors in one place
                    export_results.append({
                        'name': collection.name or "Unknown Collection", 'success': False,
                        'filepath': '', 'message': str(e), 'warnings': [],
                    })
                    collection.last_export_failed = True
                    error_count += 1

                finally:
                    # Restore in reverse order of application (ops may be None if we continued early)
                    if ops and collection:
                        if ops.pre_rotate_objects:
                            restore_pre_rotation(collection, pre_rotate_backup)
                        if ops.move_by_collection_offset:
                            apply_collection_offset(collection, offset, inverse=True)
                        if ops.triangulate_before_export:
                            remove_triangulate_modifiers(collection, triangulate_backup)
                        if ops.apply_transform_before_export:
                            restore_transform_after_export(collection, transform_backup)
                        else:
                            if ops.apply_rotation_before_export:
                                restore_rotation_after_export(collection, rotation_backup)
                            if ops.apply_scale_before_export:
                                restore_scale_after_export(collection, scale_backup)

                    # Re-apply the collection's original view-layer exclude state
                    # (done last, after any object/mesh restoration above).
                    if restore_layer_exclusion is not None:
                        restore_layer_exclusion()
        finally:
            isolation.restore()

        if error_count == 0:
            self.report({'INFO'}, f"Exported {success_count}/{total} collections")
            # Always show export infos
            if not prefs.report_errors_only:
                call_export_popup(export_results, context)

            return {'FINISHED'}
        elif success_count > 0:
            self.report({'WARNING'}, f"Exported {success_count}/{total} collections ({error_count} failed)")
            call_export_popup(export_results, context)
            return {'CANCELLED'}
        else:
            self.report({'WARNING'}, f"Export failed — 0/{total} collections exported")
            call_export_popup(export_results, context)
            return {'CANCELLED'}


classes = (
    SCENE_OT_ExportCollectionsSelection,
)


# Register the scene property
def register():
    from bpy.utils import register_class
    for cls in classes:
        register_class(cls)


def unregister():
    from bpy.utils import unregister_class
    for cls in reversed(classes):
        if 'bl_rna' in cls.__dict__:
            unregister_class(cls)
