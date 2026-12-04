"""Hand edits stored in the map source as a ``%%metro edits:`` line."""

import base64
import gzip
import json
import warnings
from pathlib import Path

import pytest
from click.testing import CliRunner

from nf_metro import __version__
from nf_metro.api import (
    RenderConfig,
    editable_engine_plan,
    prepare_graph,
    render_graph_result,
    resolve_theme,
)
from nf_metro.cli import cli
from nf_metro.edits import (
    EditsDocument,
    EditsFormatError,
    MoveStationEdit,
    edit_to_json,
    snapshot_geometry,
)
from nf_metro.edits.embed import (
    MAX_DECODED_BYTES,
    decode_edits,
    embed_edits,
    embedded_edits_payload,
    encode_edits,
    strip_embedded_edits,
)
from nf_metro.render.svg import build_render_plan, render_svg

MAP = """\
%%metro title: Embedded
%%metro line: a | A | #ff0000
%%metro line: b | B | #0000ff
graph LR
    subgraph s1 [One]
        n1[N1]
        n2[N2]
        n1 -->|a,b| n2
    end
    subgraph s2 [Two]
        n3[N3]
        n4[N4]
        n3 -->|a,b| n4
    end
    n2 -->|a,b| n3
"""

EXAMPLES = Path(__file__).parents[1] / "examples"


@pytest.fixture(scope="module")
def n4():
    graph = prepare_graph(MAP)
    plan = build_render_plan(graph, resolve_theme(graph, None))
    return snapshot_geometry(plan)["stations"]["n4"]


@pytest.fixture(scope="module")
def move(n4):
    return MoveStationEdit("n4", (n4["x"], n4["y"]), (n4["x"], n4["y"] + 40))


@pytest.fixture(scope="module")
def edited_map(move):
    return embed_edits(MAP, (move,), __version__)


def _payload(data: object) -> str:
    raw = gzip.compress(json.dumps(data).encode(), mtime=0)
    return "v1." + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _station(source: str, station: str, **cfg: object) -> tuple[float, float]:
    graph = prepare_graph(source)
    result = render_graph_result(graph, resolve_theme(graph, None), RenderConfig(**cfg))
    node = snapshot_geometry(result.plan)["stations"][station]
    return node["x"], node["y"]


# --------------------------------------------------------------------------
# the payload


def test_a_changeset_round_trips_through_the_payload(move):
    payload = encode_edits((move,), "9.9.9")
    assert payload.startswith("v1.")
    assert payload.replace("v1.", "", 1).replace("-", "").replace("_", "").isalnum()
    embedded = decode_edits(payload)
    assert embedded.edits == (move,)
    assert embedded.nf_metro_version == "9.9.9"


def test_a_raw_json_payload_reads_like_an_encoded_one(move):
    payload = encode_edits((move,), "9.9.9", raw=True)
    assert json.loads(payload)["version"] == 1
    assert "\n" not in payload
    assert decode_edits(payload) == decode_edits(encode_edits((move,), "9.9.9"))


def test_a_raw_edits_line_renders_like_an_encoded_one(move):
    raw = embed_edits(MAP, (move,), __version__, raw=True)
    assert raw.rstrip().splitlines()[-1].startswith('%%metro edits: {"version":1,')
    assert prepare_graph(raw).hand_edits == (move,)
    assert _station(raw, "n4") == _station(embed_edits(MAP, (move,), __version__), "n4")


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ("H4sIAAAA", "expected 'v<version>.<data>'"),
        ("v2.H4sIAAAA", "unsupported edits version '2'"),
        ("v1.!!!not-base64", "unreadable"),
        ("v1." + base64.urlsafe_b64encode(b"plain").decode(), "unreadable"),
        (_payload({"edits": "nope"}), "not a changeset"),
        (_payload([1, 2]), "not a changeset"),
        ('{"version": 2, "edits": []}', "unsupported edits version 2"),
        ('{"edits": []}', "unsupported edits version None"),
        ('{"version": 1, "edits": {}}', "not a changeset"),
        ("{not json", "edits JSON is unreadable"),
    ],
)
def test_an_unreadable_payload_raises_a_format_error(payload, message):
    with pytest.raises(EditsFormatError, match=message):
        decode_edits(payload)


def test_a_payload_that_inflates_past_the_cap_is_refused():
    bomb = _payload({"edits": [], "pad": "x" * (MAX_DECODED_BYTES + 1)})
    with pytest.raises(EditsFormatError, match="too large"):
        decode_edits(bomb)


# --------------------------------------------------------------------------
# the line in the source


def test_embedding_appends_one_line_and_replaces_an_old_one(move):
    once = embed_edits(MAP, (move,), __version__)
    assert once.startswith(MAP.rstrip() + "\n\n%%metro edits: v1.")
    assert once.endswith("\n")
    assert once.count("%%metro edits:") == 1
    assert embed_edits(once, (move,), __version__) == once
    assert strip_embedded_edits(once) == MAP


def test_embedding_no_edits_removes_the_line(edited_map):
    assert embed_edits(edited_map, (), __version__) == MAP


def test_the_last_edits_line_is_the_payload(edited_map, move):
    payload = embedded_edits_payload(edited_map)
    assert payload is not None and decode_edits(payload).edits == (move,)
    assert embedded_edits_payload(MAP) is None


def test_the_parser_reads_the_edits_line(edited_map, move):
    assert prepare_graph(edited_map).hand_edits == (move,)
    assert prepare_graph(MAP).hand_edits == ()


def test_an_unreadable_edits_line_is_warned_about_and_ignored():
    with pytest.warns(UserWarning, match="ignoring the hand edits"):
        graph = prepare_graph(MAP + "%%metro edits: v1.garbage\n")
    assert graph.hand_edits == ()


def test_the_last_edits_line_wins(edited_map, move):
    first = embed_edits(MAP, (MoveStationEdit("n1", (0, 0), (1, 1)),), __version__)
    both = first + embed_edits("", (move,), __version__).lstrip()
    assert prepare_graph(both).hand_edits == (move,)


# --------------------------------------------------------------------------
# rendering applies them without being asked


def test_a_render_applies_the_maps_own_edits(edited_map, n4):
    assert _station(MAP, "n4") == (n4["x"], n4["y"])
    assert _station(edited_map, "n4") == pytest.approx((n4["x"], n4["y"] + 40))


def test_an_empty_changeset_draws_the_engines_layout(edited_map, n4):
    assert _station(edited_map, "n4", edits=()) == (n4["x"], n4["y"])


def test_edits_passed_by_the_caller_replace_the_maps_own(edited_map, n4):
    other = MoveStationEdit("n4", (n4["x"], n4["y"]), (n4["x"], n4["y"] - 40))
    assert _station(edited_map, "n4", edits=(other,)) == pytest.approx(
        (n4["x"], n4["y"] - 40)
    )


def test_render_svg_applies_the_maps_edits_unless_given_none(edited_map):
    graph = prepare_graph(edited_map)
    theme = resolve_theme(graph, None)
    plain = render_svg(prepare_graph(MAP), resolve_theme(graph, None))
    assert render_svg(graph, theme) != plain
    assert render_svg(graph, theme, edits=()) == render_svg(prepare_graph(MAP), theme)


def test_the_playground_engine_plan_ignores_the_maps_edits(edited_map, n4):
    graph = prepare_graph(edited_map)
    plan = editable_engine_plan(graph, resolve_theme(graph, None))
    node = snapshot_geometry(plan)["stations"]["n4"]
    assert (node["x"], node["y"]) == (n4["x"], n4["y"])


def test_the_example_saved_by_the_playground_renders_its_edits():
    source = (EXAMPLES / "hand_edits.mmd").read_text()
    graph = prepare_graph(source)
    edits = {e.op: e for e in graph.hand_edits}
    assert {"move_section", "move_legend", "fit_canvas"} <= set(edits)
    result = render_graph_result(graph, resolve_theme(graph, None), RenderConfig())
    assert result.edit_report is not None and not result.edit_report.skipped
    drawn = snapshot_geometry(result.plan)
    section = edits["move_section"]
    drop = section.after[1] - section.before[1]
    stations = drawn["stations"]
    assert stations["multiqc"]["y"] - stations["trim"]["y"] == pytest.approx(drop)
    # The fitted canvas shifts every drawn position by the same offset.
    shift = (
        drawn["sections"][section.section]["bbox"]["x"] - section.after[0],
        drawn["sections"][section.section]["bbox"]["y"] - section.after[1],
    )
    legend = drawn["legends"]["legend"]
    expected = edits["move_legend"].after
    assert (legend["x"] - shift[0], legend["y"] - shift[1]) == pytest.approx(expected)


# --------------------------------------------------------------------------
# CLI


def _write(tmp_path: Path, text: str, name: str = "map.mmd") -> Path:
    path = tmp_path / name
    path.write_text(text)
    return path


def test_cli_render_applies_the_maps_own_edits(tmp_path, edited_map):
    plain, edited = tmp_path / "plain.svg", tmp_path / "edited.svg"
    runner = CliRunner()
    for source, out in ((MAP, plain), (edited_map, edited)):
        mmd = _write(tmp_path, source)
        result = runner.invoke(cli, ["render", str(mmd), "-o", str(out)])
        assert result.exit_code == 0, result.output
    assert plain.read_text() != edited.read_text()


def test_cli_render_no_edits_draws_the_engines_layout(tmp_path, edited_map):
    plain, bare = tmp_path / "plain.svg", tmp_path / "bare.svg"
    runner = CliRunner()
    for source, out, flags in ((MAP, plain, []), (edited_map, bare, ["--no-edits"])):
        mmd = _write(tmp_path, source)
        result = runner.invoke(cli, ["render", str(mmd), "-o", str(out), *flags])
        assert result.exit_code == 0, result.output
    assert plain.read_text() == bare.read_text()


def test_cli_render_no_edits_refuses_an_edits_file(tmp_path, edited_map, move):
    mmd = _write(tmp_path, edited_map)
    edits = tmp_path / "map.edits.json"
    edits.write_text(json.dumps({"edits": [edit_to_json(move)]}))
    result = CliRunner().invoke(
        cli, ["render", str(mmd), "--edits", str(edits), "--no-edits"]
    )
    assert result.exit_code != 0
    assert "--no-edits" in result.output


def test_render_many_no_edits_draws_the_engines_layout(tmp_path, edited_map):
    plain, bare = tmp_path / "plain.svg", tmp_path / "bare.svg"
    jobs = [
        {"input": str(_write(tmp_path, MAP, "plain.mmd")), "output": str(plain)},
        {
            "input": str(_write(tmp_path, edited_map, "edited.mmd")),
            "output": str(bare),
            "no_edits": True,
        },
    ]
    manifest = tmp_path / "jobs.json"
    manifest.write_text(json.dumps(jobs))
    result = CliRunner().invoke(cli, ["render-many", str(manifest)])
    assert result.exit_code == 0, result.output
    assert plain.read_text() == bare.read_text()


def test_cli_check_edits_reads_the_maps_edits_line(tmp_path, edited_map):
    mmd = _write(tmp_path, edited_map)
    result = CliRunner().invoke(cli, ["check-edits", str(mmd), "--json"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.output[result.output.index("{") :])
    assert report["total"] == 1
    assert report["edits_nf_metro_version"] == __version__
    assert report["checks"][0]["distance"] == pytest.approx(40, abs=1)


def test_cli_check_edits_needs_an_edits_line(tmp_path):
    mmd = _write(tmp_path, MAP)
    result = CliRunner().invoke(cli, ["check-edits", str(mmd)])
    assert result.exit_code != 0
    assert "no %%metro edits: line" in result.output


def test_cli_info_counts_the_maps_edits(tmp_path, edited_map):
    mmd = _write(tmp_path, edited_map)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        text = CliRunner().invoke(cli, ["info", str(mmd)]).output
        data = CliRunner().invoke(cli, ["info", str(mmd), "--json"]).output
    assert "hand_edits: 1" in text
    info = json.loads(data[data.index("{") :])
    assert info["hand_edits"] == [{"op": "move_station", "target": "n4"}]


def test_cli_render_with_an_edits_report_of_the_same_map_does_not_warn(
    tmp_path, edited_map, move
):
    report = EditsDocument(source=MAP, nf_metro_version=__version__, edits=(move,))
    mmd = _write(tmp_path, edited_map)
    edits = _write(tmp_path, report.dumps(), "map.edits.json")
    result = CliRunner().invoke(
        cli, ["render", str(mmd), "--edits", str(edits), "-o", str(tmp_path / "o.svg")]
    )
    assert result.exit_code == 0, result.output
    assert "different version" not in result.output


def test_cli_check_edits_measures_the_map_without_its_edits_line(tmp_path, edited_map):
    mmd = _write(tmp_path, edited_map)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        result = CliRunner().invoke(cli, ["check-edits", str(mmd)])
    assert result.exit_code == 0, result.output
