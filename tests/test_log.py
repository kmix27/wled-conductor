"""Side-effect messages go to loggers; show_log() prints them."""

import logging

import pytest

from test_installation import FAKE_INSTALL, _oracle_ask, create_installation
from test_palette_propagation import STOPS, _installation
from wled_conductor import show_log

DEVICE = "wled_conductor.device"
INSTALLATION = "wled_conductor.installation"


def _records(caplog, logger):
    return [(r.levelno, r.getMessage()) for r in caplog.records if r.name == logger]


async def test_update_logs_the_command_it_sent_at_debug(fake_wled, caplog):
    install = await create_installation(FAKE_INSTALL)
    caplog.set_level(logging.DEBUG, logger="wled_conductor")
    await install.c0.bri(40).update()
    (level, msg), = _records(caplog, DEVICE)
    assert level == logging.DEBUG
    assert msg == f"{install.c0!r} ran command: {{'bri': 40}}"


async def test_summaries_and_progress_log_at_info(fake_wled, tmp_path, caplog):
    install = await create_installation(FAKE_INSTALL)
    caplog.set_level(logging.DEBUG, logger="wled_conductor")
    await install.sync_save("shimmer", id=5)
    await install.bisect_boundary("c0", seg_id=0, start=0, stop=50, ask=_oracle_ask(23))
    await install.bisect_boundary("c0", seg_id=0, start=0, stop=50, ask=lambda _p: "q")
    assert _records(caplog, INSTALLATION) == [
        (logging.INFO, "Saved 'main:shimmer' to preset id 5 on 2 controller(s): ['c0', 'c1']"),
        (logging.INFO, "c0[0] converged: idx=23"),
        (logging.INFO, "c0[0] bisect_boundary aborted"),
    ]

    caplog.clear()
    palettes = await _installation(fake_wled, tmp_path)
    await palettes.push_palette(STOPS, "dusk", targets=["c0"])
    assert _records(caplog, INSTALLATION) == [
        (logging.INFO, "Pushed Dusk to custom palette slot 0 (id 200) on 1 controller(s): ['c0']"),
    ]


async def _say_everything(fake_wled, tmp_path):
    install = await create_installation(FAKE_INSTALL)
    await install.c0.bri(40).update()
    await install.sync_save("shimmer", id=5)
    await install.bisect_boundary("c0", seg_id=0, start=0, stop=50, ask=_oracle_ask(23))
    palettes = await _installation(fake_wled, tmp_path)
    await palettes.push_palette(STOPS, "dusk", targets=["c0"])
    return install


async def test_nothing_prints_without_the_opt_in(fake_wled, tmp_path, capsys):
    await _say_everything(fake_wled, tmp_path)
    assert capsys.readouterr() == ("", "")


async def test_show_log_prints_the_same_lines_as_plain_text(fake_wled, tmp_path, capsys):
    show_log()
    show_log()  # twice is still one handler
    install = await _say_everything(fake_wled, tmp_path)
    out, err = capsys.readouterr()
    lines = out.splitlines()
    assert err == ""
    assert f"{install.c0!r} ran command: {{'bri': 40}}" in lines
    assert "Saved 'main:shimmer' to preset id 5 on 2 controller(s): ['c0', 'c1']" in lines
    assert "c0[0] converged: idx=23" in lines
    assert lines[-1] == "Pushed Dusk to custom palette slot 0 (id 200) on 1 controller(s): ['c0']"
    assert lines.count("c0[0] converged: idx=23") == 1
    # Fetch diagnostics sit below DEBUG, so the default shows only what changed.
    assert not any("_fetch_sequential" in line for line in lines)


async def test_show_log_at_trace_adds_the_fetch_diagnostics(fake_wled, tmp_path, capsys):
    from wled_conductor.log import TRACE

    show_log(TRACE)
    await _say_everything(fake_wled, tmp_path)
    assert "_fetch_sequential(" in capsys.readouterr().out


async def test_show_log_at_info_leaves_out_the_commands(fake_wled, tmp_path, capsys):
    show_log("INFO")
    await _say_everything(fake_wled, tmp_path)
    out = capsys.readouterr().out
    assert "ran command" not in out
    assert "converged: idx=23" in out and "Pushed Dusk" in out


async def test_show_log_none_turns_it_off(fake_wled, tmp_path, capsys):
    show_log()
    show_log(None)
    await _say_everything(fake_wled, tmp_path)
    assert capsys.readouterr() == ("", "")


def test_show_log_rejects_an_unknown_level():
    with pytest.raises(ValueError, match="LOUD"):
        show_log("LOUD")
