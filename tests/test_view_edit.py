"""Editing a view's strokes in place: ViewEdit, with no server or page."""

import pytest

from wled_conductor.boundary_finder import BusIdentity
from wled_conductor.live_view import DraftLine, Drawing, EditChanged, Stroke, View, ViewBinding, ViewEdit
from wled_conductor.runs import Run

RUNS = [
    Run("p0", BusIdentity((16,)), "post", 0, 40, 0),
    Run("p0", BusIdentity((16,)), "beam", 40, 100, 0),
    Run("p1", BusIdentity((16,)), "post", 0, 40, 0),
    Run("p1", BusIdentity((16,)), "beam", 40, 100, 0),
]
POST, BEAM, POST1, BEAM1 = (r.id for r in RUNS)
VIEW = View([Stroke(POST, (0, 0), (0, 40)), Stroke(BEAM, (0, 40), (60, 40))])


def _edit():
    return ViewEdit(VIEW, RUNS)


def test_a_draft_starts_as_the_view_and_leaves_it_alone():
    edit = _edit()
    assert edit.lines == [DraftLine((0, 0), (0, 40), POST), DraftLine((0, 40), (60, 40), BEAM)]
    assert edit.view().to_json() == VIEW.to_json()
    assert [r.id for r in edit.free_runs] == [POST1, BEAM1]
    assert edit.step == 0 and not edit.can_undo and not edit.can_redo
    edit.move(0, end=(5, 45))
    assert VIEW.strokes[0].end == (0, 40)  # the view itself isn't touched


def test_moving_ends_and_whole_lines():
    edit = _edit()
    edit.move(1, start=(1, 41), step=0)
    assert edit.lines[1] == DraftLine((1.0, 41.0), (60, 40), BEAM)
    edit.move(1, start=(10, 10), end=(20, 10), step=1)
    assert edit.view().strokes[1] == Stroke(BEAM, (10.0, 10.0), (20.0, 10.0))
    assert edit.step == 2
    with pytest.raises(ValueError, match="different points"):
        edit.move(1, end=(10, 10))
    with pytest.raises(ValueError, match="no line 5"):
        edit.move(5, end=(1, 1))
    with pytest.raises(ValueError, match="finite"):
        edit.move(0, end=(float("nan"), 1))
    with pytest.raises(ValueError, match="finite"):
        edit.move(0, end=(1, True))
    assert edit.step == 2  # refused edits change nothing


def test_adding_lines_with_and_without_a_run():
    edit = _edit()
    assert edit.add((60, 0), (60, 40), POST1) == 2
    assert edit.add((60, 40), (120, 40)) == 3
    assert edit.unbound == [3]
    assert [s.run for s in edit.view().strokes] == [POST, BEAM, POST1]  # drawing order
    assert edit.drawing().lines == [((60.0, 40.0), (120.0, 40.0))]
    assert [r.id for r in edit.free_runs] == [BEAM1]
    with pytest.raises(ValueError, match="already line 2's"):
        edit.add((0, 0), (1, 1), POST1)
    with pytest.raises(ValueError, match="isn't a run"):
        edit.add((0, 0), (1, 1), "p9.pin0.post")


def test_assigning_reversing_and_removing():
    edit = _edit()
    edit.add((60, 40), (120, 40))
    edit.assign(2, BEAM1)
    assert edit.lines[2].run == BEAM1 and edit.unbound == []
    step = edit.step
    edit.assign(2, BEAM1)  # its own run again: nothing changes
    assert edit.step == step
    with pytest.raises(ValueError, match="already line 0's"):
        edit.assign(2, POST)
    edit.assign(0, None)  # unbound: its run is free again, its line stays
    assert edit.unbound == [0] and POST in [r.id for r in edit.free_runs]
    edit.assign(2, POST)  # a line can move to a freed run
    edit.reverse(1)
    assert edit.lines[1] == DraftLine((60, 40), (0, 40), BEAM)
    edit.remove(0)
    assert [line.run for line in edit.lines] == [BEAM, POST]


def test_undo_and_redo_step_through_every_change():
    edit = _edit()
    edit.move(0, end=(0, 50))
    edit.add((60, 0), (60, 40), POST1)
    edit.remove(1)
    assert [line.run for line in edit.lines] == [POST, POST1]
    assert edit.undo() and edit.undo()
    assert edit.lines[1].run == BEAM and len(edit.lines) == 2 and edit.lines[0].end == (0.0, 50.0)
    assert edit.redo()
    assert edit.lines[2].run == POST1
    edit.reverse(0)  # a new change drops what's left to redo
    assert not edit.can_redo and not edit.redo()
    while edit.undo():
        pass
    assert edit.view().to_json() == VIEW.to_json()
    assert edit.step == 10  # each change, undo and redo once; a refused one not at all


def test_an_edit_on_an_old_step_is_refused():
    edit = _edit()
    edit.move(0, end=(0, 50), step=0)
    with pytest.raises(EditChanged, match="step 0 -> 1"):
        edit.remove(0, step=0)
    with pytest.raises(EditChanged):
        edit.undo(step=0)
    assert len(edit.lines) == 2 and edit.step == 1
    assert isinstance(EditChanged("x"), ValueError)


def test_a_stroke_on_a_run_that_is_gone_keeps_its_line_with_no_run():
    view = View([*VIEW.strokes, Stroke("p0.pin16.old", (5, 5), (9, 9))])
    edit = ViewEdit(view, RUNS, lines=[((1, 2), (3, 4))])
    assert edit.dropped == ["p0.pin16.old"]
    assert edit.unbound == [2, 3] and edit.lines[2] == DraftLine((5, 5), (9, 9))
    assert [s.run for s in edit.view().strokes] == [POST, BEAM]


def test_problems_name_what_the_view_leaves_out():
    edit = _edit()
    assert edit.problems() == ["runs not in the view: none of p1's 2"]
    edit.add((60, 0), (60, 40), POST1)
    edit.add((0, 0), (9, 9))
    assert edit.problems() == ["lines with no run, so not in the view: [3]", f"runs not in the view: {BEAM1}"]
    edit.assign(3, BEAM1)
    assert edit.problems() == []
    gone = ViewEdit(View([Stroke("p0.pin16.old", (5, 5), (9, 9))]), RUNS[:1], lines=[])
    assert gone.problems()[-1].startswith("no longer runs") and "p0.pin16.old" in gone.problems()[-1]


def test_a_binding_keeps_strokes_already_placed():
    kept = list(VIEW.strokes)
    binding = ViewBinding(Drawing([((60, 0), (60, 40))]), RUNS[2:], kept=kept)
    assert binding.view().to_json() == VIEW.to_json()
    binding.bind(0, 1)
    assert [s.run for s in binding.view().strokes] == [POST, BEAM, POST1]
    assert binding.view().strokes[2] == Stroke(POST1, (60, 40), (60, 0))
