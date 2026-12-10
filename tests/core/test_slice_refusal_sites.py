"""Drive every typed SliceRefusal and SliceFailure raise site in print_handy/jobs/slice.py (#1947)."""
import ast
import json
import re
import zipfile
from pathlib import Path

import pytest

from print_handy import settings
from print_handy.core import model_job, slice_failure, source_colors
from print_handy.core.slice_failure import SliceFailure
from print_handy.core.slice_refusal import SliceRefusal
from print_handy.gcode import verify as gcode_verify
from print_handy.jobs import filament as jobs_filament
from print_handy.jobs import slice as jobs_slice
from tests.bound_names import setattr_bound

ROOT = Path(__file__).resolve().parents[2]
CASES = ROOT / "tests" / "corpus" / "cases"
STATE_FIXTURE = ROOT / "tests" / "pipeline" / "fixtures" / "printer_hardware.json"
SLICE_PY = ROOT / "print_handy" / "jobs" / "slice.py"


def _static_prefix(node):
    """Extract static string text from a raise's first argument for AST site matching."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            part.value if isinstance(part, ast.Constant) and isinstance(part.value, str) else "{}"
            for part in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _static_prefix(node.left) + _static_prefix(node.right)
    return ""


def _collect_typed_raise_sites():
    """Return sorted (function_name, exc_class, message_prefix) for every SliceRefusal/SliceFailure in slice.py."""
    tree = ast.parse(SLICE_PY.read_text(encoding="utf-8"))
    sites = []

    class Visitor(ast.NodeVisitor):
        def __init__(self):
            self.fn = ["<module>"]

        def visit_FunctionDef(self, node):
            self.fn.append(node.name)
            self.generic_visit(node)
            self.fn.pop()

        def visit_Raise(self, node):
            if isinstance(node.exc, ast.Call):
                name = ast.unparse(node.exc.func)
                if name in ("SliceRefusal", "SliceFailure"):
                    prefix = _static_prefix(node.exc.args[0])[:64] if node.exc.args else ""
                    sites.append((self.fn[-1], name, prefix))

    Visitor().visit(tree)
    return sorted(sites)


def _base_state():
    return json.loads(STATE_FIXTURE.read_text(encoding="utf-8"))


def _tool_state():
    return {
        "bed_mm": [256, 256],
        "max_print_height_mm": 256,
        "nozzle": {"diameter_mm": 0.4, "type": "hardened_steel"},
        "temps_c": {"nozzle": 220, "bed": 60},
        "spool": {
            "material": "PLA",
            "spoolman_id": 10,
            "name": "white",
            "color": "white",
            "density": 1.24,
            "diameter_mm": 1.75,
        },
        "filament_slots": {
            str(n): {
                "color": c,
                "material": "PLA",
                "spoolman_id": 9 + n,
                "hex": h,
                "physical_color_verified": True,
            }
            for n, (c, h) in enumerate(
                [("white", "FFFFFF"), ("black", "000000"), ("red", "FF0000"), ("blue", "0000FF")],
                start=1,
            )
        },
    }


def _mesh_xml(vertices):
    verts = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in vertices)
    return (
        '<model unit="millimeter"><resources><object id="1"><mesh>'
        f"<vertices>{verts}</vertices>"
        '<triangles><triangle v1="0" v2="1" v3="2"/><triangle v1="0" v2="2" v3="1"/></triangles>'
        "</mesh></object></resources></model>"
    )


def _write_two_slot_3mf(path):
    part_a = _mesh_xml([(0, 0, 0), (20, 0, 0), (0, 20, 10)])
    part_b = _mesh_xml([(0, 0, 0), (20, 0, 0), (0, 20, 10)])
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("3D/Objects/object_1.model", part_a)
        zf.writestr("3D/Objects/object_2.model", part_b)
        zf.writestr(
            "3D/3dmodel.model",
            '<model xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" unit="millimeter">'
            "<resources>"
            '<object id="1" name="Left"><components><component p:path="/3D/Objects/object_1.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>'
            '<object id="2" name="Right"><components><component p:path="/3D/Objects/object_2.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>'
            "</resources><build>"
            '<item objectid="1" transform="1 0 0 0 1 0 0 0 1 20 20 0"/>'
            '<item objectid="2" transform="1 0 0 0 1 0 0 0 1 60 20 0"/>'
            "</build></model>",
        )
        zf.writestr(
            "Metadata/model_settings.config",
            "<config>"
            '<object id="1"><metadata key="name" value="Left"/><metadata key="extruder" value="1"/><part id="1"><metadata key="name" value="Left"/><metadata key="extruder" value="1"/></part></object>'
            '<object id="2"><metadata key="name" value="Right"/><metadata key="extruder" value="2"/><part id="1"><metadata key="name" value="Right"/><metadata key="extruder" value="2"/></part></object>'
            '<plate><metadata key="plater_id" value="1"/><model_instance><metadata key="object_id" value="1"/></model_instance><model_instance><metadata key="object_id" value="2"/></model_instance></plate>'
            "</config>",
        )
        zf.writestr(
            "Metadata/project_settings.config",
            json.dumps({"filament_colour": ["#FFFFFF", "#067749"], "filament_type": ["PLA", "PLA"]}),
        )
        zf.writestr(
            "3D/_rels/3dmodel.model.rels",
            '<Relationships>'
            '<Relationship Target="/3D/Objects/object_1.model" Id="rel-1"/>'
            '<Relationship Target="/3D/Objects/object_2.model" Id="rel-2"/>'
            "</Relationships>",
        )


def _write_painted_two_plate_3mf(path):
    painted = (
        '<model unit="millimeter"><resources><object id="1"><mesh>'
        '<vertices><vertex x="0" y="0" z="0"/><vertex x="40" y="0" z="0"/><vertex x="0" y="20" z="10"/></vertices>'
        '<triangles><triangle v1="0" v2="1" v3="2" paint_color="8"/><triangle v1="0" v2="2" v3="1"/></triangles>'
        "</mesh></object></resources></model>"
    )
    plain = _mesh_xml([(0, 0, 0), (30, 0, 0), (0, 20, 5)])
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("3D/Objects/object_1.model", plain)
        zf.writestr("3D/Objects/object_2.model", painted)
        zf.writestr(
            "3D/3dmodel.model",
            '<model xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" unit="millimeter">'
            "<resources>"
            '<object id="1" name="Plain"><components><component p:path="/3D/Objects/object_1.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>'
            '<object id="2" name="Painted"><components><component p:path="/3D/Objects/object_2.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>'
            "</resources><build>"
            '<item objectid="1" transform="1 0 0 0 1 0 0 0 1 20 30 0"/>'
            '<item objectid="2" transform="1 0 0 0 1 0 0 0 1 90 30 0"/>'
            "</build></model>",
        )
        zf.writestr(
            "Metadata/model_settings.config",
            "<config>"
            '<object id="1"><metadata key="name" value="Plain"/><metadata key="extruder" value="1"/><part id="1"><metadata key="name" value="Plain"/><metadata key="extruder" value="1"/></part></object>'
            '<object id="2"><metadata key="name" value="Painted"/><metadata key="extruder" value="1"/><part id="1"><metadata key="name" value="Painted"/><metadata key="extruder" value="1"/></part></object>'
            '<plate><metadata key="plater_id" value="1"/><model_instance><metadata key="object_id" value="1"/></model_instance></plate>'
            '<plate><metadata key="plater_id" value="2"/><model_instance><metadata key="object_id" value="2"/></model_instance></plate>'
            "</config>",
        )
        zf.writestr(
            "Metadata/project_settings.config",
            json.dumps({"filament_colour": ["#AAAAAA", "#161616"], "filament_type": ["PLA", "PLA"]}),
        )
        zf.writestr("Metadata/plate_1.png", b"png")
        zf.writestr("Metadata/plate_2.png", b"png")
        zf.writestr(
            "3D/_rels/3dmodel.model.rels",
            '<Relationships>'
            '<Relationship Target="/3D/Objects/object_1.model" Id="rel-1"/>'
            '<Relationship Target="/3D/Objects/object_2.model" Id="rel-2"/>'
            "</Relationships>",
        )


def _write_ascii_stl(path, size_xyz):
    sx, sy, sz = size_xyz
    path.write_text(
        f"solid box\n"
        f"  facet normal 0 0 1\n    outer loop\n"
        f"      vertex 0 0 0\n      vertex {sx} 0 0\n      vertex 0 {sy} {sz}\n"
        f"    endloop\n  endfacet\n"
        f"endsolid box\n",
        encoding="utf-8",
    )


def _per_part_decisions(src, state, slot_map):
    manifest = source_colors.inventory(src)
    choices = {}
    for row in source_colors.canonical_prompts(manifest):
        ext = row.get("source_extruder") or int(row["key"].split(":")[1])
        slot = slot_map.get(ext, 1)
        sel = jobs_filament.resolve_filament_selection(state, dict(state["filament_slots"][str(slot)], slot=slot))
        choices[row["key"]] = sel
    return manifest, {
        "schema": "part_slots_v1",
        "mode": "per_part",
        "source_sha256": manifest["source_sha256"],
        "choices": choices,
    }


def _single_color_job(tmp_path, src, state, **extra):
    sel = jobs_filament.resolve_filament_selection(state, dict(state["filament_slots"]["1"], slot=1))
    job = {
        "model_id": "site-test",
        "downloaded_file": str(src),
        "audit": {"plates": 1, "size_x": "30", "size_y": "30", "size_z": "20"},
        "filament_selection": sel,
        **extra,
    }
    jp = tmp_path / "JOB.json"
    jp.write_text(json.dumps(job), encoding="utf-8")
    return jp


def _fake_orca_factory(job_path, *, mutate=False, state=None):
    def fake_slice(src, folder, st, brim=None, first_layer=False, color_decisions=None, **kwargs):
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        out = folder / "plate_1.gcode"
        out.write_text(
            "; estimated printing time (normal mode) = 10m 0s\n"
            "; filament_colour = #FFFFFF\n"
            "; nozzle_diameter = 0.4\n"
            "M190 S60\nM104 S210 T0\n"
            "START_PRINT BED_TEMP=60 EXTRUDER_TEMP=210\n"
            "G1 X10 Y10 Z0.2 E1\nEND_PRINT\n",
            encoding="utf-8",
        )
        if mutate:
            current = json.loads(Path(job_path).read_text(encoding="utf-8"))
            current["scale"] = 0.77
            Path(job_path).write_text(json.dumps(current), encoding="utf-8")
        try:
            parts = source_colors.inventory(src)["parts"]
            if kwargs.get("object_ids"):
                wanted = {str(oid) for oid in kwargs["object_ids"]}
                parts = [p for p in parts if str(p["object_id"]) in wanted]
            geom = {"parts": [{"part_key": p["key"]} for p in parts]}
        except Exception:
            geom = {"parts": []}
        mapping = kwargs.get("object_ids") and {"1": 3} or {"0": 1, "1": 2}
        if color_decisions and isinstance(color_decisions, dict) and "choices" in color_decisions:
            slots = [c.get("slot", 1) for c in color_decisions["choices"].values() if isinstance(c, dict)]
            if slots:
                mapping = {str(i): s for i, s in enumerate(slots)}
        return out, {"tool_mapping": mapping, "geometry": geom}, []

    return fake_slice


def _copy_3mf_with_settings(src, dst, settings_xml, *, extra_files=()):
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w") as zout:
        for name in zin.namelist():
            if name == "Metadata/model_settings.config":
                continue
            zout.writestr(name, zin.read(name))
        zout.writestr("Metadata/model_settings.config", settings_xml)
        for name, data in extra_files:
            zout.writestr(name, data)


# ---- Site builders returning (callable_invoke, assert_exc) ----

def _setup_non_geometry(tmp_path, monkeypatch):
    src = tmp_path / "notes.txt"
    src.write_text("not geometry", encoding="utf-8")
    st = _base_state()
    jp = _single_color_job(tmp_path, src, st)
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    return lambda: jobs_slice._slice_job(jp)


def _setup_unsupported_saved_split(tmp_path, monkeypatch):
    from tests.pipeline.test_generic_runtime import slice_job_rig

    jp, _ = slice_job_rig(monkeypatch, tmp_path, "snapmaker.u1")
    saved = json.loads(jp.read_text())
    saved["full_size_split_plan"] = {"plates": [["build:0"], ["build:1"]]}
    jp.write_text(json.dumps(saved))
    return lambda: jobs_slice._slice_job(jp)


def _setup_full_size_split_missing_hardware(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from print_handy.core import printer_geometry

    src = tmp_path / "model.3mf"
    src.write_bytes((CASES / "split-plan" / "model.3mf").read_bytes())
    manifest = source_colors.inventory(src)
    keys = [part["key"] for part in manifest["parts"]]
    job = {"full_size_split_plan": {"plates": [[key] for key in keys]}}
    decisions = {"mode": "single_color"}
    monkeypatch.setattr(jobs_slice, "_job_printer_id", lambda _job: "test-u1")
    monkeypatch.setattr(jobs_slice, "_job_adapter", lambda _job: SimpleNamespace(key="snapmaker.u1", multi_tool=True))
    monkeypatch.setattr(jobs_slice, "_resolved_printer_geometry", lambda *_: {
        "bed_mm": [256, 256, 256], "single_copy_edge_mm": 256,
    })
    monkeypatch.setattr(jobs_slice, "_per_part_view", lambda *_: {})
    monkeypatch.setattr(jobs_slice, "_part_slots", lambda *_: {key: 1 for key in keys})
    monkeypatch.setattr(printer_geometry, "verify_split_plan_binding", lambda *a, **k: None)
    return lambda: jobs_slice._slice_full_size_split(job, tmp_path / "JOB.json", src, manifest, decisions, {})


def _setup_wrong_recipe(tmp_path, monkeypatch):
    src = tmp_path / "model.3mf"
    src.write_bytes((CASES / "single-part" / "model.3mf").read_bytes())
    st = _base_state()
    jp = _single_color_job(tmp_path, src, st)
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    return lambda: jobs_slice._slice_job(jp, recipe_sha256="0" * 64)


def _setup_no_plater_id(tmp_path, monkeypatch):
    src = tmp_path / "no_plater_id.3mf"
    _copy_3mf_with_settings(
        CASES / "single-part" / "model.3mf",
        src,
        '<config><plate><metadata key="plater_id"/></plate></config>',
    )
    st = _base_state()
    jp = _single_color_job(tmp_path, src, st)
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    return lambda: jobs_slice._slice_job(jp)


def _setup_malformed_plate_settings(tmp_path, monkeypatch):
    src = tmp_path / "bad_xml.3mf"
    _copy_3mf_with_settings(
        CASES / "single-part" / "model.3mf",
        src,
        "<config><plate><broken",
    )
    st = _base_state()
    jp = _single_color_job(tmp_path, src, st)
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    return lambda: jobs_slice._slice_job(jp)


def _setup_multiplate_no_thumbnails(tmp_path, monkeypatch):
    src = tmp_path / "multi_nothumb.3mf"
    with zipfile.ZipFile(CASES / "multiplate-select" / "model.3mf") as zin, zipfile.ZipFile(src, "w") as zout:
        for name in zin.namelist():
            if name.startswith("Metadata/plate_"):
                continue
            zout.writestr(name, zin.read(name))
    st = _base_state()
    jp = _single_color_job(tmp_path, src, st)
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    monkeypatch.setattr(source_colors, "inventory", lambda _p: (_ for _ in ()).throw(RuntimeError("bad inventory")))
    return lambda: jobs_slice._slice_job(jp)


def _setup_multiplate_inventory_refused(tmp_path, monkeypatch):
    src = tmp_path / "multi_bad_inv.3mf"
    with zipfile.ZipFile(CASES / "multiplate-select" / "model.3mf") as zin, zipfile.ZipFile(src, "w") as zout:
        for name in zin.namelist():
            zout.writestr(name, zin.read(name))
        if "Metadata/plate_1.png" not in zin.namelist():
            zout.writestr("Metadata/plate_1.png", b"png")
        if "Metadata/plate_2.png" not in zin.namelist():
            zout.writestr("Metadata/plate_2.png", b"png")
    st = _base_state()
    jp = _single_color_job(tmp_path, src, st, audit={"plates": 2, "build_items": 2})
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    monkeypatch.setattr(source_colors, "inventory", lambda _p: (_ for _ in ()).throw(RuntimeError("unassigned parts")))
    return lambda: jobs_slice._slice_job(jp)


def _setup_requires_choices_slice_job(tmp_path, monkeypatch):
    src = tmp_path / "two_slot.3mf"
    _write_two_slot_3mf(src)
    st = _base_state()
    jp = _single_color_job(tmp_path, src, st)
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    # _slice_job:2607-2608 is a defense-in-depth guard behind #1189's filament_fallbacks;
    # stub filament_fallbacks so the real raise site in _slice_job is driven directly.
    monkeypatch.setattr(jobs_slice, "filament_fallbacks", lambda *a, **k: (None, []))
    return lambda: jobs_slice._slice_job(jp)


def _setup_slice_multi_plate_requires_choices(tmp_path, monkeypatch):
    src = tmp_path / "two_slot.3mf"
    _write_two_slot_3mf(src)
    st = _base_state()
    manifest = source_colors.inventory(src)
    jp = _single_color_job(tmp_path, src, st)
    job = json.loads(jp.read_text(encoding="utf-8"))
    return lambda: jobs_slice.slice_multi_plate(job, jp, src, manifest, None, st, None)


def _setup_slice_multi_plate_unknown_selected_plate(tmp_path, monkeypatch):
    src = tmp_path / "two_slot.3mf"
    _write_two_slot_3mf(src)
    st = _base_state()
    manifest = source_colors.inventory(src)
    jp = _single_color_job(tmp_path, src, st)
    job = json.loads(jp.read_text(encoding="utf-8"))
    job["selected_plates"] = ["99"]
    decisions = {"schema": "part_slots_v1", "mode": "per_part", "source_sha256": manifest["source_sha256"], "choices": {}}
    return lambda: jobs_slice.slice_multi_plate(job, jp, src, manifest, decisions, st, None)


def _setup_slice_multi_plate_shared_object_across_plates(tmp_path, monkeypatch):
    src = tmp_path / "two_slot.3mf"
    _write_two_slot_3mf(src)
    st = _base_state()
    manifest = source_colors.inventory(src)
    all_oids = sorted({int(p["object_id"]) for p in manifest["parts"]})
    monkeypatch.setattr(
        jobs_slice,
        "plate_manifest",
        lambda *_a, **_k: {
            "plates": [
                {"id": 1, "name": "Plate 1", "status": "planned", "object_ids": all_oids},
                {"id": 2, "name": "Plate 2", "status": "planned", "object_ids": [all_oids[0]]},
            ]
        },
    )
    jp = _single_color_job(tmp_path, src, st)
    job = json.loads(jp.read_text(encoding="utf-8"))
    job["selected_plates"] = ["1"]
    decisions = {"schema": "part_slots_v1", "mode": "per_part", "source_sha256": manifest["source_sha256"], "choices": {}}
    return lambda: jobs_slice.slice_multi_plate(job, jp, src, manifest, decisions, st, None)


def _setup_multiplate_multi_tool_implicit_split(tmp_path, monkeypatch):
    cfg = settings.load(local=False, environ={"PRINT_HANDY__PRINTER__MODEL": "flashforge.creator5"})
    monkeypatch.setattr(settings, "current", lambda: cfg)
    src = tmp_path / "multi_split.3mf"
    src.write_bytes((CASES / "multiplate-select" / "model.3mf").read_bytes())
    st = _tool_state()
    _, decisions = _per_part_decisions(src, st, {1: 1, 2: 2})
    jp = _single_color_job(
        tmp_path,
        src,
        st,
        printer_model="flashforge.creator5",
        audit={"plates": 2, "size_x": "150", "size_y": "150", "size_z": "10"},
        color_decisions=decisions,
    )
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    return lambda: jobs_slice._slice_job(jp)


def _setup_single_color_toolhead_transform(tmp_path, monkeypatch):
    cfg = settings.load(local=False, environ={"PRINT_HANDY__PRINTER__MODEL": "flashforge.creator5"})
    monkeypatch.setattr(settings, "current", lambda: cfg)
    src = tmp_path / "single.3mf"
    src.write_bytes((CASES / "single-part" / "model.3mf").read_bytes())
    st = _tool_state()
    manifest = source_colors.inventory(src)
    sel = jobs_filament.resolve_filament_selection(st, dict(st["filament_slots"]["2"], slot=2))
    jp = _single_color_job(
        tmp_path,
        src,
        st,
        printer_model="flashforge.creator5",
        copies=2,
        color_decisions={
            "schema": "part_slots_v1",
            "mode": "single_color",
            "source_sha256": manifest["source_sha256"],
            "selection": sel,
        },
    )
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    return lambda: jobs_slice._slice_job(jp)


def _setup_single_color_toolhead_implicit_split(tmp_path, monkeypatch):
    cfg = settings.load(local=False, environ={"PRINT_HANDY__PRINTER__MODEL": "flashforge.creator5"})
    monkeypatch.setattr(settings, "current", lambda: cfg)
    src = tmp_path / "split_oneplate.3mf"
    src.write_bytes((CASES / "split-plan" / "model.3mf").read_bytes())
    st = _tool_state()
    manifest = source_colors.inventory(src)
    sel = jobs_filament.resolve_filament_selection(st, dict(st["filament_slots"]["2"], slot=2))
    jp = _single_color_job(
        tmp_path,
        src,
        st,
        printer_model="flashforge.creator5",
        audit={"plates": 1, "size_x": "310", "size_y": "150", "size_z": "10"},
        color_decisions={
            "schema": "part_slots_v1",
            "mode": "single_color",
            "source_sha256": manifest["source_sha256"],
            "selection": sel,
        },
    )
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    return lambda: jobs_slice._slice_job(jp)


def _setup_per_part_multi_tool_implicit_split(tmp_path, monkeypatch):
    cfg = settings.load(local=False, environ={"PRINT_HANDY__PRINTER__MODEL": "flashforge.creator5"})
    monkeypatch.setattr(settings, "current", lambda: cfg)
    src = tmp_path / "split_per_part.3mf"
    src.write_bytes((CASES / "split-plan" / "model.3mf").read_bytes())
    st = _tool_state()
    _, decisions = _per_part_decisions(src, st, {1: 1, 2: 2})
    jp = _single_color_job(
        tmp_path,
        src,
        st,
        printer_model="flashforge.creator5",
        audit={"plates": 1, "size_x": "310", "size_y": "150", "size_z": "10"},
        color_decisions=decisions,
    )
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    return lambda: jobs_slice._slice_job(jp)


def _setup_per_part_no_groups(tmp_path, monkeypatch):
    src = tmp_path / "part.stl"
    _write_ascii_stl(src, (20, 20, 10))
    st = _base_state()
    sha = jobs_slice.file_sha256(src)
    jp = _single_color_job(
        tmp_path,
        src,
        st,
        color_decisions={"schema": "part_slots_v1", "mode": "per_part", "source_sha256": sha, "choices": {}},
    )
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    monkeypatch.setattr(jobs_slice, "single_color_groups", lambda job, manifest: [])
    return lambda: jobs_slice._slice_job(jp)


def _setup_per_part_stl_slot_unverified(tmp_path, monkeypatch):
    src = tmp_path / "part.stl"
    _write_ascii_stl(src, (20, 20, 10))
    st = _base_state()
    sha = jobs_slice.file_sha256(src)
    jp = _single_color_job(
        tmp_path,
        src,
        st,
        color_decisions={"schema": "part_slots_v1", "mode": "per_part", "source_sha256": sha, "choices": {}},
    )
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    monkeypatch.setattr(jobs_slice, "single_color_groups", lambda job, manifest: [{"slot": 2, "part_keys": ["1:1"]}])
    monkeypatch.setattr("print_handy.core.color_geometry.export_single_color_plate", lambda *a, **k: {"ok": True})
    monkeypatch.setattr("print_handy.core.orca_adapter.slice_model", _fake_orca_factory(jp, mutate=False))
    # Remove slot 2 material right after selection resolution so the per-part slot material check fires.
    st["filament_slots"]["2"].pop("material", None)
    return lambda: jobs_slice._slice_job(jp)


def _setup_per_part_stl_recipe_changed(tmp_path, monkeypatch):
    src = tmp_path / "part.stl"
    _write_ascii_stl(src, (20, 20, 10))
    st = _base_state()
    sha = jobs_slice.file_sha256(src)
    jp = _single_color_job(
        tmp_path,
        src,
        st,
        color_decisions={"schema": "part_slots_v1", "mode": "per_part", "source_sha256": sha, "choices": {}},
    )
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    monkeypatch.setattr(jobs_slice, "single_color_groups", lambda job, manifest: [{"slot": 1, "part_keys": ["1:1"]}])
    monkeypatch.setattr("print_handy.core.color_geometry.export_single_color_plate", lambda *a, **k: {"ok": True})
    monkeypatch.setattr("print_handy.core.orca_adapter.slice_model", _fake_orca_factory(jp, mutate=True))
    setattr_bound(monkeypatch, gcode_verify, "verify_gcode_offline", lambda *a, **k: {"ok": True})
    return lambda: jobs_slice._slice_job(jp)


def _setup_scale_zero(tmp_path, monkeypatch):
    src = tmp_path / "part.stl"
    _write_ascii_stl(src, (20, 20, 10))
    st = _base_state()
    jp = _single_color_job(tmp_path, src, st, scale=0.0)
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    return lambda: jobs_slice._slice_job(jp)


def _setup_stl_unclear_units(tmp_path, monkeypatch):
    src = tmp_path / "tiny.stl"
    _write_ascii_stl(src, (4, 4, 4))
    st = _base_state()
    jp = _single_color_job(tmp_path, src, st, audit={"plates": 1, "size_x": "4", "size_y": "4", "size_z": "4"})
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    return lambda: jobs_slice._slice_job(jp)


def _setup_stl_invalid_unit_decision(tmp_path, monkeypatch):
    src = tmp_path / "tiny.stl"
    _write_ascii_stl(src, (4, 4, 4))
    st = _base_state()
    sha = jobs_slice.file_sha256(src)
    jp = _single_color_job(
        tmp_path,
        src,
        st,
        audit={"plates": 1, "size_x": "4", "size_y": "4", "size_z": "4"},
        unit_decision={"source_sha256": sha, "units": "meters"},
    )
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    return lambda: jobs_slice._slice_job(jp)


def _setup_stl_inches_exceed_bed(tmp_path, monkeypatch):
    src = tmp_path / "nine.stl"
    _write_ascii_stl(src, (9, 9, 9))
    st = _base_state()
    sha = jobs_slice.file_sha256(src)
    jp = _single_color_job(
        tmp_path,
        src,
        st,
        audit={"plates": 1, "size_x": "9", "size_y": "9", "size_z": "9"},
        unit_decision={"source_sha256": sha, "units": "inch"},
    )
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    return lambda: jobs_slice._slice_job(jp)


def _setup_export_geometry_missing(tmp_path, monkeypatch):
    return lambda: jobs_slice._export_geometry({'bed_mm': [220, 220]})


def _setup_outside_bed(tmp_path, monkeypatch):
    src = tmp_path / "huge.stl"
    _write_ascii_stl(src, (260, 260, 20))
    st = _base_state()
    jp = _single_color_job(tmp_path, src, st, audit={"plates": 1, "size_x": "260", "size_y": "260", "size_z": "20"})
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    return lambda: jobs_slice._slice_job(jp)


def _setup_single_color_recipe_changed(tmp_path, monkeypatch):
    src = tmp_path / "box.stl"
    _write_ascii_stl(src, (30, 30, 20))
    st = _base_state()
    jp = _single_color_job(tmp_path, src, st)
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    monkeypatch.setattr("print_handy.core.orca_adapter.slice_model", _fake_orca_factory(jp, mutate=True))
    setattr_bound(monkeypatch, gcode_verify, "verify_gcode_offline", lambda *a, **k: {"ok": True})
    setattr_bound(monkeypatch, gcode_verify, "verify_gcode", lambda *a, **k: None)
    return lambda: jobs_slice._slice_job(jp)


def _setup_fitted_assembly_recipe_changed(tmp_path, monkeypatch):
    src = tmp_path / "two_slot.3mf"
    _write_two_slot_3mf(src)
    st = _base_state()
    _, decisions = _per_part_decisions(src, st, {1: 1, 2: 4})
    jp = _single_color_job(
        tmp_path,
        src,
        st,
        scale=0.95,
        color_decisions=decisions,
    )
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    monkeypatch.setattr("print_handy.core.orca_adapter.slice_model", _fake_orca_factory(jp, mutate=True))
    monkeypatch.setattr(gcode_verify, "verify_gcode_offline", lambda *a, **k: {"ok": True})
    return lambda: jobs_slice._slice_job(jp)


def _setup_painted_plates_recipe_changed(tmp_path, monkeypatch):
    src = tmp_path / "painted.3mf"
    _write_painted_two_plate_3mf(src)
    st = _base_state()
    manifest = source_colors.inventory(src)
    decisions = {
        "schema": "part_slots_v1",
        "mode": "per_part",
        "source_sha256": manifest["source_sha256"],
        "choices": {
            "filament:1": jobs_filament.resolve_filament_selection(state := st, dict(state["filament_slots"]["3"], slot=3)),
            "filament:2": jobs_filament.resolve_filament_selection(state, dict(state["filament_slots"]["2"], slot=2)),
        },
    }
    jp = _single_color_job(tmp_path, src, st, audit={"plates": 2}, plate_mode="separate", color_decisions=decisions)
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    monkeypatch.setattr("print_handy.core.orca_adapter.slice_model", _fake_orca_factory(jp, mutate=True))
    monkeypatch.setattr(gcode_verify, "verify_gcode_offline", lambda *a, **k: {"ok": True})
    return lambda: jobs_slice._slice_job(jp)


def _setup_merged_recipe_changed(tmp_path, monkeypatch):
    src = tmp_path / "two_slot.3mf"
    _write_two_slot_3mf(src)
    st = _base_state()
    _, decisions = _per_part_decisions(src, st, {1: 1, 2: 4})
    jp = _single_color_job(tmp_path, src, st, plate_mode="merge", color_decisions=decisions)
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    monkeypatch.setattr("print_handy.core.orca_adapter.slice_model", _fake_orca_factory(jp, mutate=True))
    monkeypatch.setattr(gcode_verify, "verify_gcode_offline", lambda *a, **k: {"ok": True})
    return lambda: jobs_slice._slice_job(jp)


def _setup_merged_multi_tool_recipe_changed(tmp_path, monkeypatch):
    cfg = settings.load(local=False, environ={"PRINT_HANDY__PRINTER__MODEL": "flashforge.creator5"})
    monkeypatch.setattr(settings, "current", lambda: cfg)
    src = tmp_path / "two_slot.3mf"
    _write_two_slot_3mf(src)
    st = _tool_state()
    _, decisions = _per_part_decisions(src, st, {1: 1, 2: 2})
    jp = _single_color_job(
        tmp_path,
        src,
        st,
        printer_model="flashforge.creator5",
        plate_mode="merge",
        color_decisions=decisions,
    )
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    monkeypatch.setattr("print_handy.core.orca_adapter.slice_model", _fake_orca_factory(jp, mutate=True))
    setattr_bound(monkeypatch, gcode_verify, "verify_gcode_offline", lambda *a, **k: {"ok": True})
    setattr_bound(monkeypatch, gcode_verify, "verify_gcode", lambda *a, **k: None)
    return lambda: jobs_slice._slice_job(jp)


def _setup_per_plate_slot_unverified(tmp_path, monkeypatch):
    src = tmp_path / "multi.3mf"
    src.write_bytes((CASES / "multiplate-select" / "model.3mf").read_bytes())
    st = _base_state()
    _, decisions = _per_part_decisions(src, st, {1: 2, 2: 2})
    st["filament_slots"]["2"].pop("material", None)
    jp = _single_color_job(tmp_path, src, st, audit={"plates": 2}, plate_mode="separate", color_decisions=decisions)
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    monkeypatch.setattr("print_handy.core.orca_adapter.slice_model", _fake_orca_factory(jp, mutate=False))
    setattr_bound(monkeypatch, gcode_verify, "verify_gcode_offline", lambda *a, **k: {"ok": True})
    return lambda: jobs_slice._slice_job(jp)


def _setup_per_plate_recipe_changed(tmp_path, monkeypatch):
    src = tmp_path / "multi.3mf"
    src.write_bytes((CASES / "multiplate-select" / "model.3mf").read_bytes())
    st = _base_state()
    _, decisions = _per_part_decisions(src, st, {1: 1, 2: 4})
    jp = _single_color_job(tmp_path, src, st, audit={"plates": 2}, plate_mode="separate", color_decisions=decisions)
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: st)
    monkeypatch.setattr("print_handy.core.orca_adapter.slice_model", _fake_orca_factory(jp, mutate=True))
    monkeypatch.setattr(gcode_verify, "verify_gcode_offline", lambda *a, **k: {"ok": True})
    return lambda: jobs_slice._slice_job(jp)


# Each tuple maps 1-to-1 to a raise site in print_handy/jobs/slice.py:
# (fn_name, exc_name, prefix, expected_kind, expected_signature, plain_substr, retryable, builder, wrapped_in_runtime_error)
SITE_CASES = [
    ("_export_geometry", "SliceRefusal", "the job printer geometry (X/Y/Z, edge clearance, exclusions) was",
     None, None, "build volume", False, _setup_export_geometry_missing, False),
    ("_slice_full_size_split", "SliceRefusal", "printer {} hardware record is missing {}",
     None, None, "no recorded nozzle diameter and active spool", False, _setup_full_size_split_missing_hardware, False),
    ("slice_multi_plate", "SliceRefusal", "part/color choices required; run color-plan and color-select bef",
     None, None, "needs color or part choices", False, _setup_slice_multi_plate_requires_choices, False),
    ("slice_multi_plate", "SliceRefusal", "selected plate(s) {} not found in 3MF; no slicing attempted",
     None, None, "requested plate was not found", False, _setup_slice_multi_plate_unknown_selected_plate, False),
    ("slice_multi_plate", "SliceRefusal", 'selected plate(s) {} share object(s) {} with unselected plates; ',
     None, None, "shares a model object", False, _setup_slice_multi_plate_shared_object_across_plates, False),
    ("_slice_fitted_assembly", "SliceFailure", "source, decisions or slice recipe changed during slicing; artifa",
     "recipe", None, "saved job or printer settings changed", False, _setup_fitted_assembly_recipe_changed, False),
    ("_slice_painted_plates", "SliceFailure", "source, decisions or slice recipe changed during slicing; artifa",
     "recipe", None, "saved job or printer settings changed", False, _setup_painted_plates_recipe_changed, False),
    ("_slice_merged", "SliceFailure", "source, decisions or slice recipe changed during slicing; artifa",
     "recipe", None, "saved job or printer settings changed", False, _setup_merged_recipe_changed, False),
    ("_slice_merged_multi_tool", "SliceFailure", "source, decisions or slice recipe changed during slicing; artifa",
     "recipe", None, "saved job or printer settings changed", False, _setup_merged_multi_tool_recipe_changed, False),
    ("_slice_per_plate", "SliceRefusal", "derived plate physical IFS slot {} has no verified material",
     None, None, "spool material for slot 2 is not set", False, _setup_per_plate_slot_unverified, True),
    ("_slice_per_plate", "SliceFailure", "source, decisions or slice recipe changed during slicing; artifa",
     "recipe", None, "saved job or printer settings changed", False, _setup_per_plate_recipe_changed, False),
    ("_slice_job", "SliceRefusal", "{} does not support the saved full-size split plan; no slicing a",
     None, None, "split", False, _setup_unsupported_saved_split, False),
    ("_slice_job", "SliceRefusal", "only STL/3MF can be sliced; selected source is not geometry",
     None, None, "not a model Print Handy can slice", False, _setup_non_geometry, False),
    ("_slice_job", "SliceFailure", "slice request is for another slice recipe; the job changed after",
     "recipe", None, "saved job or printer settings changed", False, _setup_wrong_recipe, False),
    ("_slice_job", "SliceRefusal", "3MF plate assignment has no plater_id value",
     None, None, "no valid plate assignment", False, _setup_no_plater_id, False),
    ("_slice_job", "SliceRefusal", "unable to inspect 3MF plate assignments: {}",
     None, None, "invalid or unreadable plate assignments", False, _setup_malformed_plate_settings, False),
    ("_slice_job", "SliceRefusal", "multi-plate 3MF source has no plate thumbnails; no slicing attem",
     None, None, "missing its plate thumbnails", False, _setup_multiplate_no_thumbnails, False),
    ("_slice_job", "SliceRefusal", "multi-plate 3MF cannot be merged or split: {}; no slicing attemp",
     None, None, "could not be assigned to plates", False, _setup_multiplate_inventory_refused, False),
    ("_slice_job", "SliceRefusal", "part/color choices required; run color-plan and color-select bef",
     None, None, "needs color or part choices", False, _setup_requires_choices_slice_job, False),
    ("_slice_job", "SliceRefusal", "{} prints a multi-color job as one merged plate; this source doe",
     None, None, "cannot be merged onto one bed", False, _setup_multiplate_multi_tool_implicit_split, False),
    ("_slice_job", "SliceRefusal", "{} slices a single-color toolhead job as one merged plate at aut",
     None, None, "authored size", False, _setup_single_color_toolhead_transform, False),
    ("_slice_job", "SliceRefusal", "{} prints a single-color toolhead job as one merged plate; this ",
     None, None, "cannot be merged onto one bed", False, _setup_single_color_toolhead_implicit_split, False),
    ("_slice_job", "SliceRefusal", "{} prints a multi-color job as one merged plate; this source doe",
     None, None, "cannot be merged onto one bed", False, _setup_per_part_multi_tool_implicit_split, False),
    ("_slice_job", "SliceRefusal", "per-part decision did not resolve any single-color plate",
     None, None, "did not resolve to any printable plate", False, _setup_per_part_no_groups, False),
    ("_slice_job", "SliceRefusal", "derived plate physical IFS slot {} has no verified material",
     None, None, "has no verified material", False, _setup_per_part_stl_slot_unverified, False),
    ("_slice_job", "SliceFailure", "source, decisions or slice recipe changed during slicing; artifa",
     "recipe", None, "saved job or printer settings changed", False, _setup_per_part_stl_recipe_changed, False),
    ("_slice_job", "SliceRefusal", "scale must be greater than 0",
     None, None, "larger than 0%", False, _setup_scale_zero, False),
    ("_slice_job", "SliceFailure", "model measures {} mm and STL files do not record units; confirm ",
     "layout", "unclear_units", "measurement units are missing or unclear", False, _setup_stl_unclear_units, False),
    ("_slice_job", "SliceFailure", "recorded unit confirmation must be mm or inch; confirm the units",
     "layout", "unclear_units", "measurement units are missing or unclear", False, _setup_stl_invalid_unit_decision, False),
    ("_slice_job", "SliceFailure", "model measures {} mm and treating it as inches would be {} mm, w",
     "layout", "outside_bed", "does not fit inside the printer's build volume", False, _setup_stl_inches_exceed_bed, False),
    ("_slice_job", "SliceFailure", "model {}x{}x{} mm exceeds printer volume",
     "layout", "outside_bed", "does not fit inside the printer's build volume", False, _setup_outside_bed, False),
    ("_slice_job", "SliceFailure", "source, decisions or slice recipe changed during slicing; artifa",
     "recipe", None, "saved job or printer settings changed", False, _setup_single_color_recipe_changed, False),
]


def test_every_typed_slice_raise_in_slice_py_has_a_fixture_case():
    """Guard against new typed SliceRefusal/SliceFailure raises added without a fixture case."""
    actual = _collect_typed_raise_sites()
    expected = sorted((fn, exc, prefix) for fn, exc, prefix, *_ in SITE_CASES)
    assert actual == expected


@pytest.mark.parametrize(
    "fn_name,exc_name,prefix,expected_kind,expected_sig,plain_substr,retryable,builder,wrapped",
    SITE_CASES,
    ids=[f"{i:02d}_{row[0]}_{row[1]}" for i, row in enumerate(SITE_CASES, 1)],
)
def test_typed_slice_refusal_raised_from_real_site(
    fn_name, exc_name, prefix, expected_kind, expected_sig, plain_substr, retryable, builder, wrapped,
    tmp_path, monkeypatch,
):
    """Drive each typed raise site in slice.py through a minimal job fixture."""
    seen_refusals = []
    if wrapped:
        # _slice_per_plate records the refusal before raising an aggregated RuntimeError;
        # capture the original SliceRefusal alongside the fail-closed message.
        real_init = SliceRefusal.__init__

        def record_init(self, *args, **kwargs):
            real_init(self, *args, **kwargs)
            seen_refusals.append(self)

        monkeypatch.setattr(SliceRefusal, "__init__", record_init)

    invoke = builder(tmp_path, monkeypatch)
    expected_cls = SliceRefusal if exc_name == "SliceRefusal" else SliceFailure

    if wrapped:
        with pytest.raises(RuntimeError, match="full-size split plan refused; no plates are publishable:"):
            invoke()
        assert seen_refusals, f"expected {exc_name} at {fn_name} before RuntimeError aggregation"
        exc = seen_refusals[0]
    else:
        with pytest.raises(expected_cls) as caught:
            invoke()
        exc = caught.value

    assert isinstance(exc, expected_cls)
    prefix_pattern = ".*?".join(re.escape(part) for part in prefix.split("{}"))
    assert re.search(prefix_pattern, str(exc), re.DOTALL), (prefix, str(exc))
    if expected_kind is not None:
        assert getattr(exc, "kind", None) == expected_kind
    if expected_sig is not None:
        assert getattr(exc, "signature", None) == expected_sig

    info = slice_failure.explain(exc)
    assert plain_substr.casefold() in info.plain.casefold(), (info.plain, str(exc))
    assert info.retryable is retryable
