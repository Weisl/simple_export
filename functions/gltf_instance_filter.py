import contextlib
import inspect


def _gltf_tree_class():
    """Return the glTF exporter's VExportTree class, or None if this Blender build has no known location."""
    try:
        from io_scene_gltf2.blender.exp.tree import VExportTree  # Blender 4.2+
        return VExportTree
    except ImportError:
        pass
    try:
        from io_scene_gltf2.blender.exp.gltf2_blender_gather_tree import VExportTree  # older layouts
        return VExportTree
    except ImportError:
        return None


@contextlib.contextmanager
def skip_render_hidden_objects():
    """Leave objects that are disabled for render out of glTF exports, including inside collection instances.

    Blender's glTF option Renderable Objects (``use_renderable``) checks only objects the scene holds directly.
    Objects that come in through a collection instance inherit the instancer's result, so a collider or boolean
    cutter hidden for render inside an instanced collection is still exported as a visible mesh. While this context
    is active, the glTF exporter drops every hidden-for-render object. Other exporters are not affected.
    """
    tree_class = _gltf_tree_class()
    if tree_class is None or not hasattr(tree_class, "node_filter_not_inheritable_is_kept"):
        yield
        return

    original = tree_class.node_filter_not_inheritable_is_kept

    def node_filter_not_inheritable_is_kept(self, uuid):
        blender_object = self.nodes[uuid].blender_object
        if blender_object is not None and getattr(blender_object, "hide_render", False):
            return False
        return original(self, uuid)

    tree_class.node_filter_not_inheritable_is_kept = node_filter_not_inheritable_is_kept
    try:
        yield
    finally:
        tree_class.node_filter_not_inheritable_is_kept = original


@contextlib.contextmanager
def keep_instanced_collection_content():
    """Keep the objects inside collection instances in glTF collection exports (Blender 5.3+).

    From Blender 5.3 the glTF exporter checks every object inside a collection instance on its own, and one of
    those checks is "is this object in the exported collection". The objects of an instanced collection never are,
    so a collection export keeps only the instancer empty and drops all of its content. While this context is
    active, objects inside an instance skip only that membership check; the instancer itself is still checked
    and its result still applies to everything it instances. Blender versions without the per-object check
    (no ``in_instance`` parameter) are left unchanged.
    """
    tree_class = _gltf_tree_class()
    original = getattr(tree_class, "node_filter_inheritable_is_kept", None) if tree_class else None
    try:
        takes_in_instance = original is not None and "in_instance" in inspect.signature(original).parameters
    except (TypeError, ValueError):
        takes_in_instance = False
    if not takes_in_instance:
        yield
        return

    def node_filter_inheritable_is_kept(self, uuid, in_instance=False):
        settings = self.export_settings
        if not in_instance or not settings.get('gltf_collection'):
            return original(self, uuid, in_instance)
        # Without a collection the filter falls back to the active-collection check, which fails the same way.
        saved = {key: settings.get(key) for key in ('gltf_collection', 'gltf_active_collection')}
        settings['gltf_collection'] = ''
        settings['gltf_active_collection'] = False
        try:
            return original(self, uuid, in_instance)
        finally:
            settings.update(saved)

    tree_class.node_filter_inheritable_is_kept = node_filter_inheritable_is_kept
    try:
        yield
    finally:
        tree_class.node_filter_inheritable_is_kept = original
