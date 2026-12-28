"""ProjectSnapshot: ленивый снимок .xprt, кэш и паритет с COM-путём."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastmcp.exceptions import ToolError
from simintech_api.model_ir import PortDirection

from simintech_mcp import project_snapshot, session
from simintech_mcp.project_snapshot import (
    ProjectSnapshot,
    SnapshotBlockNotFoundError,
    SnapshotFileNotFoundError,
    SnapshotParityError,
    snapshot_block_params,
    snapshot_for_path,
    snapshot_for_project,
)
from simintech_mcp.server import mcp

from _support import _FakeBlock, _install_fake_project, _tool_text


SNAPSHOT_XPRT = """<?xml version="1.0" encoding="utf-8"?>
<Header>
<project>
<page>
  <name>`Схема`</name>
  <script>`x := 1;`#13#10`y := 2;`</script>
  <object>
    <name>`k_0`</name>
    <class_name>`Константа`</class_name>
    <obj_type>`100`</obj_type>
    <width>`32`</width>
    <height>`16`</height>
    <points><value>`[(60 , 40)]`</value></points>
    <ports><port><name>`y`</name><mode>`1`</mode></port></ports>
    <custom_props>
      <data><name>`a`</name><value>`[2]`</value><mode>`1`</mode></data>
      <data><name>`txt`</name><value>``</value></data>
      <data><name>`formula_visible`</name><value>`0`</value></data>
    </custom_props>
  </object>
  <object>
    <name>`Gain`</name>
    <class_name>`Усилитель`</class_name>
    <obj_type>`100`</obj_type>
    <points><value>`[(120 , 40)]`</value></points>
    <ports>
      <port><name>`u`</name><mode>`0`</mode><side>`0`</side><x>`-16`</x></port>
      <port><name>`y`</name><mode>`1`</mode><side>`2`</side><x>`16`</x></port>
    </ports>
    <custom_props>
      <data><name>`a`</name><value>`3`</value></data>
    </custom_props>
  </object>
  <object>
    <name>`Graph`</name>
    <class_name>`Временной график`</class_name>
    <obj_type>`106`</obj_type>
    <ports><port><name>`u`</name><mode>`0`</mode></port></ports>
  </object>
  <object>
    <name>`LangBlock`</name>
    <class_name>`Язык программирования`</class_name>
    <obj_type>`100`</obj_type>
    <visual_props>
      <data>
        <name>`Script`</name>
        <value>`input u;`#13#10`y = u;`</value>
      </data>
    </visual_props>
  </object>
  <object>
    <name>`TextLabel1`</name>
    <class_name>`constLabel`</class_name>
    <obj_type>`20`</obj_type>
    <points><value>`[(10 , 10)]`</value></points>
    <visual_props>
      <data><name>`Text`</name><value>`k=`</value></data>
    </visual_props>
  </object>
  <object>
    <name>`W1`</name>
    <class_name>`Математическая связь`</class_name>
    <obj_type>`101`</obj_type>
    <start_bl_index>`0`</start_bl_index>
    <start_port_index>`0`</start_port_index>
    <end_bl_index>`1`</end_bl_index>
    <end_port_index>`0`</end_port_index>
  </object>
  <object>
    <name>`W2`</name>
    <class_name>`Математическая связь`</class_name>
    <obj_type>`101`</obj_type>
    <start_bl_index>`-1`</start_bl_index>
    <start_port_index>`0`</start_port_index>
    <parent_wire_name>`W1`</parent_wire_name>
    <parent_wire_index>`0`</parent_wire_index>
    <parentwirenode>`0`</parentwirenode>
    <end_bl_index>`2`</end_bl_index>
    <end_port_index>`0`</end_port_index>
  </object>
</page>
</project>
</Header>
"""


class _XmlProject:
    """Проект, чей SaveProjectXML пишет заданный текст и считает вызовы."""

    id = 7

    def __init__(self, xml: str, writes: bool = True):
        self._xml = xml
        self._writes = writes
        self.xml_calls = 0

    def save_xml(self, path: str) -> None:
        self.xml_calls += 1
        if self._writes:
            Path(path).write_text(self._xml, encoding="utf-8")


class _StubPage:
    def __init__(self, blocks=()):
        self.id = 11
        self._blocks = list(blocks)

    def get_blocks(self):
        return list(self._blocks)


class _StubProject:
    id = 7

    def __init__(self, page=None):
        self.page = page or _StubPage()

    def get_main_page(self):
        return self.page


@pytest.fixture(autouse=True)
def _clean_snapshots():
    project_snapshot.clear_cache()
    yield
    project_snapshot.clear_cache()


def test_missing_file_is_an_explicit_refusal(tmp_path):
    missing = tmp_path / "нет.xprt"

    with pytest.raises(SnapshotFileNotFoundError) as excinfo:
        ProjectSnapshot.from_path(missing)
    assert "не найден" in str(excinfo.value)
    assert isinstance(excinfo.value, ToolError)

    with pytest.raises(SnapshotFileNotFoundError):
        snapshot_for_path(missing)


def test_parse_is_lazy_until_first_data_access(tmp_path, monkeypatch):
    target = tmp_path / "lazy.xprt"
    target.write_text(SNAPSHOT_XPRT, encoding="utf-8")
    real_parse = project_snapshot.parse_xprt_file
    parsed = []

    def counting_parse(path, *, limits=None):
        parsed.append(path)
        return real_parse(path, limits=limits)

    monkeypatch.setattr(project_snapshot, "parse_xprt_file",
                        counting_parse)
    snapshot = ProjectSnapshot.from_path(target)

    assert parsed == []
    assert [item.name for item in snapshot.blocks()][:2] == ["k_0", "Gain"]
    assert len(parsed) == 1
    snapshot.wires()
    snapshot.ports("Gain")
    assert len(parsed) == 1


def test_pages_blocks_properties_geometry_and_ports(tmp_path):
    target = tmp_path / "model.xprt"
    target.write_text(SNAPSHOT_XPRT, encoding="utf-8")
    snapshot = ProjectSnapshot.from_path(target)

    pages = snapshot.pages()
    assert pages[0].address == "main"
    assert snapshot.main_page().name == "Схема"
    assert [block.name for block in snapshot.blocks()] == [
        "k_0", "Gain", "Graph", "LangBlock"]
    assert snapshot.page("Схема").id == snapshot.main_page().id
    with pytest.raises(project_snapshot.SnapshotError):
        snapshot.page("Нет такой")

    geometry = snapshot.geometry("k_0")
    assert geometry.center == (60.0, 40.0)
    assert (geometry.width, geometry.height) == (32.0, 16.0)

    ports = snapshot.ports("Gain")
    assert [port.name for port in ports] == ["u", "y"]
    assert ports[0].direction is PortDirection.IN
    assert ports[1].direction is PortDirection.OUT

    props = snapshot.properties("k_0")
    assert props["a"] == "[2]"
    assert props["txt"] == ""
    assert props["Name"] == "k_0"


def test_wires_branches_and_labels(tmp_path):
    target = tmp_path / "model.xprt"
    target.write_text(SNAPSHOT_XPRT, encoding="utf-8")
    snapshot = ProjectSnapshot.from_path(target)

    wires = snapshot.wires()
    assert len(wires) == 2
    direct = wires[0]
    assert direct.kind.value == "wire"
    assert direct.start.object_name == "k_0"
    assert direct.end.object_name == "Gain"

    branches = snapshot.branches()
    assert len(branches) == 1
    assert branches[0].branch_parent_id == direct.id
    assert branches[0].end.object_name == "Graph"

    labels = snapshot.labels()
    assert [item.name for item in labels] == ["TextLabel1"]
    assert labels[0].text == "k="


def test_scripts_page_and_block(tmp_path):
    target = tmp_path / "model.xprt"
    target.write_text(SNAPSHOT_XPRT, encoding="utf-8")
    snapshot = ProjectSnapshot.from_path(target)

    assert snapshot.page_script() == "x := 1;\r\ny := 2;"
    assert snapshot.block_script("LangBlock") == "input u;\r\ny = u;"
    assert snapshot.block_script("k_0") is None
    assert snapshot.scripts() == {"LangBlock": "input u;\r\ny = u;"}
    with pytest.raises(SnapshotBlockNotFoundError):
        snapshot.block_script("нет")
    with pytest.raises(project_snapshot.SnapshotUnsupportedError):
        snapshot.block_script("LangBlock", page="main/Sub")


def test_empty_script_record_is_empty_string_not_absent(tmp_path):
    xml = SNAPSHOT_XPRT.replace(
        "<script>`x := 1;`#13#10`y := 2;`</script>",
        "<script></script>").replace(
        "<value>`input u;`#13#10`y = u;`</value>", "<value></value>")
    target = tmp_path / "empty.xprt"
    target.write_text(xml, encoding="utf-8")
    snapshot = ProjectSnapshot.from_path(target)

    assert snapshot.page_script() == ""
    assert snapshot.block_script("LangBlock") == ""


@pytest.mark.anyio
async def test_block_params_absence_vs_empty_and_parity_with_com(
        monkeypatch, tmp_path):
    target = tmp_path / "model.xprt"
    target.write_text(SNAPSHOT_XPRT, encoding="utf-8")
    snapshot = ProjectSnapshot.from_path(target)

    params = snapshot_block_params(snapshot, "k_0")

    assert params == {
        "Name": "k_0",
        "a": "[2]",
        "txt": "",
        "formula_visible": "0",
    }
    assert "src_type" not in params, "отсутствующее свойство не стало пустым"

    com_block = _FakeBlock("Константа", {
        "Name": "k_0", "a": "[2]", "txt": "", "formula_visible": "0"})
    _install_fake_project(monkeypatch, {"k_0": com_block})
    com_text = _tool_text(await mcp.call_tool(
        "get_block_params", {"block": "k_0"}))
    monkeypatch.setattr(session, "_project",
                        _XmlProject(SNAPSHOT_XPRT))
    monkeypatch.setattr(session, "_client", None)
    snapshot_text = _tool_text(await mcp.call_tool(
        "get_block_params", {"block": "k_0"}))

    assert snapshot_text == com_text


def test_visual_props_dropped_by_ir_are_read_lazily(tmp_path):
    xml = """<Header><project><page>
      <name>`Схема`</name>
      <object>
        <name>`v_0`</name>
        <class_name>`Константа`</class_name>
        <obj_type>`100`</obj_type>
        <visual_props>
          <data><name>`a`</name><value>`7`</value></data>
          <data><name>`txt`</name><value>`t`</value></data>
        </visual_props>
      </object>
    </page></project></Header>"""
    target = tmp_path / "visual.xprt"
    target.write_text(xml, encoding="utf-8")
    snapshot = ProjectSnapshot.from_path(target)

    params = snapshot_block_params(snapshot, "v_0")

    assert params["a"] == "7"
    assert params["txt"] == "t"
    assert params["Name"] == "v_0"
    assert "formula_visible" not in params


def test_long_property_requires_com_fallback(tmp_path):
    long_value = "[" + "1" * 5000 + "]"
    xml = f"""<Header><project><page>
      <object>
        <name>`k_0`</name>
        <class_name>`Константа`</class_name>
        <obj_type>`100`</obj_type>
        <custom_props>
          <data><name>`a`</name><value>`{long_value}`</value></data>
        </custom_props>
      </object>
    </page></project></Header>"""
    target = tmp_path / "long.xprt"
    target.write_text(xml, encoding="utf-8")
    snapshot = ProjectSnapshot.from_path(target)

    with pytest.raises(SnapshotParityError) as excinfo:
        snapshot_block_params(snapshot, "k_0")
    assert excinfo.value.com_fallback is True
    assert "COM fallback" in str(excinfo.value)


def test_duplicate_memory_names_resolved_by_class(tmp_path):
    xml = """<Header><project><page>
      <object><name>`#m1`</name><class_name>`В память`</class_name>
        <obj_type>`104`</obj_type>
        <ports><port><name>`u`</name><mode>`0`</mode></port></ports>
        <visual_props><data><name>`PortNames`</name>
          <value>`VAR`</value></data></visual_props></object>
      <object><name>`#m1`</name><class_name>`Из памяти`</class_name>
        <obj_type>`105`</obj_type>
        <ports><port><name>`y`</name><mode>`1`</mode></port></ports>
        <visual_props><data><name>`PortNames`</name>
          <value>`VAR`</value></data></visual_props></object>
    </page></project></Header>"""
    target = tmp_path / "mem.xprt"
    target.write_text(xml, encoding="utf-8")
    snapshot = ProjectSnapshot.from_path(target)

    named = snapshot.blocks_named("#m1")
    assert [item.class_name for item in named] == ["В память", "Из памяти"]
    with pytest.raises(project_snapshot.SnapshotAmbiguousBlockError):
        snapshot.block("#m1")
    params = snapshot_block_params(snapshot, "#m1", class_name="Из памяти")
    assert params["Name"] == "#m1"


def test_snapshot_for_project_saves_once_and_invalidates_on_mutation(
        monkeypatch):
    project = _XmlProject(SNAPSHOT_XPRT)
    first = snapshot_for_project(project)
    second = snapshot_for_project(project)

    assert first is second
    assert project.xml_calls == 1
    assert first.find_block("k_0") is not None

    session.mark_mutated()
    third = snapshot_for_project(project)

    assert third is not first
    assert project.xml_calls == 2


def test_snapshot_from_project_refuses_missing_output():
    project = _XmlProject("", writes=False)

    with pytest.raises(project_snapshot.SnapshotError) as excinfo:
        snapshot_for_project(project)
    assert "выгрузка проекта не создана" in str(excinfo.value)


def test_snapshot_from_project_shows_form_before_save_xml():
    """Форма показывается до SaveProjectXML, иначе скрытый mmain зависает."""
    calls = []

    class Project(_XmlProject):
        def show_form(self) -> None:
            calls.append("show")

        def save_xml(self, path: str) -> None:
            calls.append("save")
            super().save_xml(path)

    snapshot = ProjectSnapshot.from_project(Project(SNAPSHOT_XPRT))
    try:
        assert calls == ["show", "save"]
    finally:
        snapshot.close()


def test_file_snapshot_cache_is_keyed_by_stamp(tmp_path):
    target = tmp_path / "cached.xprt"
    target.write_text(SNAPSHOT_XPRT, encoding="utf-8")
    first = snapshot_for_path(target)
    assert snapshot_for_path(target) is first

    target.write_text("<Header><project><page><name>`Пусто`</name>"
                      "</page></project></Header>", encoding="utf-8")
    second = snapshot_for_path(target)
    assert second is not first
    assert second.main_page().name == "Пусто"


def test_xml_text_decodes_bom_and_legacy_cp1251(tmp_path):
    """`xml_text` читает файл тем же кодеком, что прежний `decode_xprt`."""
    with_bom = tmp_path / "bom.xprt"
    with_bom.write_bytes(b"\xef\xbb\xbf" + SNAPSHOT_XPRT.encode("utf-8"))
    text = ProjectSnapshot.from_path(with_bom).xml_text()
    assert text.startswith("<?xml")
    assert "Константа" in text
    assert "\ufeff" not in text

    legacy = tmp_path / "cp1251.xprt"
    legacy.write_bytes(SNAPSHOT_XPRT.encode("cp1251"))
    decoded = ProjectSnapshot.from_path(legacy).xml_text()
    assert "Константа" in decoded
    assert "LangBlock" in decoded


def test_xml_text_refuses_missing_file_and_closed_snapshot(tmp_path):
    target = tmp_path / "gone.xprt"
    target.write_text(SNAPSHOT_XPRT, encoding="utf-8")
    snapshot = ProjectSnapshot.from_path(target)
    target.unlink()

    with pytest.raises(SnapshotFileNotFoundError) as missing:
        snapshot.xml_text()
    assert "не найден" in str(missing.value)

    target.write_text(SNAPSHOT_XPRT, encoding="utf-8")
    closed = ProjectSnapshot.from_path(target)
    closed.close()
    with pytest.raises(project_snapshot.SnapshotError) as closed_exc:
        closed.xml_text()
    assert "закрыт" in str(closed_exc.value)


def test_snapshot_for_project_closes_and_purges_stale_snapshots(monkeypatch):
    project = _XmlProject(SNAPSHOT_XPRT)
    first = snapshot_for_project(project)
    first_dir = first.path.parent
    assert snapshot_for_project(project) is first
    assert project.xml_calls == 1

    session.mark_mutated()
    try:
        second = snapshot_for_project(project)
    finally:
        session.clear_unsaved()

    assert second is not first
    assert project.xml_calls == 2
    assert not first_dir.exists(), "временный файл прежнего поколения не убран"
    with pytest.raises(project_snapshot.SnapshotError):
        first.xml_text()

    other = _XmlProject(SNAPSHOT_XPRT)
    third = snapshot_for_project(other)
    other_dir = third.path.parent
    session.mark_mutated()
    try:
        another = _XmlProject(SNAPSHOT_XPRT)
        snapshot_for_project(another)
    finally:
        session.clear_unsaved()
    assert not other_dir.exists(), "снимок другого проекта не вычищен"


def test_clear_cache_closes_snapshots_and_forces_new_save(monkeypatch):
    project = _XmlProject(SNAPSHOT_XPRT)
    first = snapshot_for_project(project)
    first_dir = first.path.parent

    project_snapshot.clear_cache()

    assert not first_dir.exists()
    with pytest.raises(project_snapshot.SnapshotError):
        first.xml_text()
    second = snapshot_for_project(project)
    assert second is not first
    assert project.xml_calls == 2


def test_broken_xml_is_an_explicit_error(tmp_path):
    target = tmp_path / "broken.xprt"
    target.write_text("<Header><project><page>", encoding="utf-8")
    snapshot = ProjectSnapshot.from_path(target)

    with pytest.raises(project_snapshot.SnapshotError) as excinfo:
        snapshot.blocks()
    assert "не разобран" in str(excinfo.value)


@pytest.mark.anyio
async def test_get_block_params_uses_one_save_and_caches(
        monkeypatch):
    project = _XmlProject(SNAPSHOT_XPRT)
    monkeypatch.setattr(session, "_project", project)
    monkeypatch.setattr(session, "_client", None)

    first = _tool_text(await mcp.call_tool(
        "get_block_params", {"block": "k_0"}))
    second = _tool_text(await mcp.call_tool(
        "get_block_params", {"block": "k_0"}))

    assert first == second
    assert "a = [2]" in first
    assert project.xml_calls == 1


@pytest.mark.anyio
async def test_annotations_and_block_params_share_snapshot_cache(
        monkeypatch):
    """Разные инструменты чтения делят один снимок в пределах поколения."""
    project = _XmlProject(SNAPSHOT_XPRT)
    monkeypatch.setattr(session, "_project", project)
    monkeypatch.setattr(session, "_client", None)

    await mcp.call_tool("get_block_params", {"block": "k_0"})
    text = _tool_text(await mcp.call_tool("list_annotations", {}))
    await mcp.call_tool("get_block_params", {"block": "k_0"})

    assert "TextLabel1 [constLabel]" in text
    assert project.xml_calls == 1
