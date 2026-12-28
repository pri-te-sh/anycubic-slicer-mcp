"""Real slices against an installed Anycubic Slicer Next. Skipped when the slicer isn't installed (e.g. CI)."""
import json
import re
import zipfile
from pathlib import Path

import pytest

from anycubic_slicer_mcp import calibration, gcode as gc, optimize
from anycubic_slicer_mcp.install import Install, find_install
from anycubic_slicer_mcp.presets import PresetLibrary
from anycubic_slicer_mcp.slicer import SliceRequest, Slicer

INSTALL = find_install()
pytestmark = pytest.mark.skipif(not (INSTALL.executable.is_file() and INSTALL.config_file.is_file()),
                                reason="Anycubic Slicer Next isn't installed / hasn't been opened")


@pytest.fixture(scope="module")
def slicer():
    return Slicer(INSTALL, PresetLibrary(INSTALL))


def test_slice_with_overrides(slicer, tmp_path):
    cube = calibration.box(0, 0, 0, 20, 20, 10)
    r = slicer.slice(SliceRequest(models=[], extra_meshes=[("cube", cube)], output_dir=str(tmp_path),
                                  overrides={"wall_loops": 3, "sparse_infill_density": "25%"}))
    p = r["plates"][0]
    assert r["ok"] and Path(p["gcode"]).exists() and Path(r["gcode_3mf"]).exists()
    assert p["layers"] >= 40 and p["total_filament_g"] > 0 and p["time_normal_s"] > 0
    assert p["settings"]["wall_loops"] == "3" and p["settings"]["sparse_infill_density"] == "25%"


def test_rotation_and_copies(slicer, tmp_path):
    bar = calibration.box(0, 0, 0, 40, 10, 4)
    r = slicer.slice(SliceRequest(models=[], extra_meshes=[("bar", bar)], output_dir=str(tmp_path),
                                  rotation={"x": 90}, copies=2))
    p = r["plates"][0]
    assert p["max_z_mm"] == pytest.approx(10, abs=0.3)  # stood up on its 10 mm side
    assert len(gc.read_toolpaths(p["gcode"]).layers[0]) > 0


def test_multicolour_waste_report(slicer, tmp_path):
    a = calibration.box(0, 0, 0, 15, 15, 6).save_stl(tmp_path / "a.stl")
    b = calibration.box(0, 0, 0, 15, 15, 6).save_stl(tmp_path / "b.stl")
    lib = slicer.library
    fil = lib.selection()["filaments"][:1] * 2 or None
    r = optimize.multicolor(slicer, SliceRequest(models=[str(a), str(b)], filaments=fil, object_filaments=[1, 2],
                                                 filament_colours=["#000000", "#FFFFFF"], output_dir=str(tmp_path)))
    assert r["as_sliced"]["tool_changes"] > 0
    assert r["colour_change_waste_g"] >= 0 and r["model_only_g"] > 0


def test_project_plan_and_slice(slicer, tmp_path, monkeypatch):
    from anycubic_slicer_mcp import project
    monkeypatch.setenv("ANYCUBIC_MCP_STATE_DIR", str(tmp_path / "state"))
    d = tmp_path / "kit"
    d.mkdir()
    calibration.box(0, 0, 0, 120, 80, 4).save_stl(d / "base.stl")
    calibration.box(0, 0, 0, 20, 10, 6).save_stl(d / "clip_x4.stl")
    plan = project.build_plan(slicer, str(d), None, {"answered": ["goal"]})
    assert not [q for q in plan["questions"] if q["blocking"]]
    report = project.slice_plan(slicer, plan["plan_id"], None, str(tmp_path / "out"))
    assert report["totals"]["plates"] == 1 and report["totals"]["filament_g"] > 0
    plate = report["plates"][0]
    assert {p["id"]: p["count"] for p in plate["parts"]} == {"base.stl": 1, "clip_x4.stl": 4}
    assert Path(plate["gcode_3mf"]).exists() and Path(plate["preview"]).exists()


def test_slice_with_a_user_copy_of_a_printer(slicer, tmp_path):
    """A printer the user saved under their own name slices, and keeps the settings they changed."""
    parent = slicer.library.system_root("machine", slicer.library.selection()["machine"])
    process = slicer.library.defaults_for(parent.name)["process"]
    data = tmp_path / "data"
    data.mkdir()
    (data / "system").symlink_to(INSTALL.data_dir / "system", target_is_directory=True)
    (data / INSTALL.config_file.name).write_bytes(INSTALL.config_file.read_bytes())
    lib = PresetLibrary(Install(INSTALL.executable, data, INSTALL.os_name))
    presets = {"machine": {"name": "Test copy of a printer", "inherits": parent.name, "printable_height": "123"},
               "process": {"name": "Test copy of a process", "inherits": process, "wall_loops": "4"}}
    for kind, preset in presets.items():
        folder = lib.user_preset_dir(kind)
        folder.mkdir(parents=True)
        (folder / f"{preset['name']}.json").write_text(json.dumps({"from": "User", "version": "1.0.0.0", **preset}))
    cube = calibration.box(0, 0, 0, 20, 20, 5)
    for proc, walls in ((process, None), ("Test copy of a process", "4")):
        r = Slicer(lib.install, lib).slice(SliceRequest(models=[], extra_meshes=[("cube", cube)], process=proc,
                                                        printer="Test copy of a printer", output_dir=str(tmp_path / "out")))
        gcode = Path(r["plates"][0]["gcode"]).read_text(encoding="utf-8", errors="replace")
        assert "; printable_height = 123" in gcode
        assert walls is None or f"; wall_loops = {walls}" in gcode


def test_slice_with_a_filament_made_from_scratch(slicer, tmp_path):
    """A user filament without a system parent slices, though the window saves it without a "type"."""
    printer = slicer.library.system_root("machine", slicer.library.selection()["machine"]).name
    defaults = slicer.library.defaults_for(printer)
    base = slicer.library.resolve("filament", defaults["filaments"][0])
    data = tmp_path / "data"
    data.mkdir()
    (data / "system").symlink_to(INSTALL.data_dir / "system", target_is_directory=True)
    (data / INSTALL.config_file.name).write_bytes(INSTALL.config_file.read_bytes())
    lib = PresetLibrary(Install(INSTALL.executable, data, INSTALL.os_name))
    folder = lib.user_preset_dir("filament") / "base"
    folder.mkdir(parents=True)
    preset = {k: v for k, v in base.items() if k != "type"} | {"name": "Test scratch filament", "from": "User", "inherits": ""}
    (folder / "Test scratch filament.json").write_text(json.dumps(preset))
    cube = calibration.box(0, 0, 0, 20, 20, 5)
    r = Slicer(lib.install, lib).slice(SliceRequest(models=[], extra_meshes=[("cube", cube)], printer=printer,
                                                    process=defaults["process"], filaments=["Test scratch filament"], output_dir=str(tmp_path / "out")))
    gcode = Path(r["plates"][0]["gcode"]).read_text(encoding="utf-8", errors="replace")
    assert '; filament_settings_id = "Test scratch filament"' in gcode


def test_slice_a_project_with_a_named_plate(slicer, tmp_path):
    """The headless slicer crashes on a named plate, so names are left out of the copy it gets (issue 6)."""
    chosen = slicer.choose(None, None, None)
    chosen["filaments"] = chosen["filaments"][:1]
    cfg, _ = slicer.configs(chosen, None)
    for name, preset in (("machine", cfg["machine"]), ("process", cfg["process"]), ("filament", cfg["filament"][0])):
        (tmp_path / f"{name}.json").write_text(json.dumps(preset), encoding="utf-8")
    cube = calibration.box(0, 0, 0, 20, 20, 5).save_stl(tmp_path / "cube.stl")
    slicer._run(["--arrange", "1", "--load-settings", "machine.json;process.json", "--load-filaments", "filament.json",
                 "--export-3mf", "plain.3mf", "--outputdir", str(tmp_path), str(cube)], tmp_path, 120)
    named = tmp_path / "named.3mf"
    with zipfile.ZipFile(tmp_path / "plain.3mf") as src, zipfile.ZipFile(named, "w", zipfile.ZIP_DEFLATED) as dst:
        for entry in src.namelist():
            data = src.read(entry)
            if entry == "Metadata/model_settings.config":
                data, n = re.subn(rb'(key="plater_name" value=)""', rb'\1"Plate A"', data)
                assert n == 1
            dst.writestr(entry, data)
    before = named.read_bytes()
    r = slicer.slice(SliceRequest(models=[str(named)], filaments=chosen["filaments"], plate=1, arrange=False,
                                  output_dir=str(tmp_path / "out")))
    assert r["ok"] and r["plates"][0]["total_filament_g"] > 0
    assert named.read_bytes() == before
