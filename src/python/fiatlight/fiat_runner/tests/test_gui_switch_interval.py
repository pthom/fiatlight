import sys

from fiatlight.fiat_runner.fiat_gui import _gui_switch_interval


def test_default_interval_is_lowered_during_the_run() -> None:
    previous = sys.getswitchinterval()
    sys.setswitchinterval(0.005)
    try:
        with _gui_switch_interval():
            assert sys.getswitchinterval() == 0.001
        assert sys.getswitchinterval() == 0.005
    finally:
        sys.setswitchinterval(previous)


def test_interval_set_by_the_user_is_kept() -> None:
    previous = sys.getswitchinterval()
    sys.setswitchinterval(0.002)
    try:
        with _gui_switch_interval():
            assert sys.getswitchinterval() == 0.002
        assert sys.getswitchinterval() == 0.002
    finally:
        sys.setswitchinterval(previous)
