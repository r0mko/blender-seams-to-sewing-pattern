import bpy
from os.path import basename
from xml.sax.saxutils import escape
from bpy.props import (
    StringProperty,
    BoolProperty,
    EnumProperty,
    IntVectorProperty,
    FloatProperty,
)
import bmesh
import mathutils
import random
from collections import defaultdict


class SeamSegment:
    """Contiguous sewing seam on one pattern piece that connects to another piece.

    Identified topologically: a maximal run of boundary vertices on face group
    ``fg_idx`` where every vertex has a wire edge leading to the same other face
    group ``other_fg_idx``.  Two SeamSegment objects that share the same
    ``wire_key`` (frozenset of wire-edge indices) represent the two sides of the
    same physical seam and are assigned the same ``seam_id``.
    """
    __slots__ = ('fg_idx', 'other_fg_idx', 'loops', 'wire_edges',
                 'wire_key', 'seam_id')

    def __init__(self, fg_idx, other_fg_idx, loops, wire_edges):
        self.fg_idx = fg_idx
        self.other_fg_idx = other_fg_idx
        self.loops = loops            # ordered BMLoop list on fg_idx boundary
        self.wire_edges = wire_edges  # corresponding wire edges (same order)
        self.wire_key = frozenset(e.index for e in wire_edges)
        self.seam_id = -1             # assigned after deduplication


class Export_Sewingpattern(bpy.types.Operator):
    """Export Sewingpattern to .SVG file format. This should be called after the Seams to Sewing Pattern operator"""

    bl_idname = "object.export_sewingpattern"
    bl_label = "Export Sewing Pattern"
    bl_options = {'REGISTER', 'UNDO'}

    filepath: StringProperty(
        subtype='FILE_PATH',
    )
    alignment_markers: EnumProperty(
        items=(
            ('OFF', "Off",
             "No alignment markers"),
            ('SEAM', "Marked as seam",
             "Use sewing edges manually marked as seam"),
            ('AUTO', "Autodetect + seam",
             "Finds sewing edges of corners automatically and marks them as seam"),
        ),
        name="Alignment markers",
        description="Exports matching colored lines on the borders of sewing patterns to assist with alignment",
        default='AUTO',
    )
    file_format: EnumProperty(
        items=(
            ('SVG', "Scalable Vector Graphic (.svg)",
             "Export the sewing pattern to a .SVG file"),
        ),
        name="Format",
        description="File format to export the UV layout to",
        default='SVG',
    )

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'MESH' and obj.data.uv_layers

    def invoke(self, context, event):
        self.filepath = self.get_default_file_name(context) + "." + self.file_format.lower()
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def get_default_file_name(self, context):
        return context.active_object.name

    def check(self, context):
        if any(self.filepath.endswith(ext) for ext in (".png", ".eps", ".svg")):
            self.filepath = self.filepath[:-4]

        ext = "." + self.file_format.lower()
        self.filepath = bpy.path.ensure_ext(self.filepath, ext)
        return True

    def execute(self, context):
        obj = context.active_object
        is_editmode = (obj.mode == 'EDIT')
        if is_editmode:
            bpy.ops.object.mode_set(mode='OBJECT', toggle=False)

        filepath = self.filepath
        filepath = bpy.path.ensure_ext(filepath, "." + self.file_format.lower())

        if (self.alignment_markers == 'AUTO'):
            self.auto_detect_markers()

        self.export(filepath)

        if is_editmode:
            bpy.ops.object.mode_set(mode='EDIT', toggle=False)

        return {'FINISHED'}

    def export(self, filepath):
        bpy.ops.object.mode_set(mode='EDIT')
        bpy.ops.mesh.select_mode(type="FACE")

        obj = bpy.context.edit_object
        me = obj.data
        bm = bmesh.from_edit_mesh(me)

        document_scale = 1000.0  # millimeter
        document_scale *= obj["S2S_UVtoWORLDscale"]

        svgstring = ('<svg xmlns="http://www.w3.org/2000/svg"\n viewBox="0 0 '
                     + str(document_scale) + ' ' + str(document_scale) + '"\n')
        svgstring += ('width="' + str(document_scale) + 'mm" height="'
                      + str(document_scale) + 'mm">')
        svgstring += ('\n<defs><style>'
                      '.seam{stroke: #000; stroke-width:1px; fill:white}'
                      ' .sewinguide{stroke-width:1px;}'
                      '</style></defs>')

        uv_layer = bm.loops.layers.uv.active

        # --- Build face groups ---
        face_groups = []
        faces = set(bm.faces[:])
        while faces:
            bpy.ops.mesh.select_all(action='DESELECT')
            face = faces.pop()
            face.select = True
            bpy.ops.mesh.select_linked()
            selected_faces = {f for f in faces if f.select}
            selected_faces.add(face)
            face_groups.append(selected_faces)
            faces -= selected_faces

        print('Loop groups for sewing pattern export: ' + str(len(face_groups)))

        # --- Vertex -> face group index (P0, P1, ...) ---
        vert_to_group_idx = {}
        for gi, fg in enumerate(face_groups):
            for face in fg:
                for v in face.verts:
                    vert_to_group_idx[v] = gi

        # --- Build ordered boundary loop groups per face group ---
        fg_loop_groups = []
        for fg in face_groups:
            bpy.ops.mesh.select_all(action='DESELECT')
            for f in fg:
                f.select = True
            bpy.ops.mesh.region_to_loop()

            boundary_loop = [e for e in bm.edges if e.select]
            relevant_loops = [e.link_loops[0] for e in boundary_loop]

            loop_groups = [[]]
            while len(relevant_loops) > 0:
                temp_group = [relevant_loops[0]]
                vertex_to_match = relevant_loops[0].link_loop_next.vert
                relevant_loops.remove(relevant_loops[0])
                match = True
                while match:
                    match = False
                    for x in range(len(relevant_loops)):
                        if relevant_loops[x].link_loop_next.vert == vertex_to_match:
                            temp_group.append(relevant_loops[x])
                            vertex_to_match = relevant_loops[x].vert
                            relevant_loops.remove(relevant_loops[x])
                            match = True
                            break
                        if relevant_loops[x].vert == vertex_to_match:
                            temp_group.append(relevant_loops[x])
                            vertex_to_match = relevant_loops[x].link_loop_next.vert
                            relevant_loops.remove(relevant_loops[x])
                            match = True
                            break
                loop_groups.append(temp_group)

            fg_loop_groups.append(loop_groups)

        # --- Identify seam segments via wire-edge topology ---
        #
        # A seam segment is a maximal consecutive run of boundary vertices on
        # one face group where each vertex has a wire edge leading to the *same*
        # other face group.  The run breaks when:
        #   - a boundary vertex has no outgoing wire edge (e.g. armhole), or
        #   - the connected piece changes.
        #
        # Two SeamSegment objects that share wire_key are the two sides of the
        # same physical seam and receive the same seam_id.
        #
        # Note: we use e.is_wire alone (not e.seam) because the seam flag on
        # wire edges is unreliable after the bevel/collapse pipeline.

        fg_seam_segments = defaultdict(list)  # fg_idx -> [SeamSegment]

        if self.alignment_markers != 'OFF':
            all_seam_segments = []

            for fg_idx, (fg, loop_groups) in enumerate(
                    zip(face_groups, fg_loop_groups)):
                for lg in loop_groups:
                    if len(lg) == 0:
                        continue

                    cur_loops = []
                    cur_wires = []
                    cur_other = None

                    for l in lg:
                        v = l.vert
                        wire_edge = None
                        other_group = None
                        for e in v.link_edges:
                            if e.is_wire:
                                ov = e.other_vert(v)
                                og = vert_to_group_idx.get(ov)
                                if og is not None and og != fg_idx:
                                    wire_edge = e
                                    other_group = og
                                    break

                        if wire_edge is not None and other_group == cur_other:
                            # Continue current run.
                            cur_loops.append(l)
                            cur_wires.append(wire_edge)
                        else:
                            # Flush the current run (if any).
                            if cur_loops:
                                all_seam_segments.append(SeamSegment(
                                    fg_idx, cur_other,
                                    cur_loops[:], cur_wires[:],
                                ))
                            cur_loops = []
                            cur_wires = []
                            cur_other = None
                            if wire_edge is not None:
                                cur_loops = [l]
                                cur_wires = [wire_edge]
                                cur_other = other_group

                    # Flush the final run for this loop group.
                    if cur_loops:
                        all_seam_segments.append(SeamSegment(
                            fg_idx, cur_other, cur_loops[:], cur_wires[:],
                        ))

            # Deduplicate: both sides of a seam share the same wire edges.
            seam_id_map = {}   # wire_key -> seam_id
            seam_id_counter = 0
            for seg in all_seam_segments:
                if seg.wire_key not in seam_id_map:
                    seam_id_map[seg.wire_key] = seam_id_counter
                    seam_id_counter += 1
                seg.seam_id = seam_id_map[seg.wire_key]

            for seg in all_seam_segments:
                fg_seam_segments[seg.fg_idx].append(seg)

        # --- SVG output ---
        for fg_idx, (fg, loop_groups) in enumerate(
                zip(face_groups, fg_loop_groups)):
            piece_id = "P{}".format(fg_idx)

            svgstring += '\n<g>'
            svgstring += '<path class="seam" d="'

            for lg in loop_groups:
                if len(lg) == 0:
                    continue
                # Close the contour without mutating the stored list.
                closed_lg = lg + [lg[0]]
                svgstring += 'M '
                for l in closed_lg:
                    uv = l[uv_layer].uv.copy()
                    svgstring += str(uv.x * document_scale)
                    svgstring += ','
                    svgstring += str((1 - uv.y) * document_scale)
                    svgstring += ' '

            svgstring += '"/>'

            # Alignment markers: one "veshka" at the start and one at the end
            # of each seam segment.  Both carry the full vtx_start/vtx_end range
            # so the receiving tool knows the extent of the seam.
            if self.alignment_markers != 'OFF':
                for seg in fg_seam_segments[fg_idx]:
                    color = self._seam_color_hex(seg.seam_id)
                    vtx_start = seg.loops[0].vert.index
                    vtx_end = seg.loops[-1].vert.index

                    # Start marker (suffix "s")
                    svgstring += self.add_alignment_marker(
                        seg.loops[0], seg.wire_edges[0],
                        uv_layer, document_scale,
                        "{}_{}s".format(piece_id, seg.seam_id),
                        seg.seam_id, vtx_start, vtx_end, color,
                    )

                    # End marker (suffix "e") — only when the seam has > 1 vertex.
                    if len(seg.loops) > 1:
                        svgstring += self.add_alignment_marker(
                            seg.loops[-1], seg.wire_edges[-1],
                            uv_layer, document_scale,
                            "{}_{}e".format(piece_id, seg.seam_id),
                            seg.seam_id, vtx_start, vtx_end, color,
                        )

            svgstring += '</g>'

        svgstring += '\n</svg>'

        with open(filepath, "w") as file:
            file.write(svgstring)

        bpy.ops.object.mode_set(mode='OBJECT')

    def add_alignment_marker(self, loop, wire, uv_layer, document_scale,
                              marker_id, seam_id, vtx_start, vtx_end, color):
        """Return an SVG <path> string for a single seam alignment marker.

        The marker is a short perpendicular tick at *loop*'s UV position.
        All seam metadata is embedded as custom attributes so downstream tools
        (e.g. Deepnest, label utilities) can read them without parsing geometry.

        Output example::

            <path class="sewinguide" id="P11_10s" seam_id="10"
                  vtx_start="96" vtx_end="19" stroke="#006fb2"
                  d="M 412.3,88.1 409.7,91.4"/>
        """
        wire_dir = mathutils.Vector((0, 0))
        for l in loop.vert.link_edges:
            if len(l.link_loops) > 0 and len(l.link_faces) == 1:
                this_dir = (l.link_loops[0][uv_layer].uv
                            - l.link_loops[0].link_loop_next[uv_layer].uv)
                wire_dir -= this_dir

        wire_dir.normalize()
        wire_dir.xy = wire_dir.yx
        wire_dir *= 0.01

        uv1 = loop[uv_layer].uv.copy()
        uv1.y = 1 - uv1.y

        s = '<path class="sewinguide"'
        s += ' id="{}"'.format(escape(marker_id))
        s += ' seam_id="{}"'.format(seam_id)
        s += ' vtx_start="{}"'.format(vtx_start)
        s += ' vtx_end="{}"'.format(vtx_end)
        s += ' stroke="{}"'.format(color)
        s += ' d="M '
        s += '{},{} '.format((uv1.x + wire_dir.x) * document_scale,
                             (uv1.y + wire_dir.y) * document_scale)
        s += '{},{} '.format((uv1.x - wire_dir.x) * document_scale,
                             (uv1.y - wire_dir.y) * document_scale)
        s += '"/>\n'
        return s

    def _seam_color_hex(self, seam_id):
        """Deterministic per-seam color using the golden-ratio hue sequence."""
        c = mathutils.Color((1, 0, 0))
        c.hsv = (seam_id * 0.618033988749895) % 1.0, 0.9, 0.85
        return "#%.2x%.2x%.2x" % (int(c.r * 255), int(c.g * 255), int(c.b * 255))

    def auto_detect_markers(self):
        bpy.ops.object.mode_set(mode='EDIT')
        bpy.ops.mesh.select_mode(type="EDGE")
        bpy.ops.mesh.select_all(action='SELECT')

        obj = bpy.context.edit_object
        me = obj.data
        bm = bmesh.from_edit_mesh(me)

        bpy.ops.mesh.region_to_loop()

        bpy.ops.mesh.select_mode(type="VERT")

        boundary_vertices = [v for v in bm.verts if v.select]

        for v in boundary_vertices:
            intrest = 0
            for e in v.link_edges:
                if (len(e.link_faces) != 0):
                    intrest += 1
            if intrest == 2:
                for l in v.link_edges:
                    if (len(l.link_faces) == 0):
                        l.seam = True
