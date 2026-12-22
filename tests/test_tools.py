import pytest

from conftest import BLANK_SCH, BUNNY, call, call_error, needs_samples

import shutil


def test_tool_list_and_write_tools_are_marked():
    import asyncio

    from altium_mcp.server import mcp

    tools = asyncio.run(mcp.list_tools())
    names = {t.name for t in tools}
    assert {"describe_file", "list_objects", "get_text", "get_bom", "bom_diff", "get_design_rules", "list_changed_files", "diff_files", "diff_revisions", "render_svg",
            "get_netlist", "check_schematic", "check_pcb", "auto_place"} <= names
    writers = {t.name for t in tools if not t.annotations.readOnlyHint}
    assert writers == {"create_project", "add_to_project", "create_symbol_library", "create_footprint_library", "build_schematic_sheet", "build_pcb",
                       "set_pcb_rules", "route_pcb", "stitch_ground_vias", "pour_copper", "build_design"}
    assert all(not t.annotations.destructiveHint for t in tools)


def test_unsupported_file_is_a_clear_error(tmp_path):
    (tmp_path / "notes.txt").write_text("x")
    assert "Unsupported file type" in call_error("describe_file", path=str(tmp_path / "notes.txt"))


def test_missing_file(tmp_path):
    assert "does not exist" in call_error("describe_file", path=str(tmp_path / "gone.PrjPcb"))


def test_revision_outside_version_control(tmp_path):
    (tmp_path / "a.PrjPcb").write_text("[Design]\nVersion=1\n")
    assert "not in a Git or Subversion" in call_error("describe_file", path=str(tmp_path / "a.PrjPcb"), revision="HEAD")


def test_project_file_sections_and_paging(project_repo):
    path = str(project_repo / "board.PrjPcb")
    described = call("describe_file", path=path)
    assert described["kind"] == "project"
    assert described["sections"]["Documents"] == 2

    listed = call("list_objects", path=path, section="documents", limit=1)
    assert listed["total"] == 2 and listed["returned"] == 1 and listed["next_offset"] == 1
    rest = call("list_objects", path=path, section="documents", limit=1, offset=listed["next_offset"])
    assert rest["next_offset"] is None
    assert call("list_objects", path=path, section="Documents", query="mcu")["total"] == 1
    assert "Sections:" in call_error("list_objects", path=path, section="nope")


def test_describe_reads_a_revision(project_repo):
    path = str(project_repo / "board.PrjPcb")
    assert call("describe_file", path=path, revision="HEAD")["sections"]["Documents"] == 1
    assert "does not exist at revision" in call_error("describe_file", path=str(project_repo / "new.PrjPcb"), revision="HEAD")


def test_get_text_pages(project_repo):
    result = call("get_text", path=str(project_repo / "board.PrjPcb"), limit=3)
    assert len(result["text"].splitlines()) == 3 and result["next_offset"] == 3
    assert result["total_lines"] > 3


def test_diff_revisions_of_a_project_file(project_repo):
    result = call("diff_revisions", path=str(project_repo / "board.PrjPcb"))
    assert result["status"] == "changed"
    actions = {(i["section"], i["action"]) for i in result["items"]}
    assert ("Documents", "added") in actions and ("Parameters", "changed") in actions
    changed = next(i for i in result["items"] if i["action"] == "changed")
    assert any("A -> B" in d for d in changed["details"])


def test_diff_revisions_identical(project_repo):
    result = call("diff_revisions", path=str(project_repo / "board.PrjPcb"), old_revision="HEAD", new_revision="HEAD")
    assert result["status"] == "identical" and result["total"] == 0


def test_diff_files(tmp_path):
    (tmp_path / "a.PrjPcb").write_text("[Design]\nVersion=1\n\n[Parameter1]\nName=Rev\nValue=A\n")
    (tmp_path / "b.PrjPcb").write_text("[Design]\nVersion=1\n\n[Parameter1]\nName=Rev\nValue=B\n")
    result = call("diff_files", old_path=str(tmp_path / "a.PrjPcb"), new_path=str(tmp_path / "b.PrjPcb"))
    assert result["status"] == "changed" and result["summary"] == {"Parameters": {"changed": 1}}
    assert call("diff_files", old_path=str(tmp_path / "gone.PrjPcb"), new_path=str(tmp_path / "b.PrjPcb"))["status"] == "added"


def test_list_changed_files(project_repo):
    (project_repo / "extra.SchLib").write_bytes(b"not a real library")
    (project_repo / "readme.md").write_text("ignored")
    result = call("list_changed_files", folder=str(project_repo))
    by_name = {f["path"].rsplit("\\", 1)[-1].rsplit("/", 1)[-1]: f["status"] for f in result["files"]}
    assert by_name == {"board.PrjPcb": "M", "extra.SchLib": "A"}
    assert result["vcs"] == "git" and result["old"] == "HEAD" and result["new"] == "working tree"


def test_list_changed_files_summary_reports_unreadable_files(project_repo):
    (project_repo / "bad.SchDoc").write_bytes(b"garbage")
    result = call("list_changed_files", folder=str(project_repo), summarize=True)
    entries = {f["path"].replace("\\", "/").rsplit("/", 1)[-1]: f for f in result["files"]}
    assert entries["board.PrjPcb"]["changes"]["Documents"] == {"added": 1}
    assert "error" in entries["bad.SchDoc"]


def test_list_changed_files_between_commits(project_repo):
    from conftest import git

    git(project_repo, "add", ".")
    git(project_repo, "commit", "-m", "v2")
    assert call("list_changed_files", folder=str(project_repo))["files"] == []
    between = call("list_changed_files", folder=str(project_repo), old_revision="HEAD~1", new_revision="HEAD")
    assert [f["status"] for f in between["files"]] == ["M"]


def test_list_changed_files_outside_vcs(tmp_path):
    assert "not in a Git or Subversion" in call_error("list_changed_files", folder=str(tmp_path))


@needs_samples
def test_schematic_and_pcb_contents():
    sch = call("describe_file", path=str(BUNNY / "bunny_brain_D.SchDoc"))
    assert sch["kind"] == "schematic" and sch["sections"]["components"] > 0
    found = call("list_objects", path=str(BUNNY / "bunny_brain_D.SchDoc"), section="components", query="Fiducial")
    assert found["total"] >= 1 and "Fiducial" in found["items"][0]["label"]
    pcb = call("describe_file", path=str(next(BUNNY.glob("*.PCBdoc"))))
    assert pcb["kind"] == "pcb" and {"components", "nets", "rules"} <= set(pcb["sections"])
    lib = call("list_objects", path=str(next(BUNNY.glob("*.PcbLib"))), section="parts", limit=3)
    assert lib["total"] > 3


@needs_samples
def test_diff_schematics_on_disk():
    result = call("diff_files", old_path=str(BLANK_SCH), new_path=str(BUNNY / "bunny_brain_D.SchDoc"), limit=5)
    assert result["summary"]["components"]["added"] > 0 and result["returned"] == 5


@needs_samples
def test_bom_and_grouping():
    project = str(BUNNY / "bunny_brain_D.PrjPcb")
    grouped = call("get_bom", project_path=project, limit=500)
    flat = call("get_bom", project_path=project, group=False, limit=500)
    assert grouped["components"] == flat["components"] == flat["total"]
    assert grouped["total"] < flat["total"]
    assert sum(line["quantity"] for line in grouped["items"]) == grouped["components"]
    assert any("-" in line["designators"] for line in grouped["items"])
    assert call("get_bom", project_path=project, query="GCM155R71A104KA55D")["total"] == 1
    assert "Expected a .PrjPcb" in call_error("get_bom", project_path=str(BUNNY / "bunny_brain_D.SchDoc"))


@needs_samples
def test_revision_diff_bom_and_changes(sample_repo):
    sheet = str(sample_repo / "bunny_brain_D.SchDoc")
    diff = call("diff_revisions", path=sheet, limit=1)
    assert diff["summary"]["components"]["removed"] > 0

    bom = call("bom_diff", project_path=str(sample_repo / "bunny_brain_D.PrjPcb"), limit=500)
    assert bom["counts"]["removed"] == 55 and bom["counts"]["added"] == 0
    assert bom["parts"] == "55 -> 0"
    assert all(line["status"] == "removed" for line in bom["items"])

    changed = call("list_changed_files", folder=str(sample_repo), summarize=True)
    assert [f["path"].replace("\\", "/").rsplit("/", 1)[-1] for f in changed["files"]] == ["bunny_brain_D.SchDoc"]
    assert changed["files"][0]["changes"]["components"]["removed"] > 0


@needs_samples
def test_design_rules_of_a_project_and_filters():
    project = str(BUNNY / "bunny_brain_D.PrjPcb")
    result = call("get_design_rules", path=project, limit=500)
    assert len(result["boards"]) == 1 and result["total"] == result["boards"][0]["rules"] > 10
    assert {"Width", "Clearance"} <= set(result["kinds"])
    width = call("get_design_rules", path=project, kind="width")["items"]
    assert width and all(r["kind"] == "Width" for r in width)
    assert width[0]["applies_to"] == "All" and width[0]["parameters"]["maxlimit"].endswith("mil")
    assert call("get_design_rules", path=project, query="no such text")["total"] == 0
    board = call("get_design_rules", path=str(next(BUNNY.glob("*.PCBdoc"))), kind="Width")
    assert board["total"] == len(width)
    assert "Expected a .PrjPcb" in call_error("get_design_rules", path=str(BUNNY / "bunny_brain_D.SchDoc"))


def test_identical_per_layer_values_are_collapsed():
    from altium_mcp.rules import _collapse_layers

    props = {f"midlayer{n}_minwidth": "10mil" for n in range(2, 8)} | {"minlimit": "8mil", "midlayer2_maxwidth": "5mil", "midlayer3_maxwidth": "6mil"}
    assert _collapse_layers(props) == {
        "midlayer*_minwidth": "10mil (6 layers)",
        "minlimit": "8mil",
        "midlayer2_maxwidth": "5mil",
        "midlayer3_maxwidth": "6mil",
    }


@needs_samples
def test_changed_rule_value_shows_in_diff(tmp_path):
    from altium_monkey import AltiumPcbDoc

    old = next(BUNNY.glob("*.PCBdoc"))
    doc = AltiumPcbDoc.from_file(old)
    next(r for r in doc.rules if r.rule_kind == "Width").maximum_width = "77mil"
    new = tmp_path / "edited.PcbDoc"
    doc.save(new)
    result = call("diff_files", old_path=str(old), new_path=str(new))
    assert result["summary"] == {"rules": {"changed": 1}}
    assert any("maxlimit: 200mil -> 77mil" in d for d in result["items"][0]["details"])


def test_scope_expressions():
    from types import SimpleNamespace as NS

    from altium_mcp.drccheck import Env, Unsupported

    doc = NS(
        differential_pairs=[NS(name="USB", net_names=("USB_P", "USB_N"))],
        net_classes=[NS(name="Power", members=["VCC", "GND"])],
        differential_pair_classes=[NS(name="Fast", members=["USB"])],
    )
    env = Env(doc)
    obj = lambda net, kind="track": {"net": net, "kind": kind}
    assert env.compile("All")(obj("X"))
    scope = env.compile("InNetClass('Power') And Not InNet('GND')")
    assert scope(obj("VCC")) and not scope(obj("GND")) and not scope(obj("X"))
    assert env.compile("InDifferentialPairClass('Fast') Or IsVia")(obj("usb_n")) and env.compile("IsVia")(obj("A", "via"))
    for text in ("(HoleDiameter > 0) And (PadIsPlated = 'False')", "InComponent('U1')", "InNet('A'"):
        with pytest.raises(Unsupported):
            env.compile(text)


def test_drc_report_parsing_and_rule_matching():
    from altium_mcp import drcreport

    text = (
        "Protel Design System Design Rule Check\r\nPCB File : C:\\x\\Board.PcbDoc\r\nDate     : 2026-12-03\r\nTime     : 3:50:19 PM\r\n\r\n"
        "Processing Rule : Clearance Constraint (Gap=10mil) (All),(All)\r\n"
        "   Violation between Track (1mil,2mil)  TopLayer and\r\n                     Pad U1-1(3mil,4mil)  TopLayer\r\n"
        "   Violation between Track (5mil,6mil)  TopLayer and\r\n                     Via (7mil,8mil)  MultiLayer\r\nRule Violations :2\r\n\r\n"
        "Processing Rule : Width Constraint (Min=5mil) (Max=100mil) (Preferred=15mil) (InNetClass('SE-50'))\r\nRule Violations :0\r\n\r\n"
        "Processing Rule : Un-Routed Net Constraint ( (All) )\r\nRule Violations :0\r\n\r\n"
        "Violations Detected : 2\r\nWaived Violations : 1\r\nPCB Health Issues : 0\r\n"
    )
    report = drcreport.parse(text)
    assert report.violations == 2 and report.waived == 1 and len(report.rules) == 3
    assert report.rules[0].items[0] == "Violation between Track (1mil,2mil)  TopLayer and Pad U1-1(3mil,4mil)  TopLayer"
    assert drcreport.parse("not a report") is None

    rule = lambda name, kind, scope, **values: {"name": name, "kind": kind, "scope": scope, "scope2": "All", "values": values}
    current = [
        rule("Clr", "Clearance", "All", GAP="10mil"),
        rule("W", "Width", "InNetClass('SE-50')", MINLIMIT="5mil", MAXLIMIT="100mil"),
        rule("Unrouted", "UnRoutedNet", "All"),
        rule("Added later", "HoleToHoleClearance", "All", GAP="10mil"),
    ]
    result = drcreport.compare_with_rules(report, current)
    assert result["consistent"] and result["rules_not_in_report"] == ["Added later (HoleToHoleClearance)"]
    changed = [rule("Clr", "Clearance", "All", GAP="7mil")] + current[1:]
    stale = drcreport.compare_with_rules(report, changed)
    assert not stale["consistent"] and stale["report_entries_without_rule"] == ["Clearance Constraint (Gap=10mil) (All),(All)"]


@needs_samples
def test_native_checks_and_report_status(tmp_path):
    import os

    from altium_monkey import AltiumPcbDoc

    source = next(BUNNY.glob("*.PCBdoc"))
    clean = tmp_path / "Board.PcbDoc"
    shutil.copy(source, clean)
    result = call("check_design_rules", path=str(clean))
    assert result["status"] == "unverified" and result["boards"][0]["drc_report"] is None
    native = result["boards"][0]["native_checks"]
    assert native["violations"] == 0 and sum(r["checked"] for r in native["rules"]) > 100

    doc = AltiumPcbDoc.from_file(source)
    next(r for r in doc.rules if r.rule_kind == "Width").minimum_width = "500mil"
    bad = tmp_path / "Bad.PcbDoc"
    doc.save(bad)
    result = call("check_design_rules", path=str(bad), max_samples=2)
    width = next(r for r in result["boards"][0]["native_checks"]["rules"] if r["kind"] == "Width" and r["violations"])
    assert result["status"] == "violations" and len(width["samples"]) == 2 and "below minimum 500mil" in width["samples"][0]["detail"]

    report = tmp_path / "Design Rule Check - Board.drc"
    report.write_text("Protel Design System Design Rule Check\nPCB File : " + str(clean) + "\nDate     : 2026-12-03\nTime     : 3:50:19 PM\n\n"
                      "Processing Rule : Un-Routed Net Constraint ( (All) )\nRule Violations :0\n\nViolations Detected : 0\n")
    assert call("check_design_rules", path=str(clean))["status"] == "passed"
    old = os.path.getmtime(clean) - 3600
    os.utime(report, (old, old))
    stale = call("check_design_rules", path=str(clean))
    assert stale["status"] == "report_stale" and stale["boards"][0]["drc_report"]["older_than_board"]

    report.write_text(report.read_text().replace("Rule Violations :0", "   Violation between Track (1mil,2mil)  TopLayer and\n                     Pad U1-1(3mil,4mil)  TopLayer\nRule Violations :1"))
    found = call("check_design_rules", path=str(clean))
    assert found["status"] == "violations" and found["boards"][0]["drc_report"]["violated_rules"][0]["violations"] == 1


@needs_samples
def test_render_svg(tmp_path):
    out = tmp_path / "out" / "sheet.svg"
    result = call("render_svg", path=str(BUNNY / "bunny_brain_D.SchDoc"), output_path=str(out))
    assert result["kind"] == "schematic" and out.read_text(encoding="utf-8").lstrip().startswith(("<?xml", "<svg"))
    assert "Only schematic and PCB" in call_error("render_svg", path=str(next(BUNNY.glob("*.PrjPcb"))))
