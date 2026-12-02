import fiatlight as fl


class _Counter:
    """Counts up to n; clicks its own node's Stop button (as the user would) at STOP_AT."""

    STOP_AT = 5
    function_with_gui: fl.FunctionWithGui

    def count(self, n: int = 100) -> int:
        for i in range(n):
            if i == self.STOP_AT:
                self.function_with_gui.set_async_stop_requested(True)
            if fl.stop_requested():
                return i
        return n


def _invoke(function_with_gui: fl.FunctionWithGui) -> object:
    function_with_gui.set_dirty()
    function_with_gui.invoke()
    return function_with_gui.output(0).value


def test_stop_requested_outside_a_function() -> None:
    assert not fl.stop_requested()


def test_stop_a_bound_method() -> None:
    counter = _Counter()
    counter.function_with_gui = fl.FunctionWithGui(counter.count)
    assert _invoke(counter.function_with_gui) == _Counter.STOP_AT
    assert not fl.stop_requested()


def test_stop_is_per_node_and_cleared_at_each_call() -> None:
    def count(n: int = 100) -> int:
        for i in range(n):
            if fl.stop_requested():
                return i
        return n

    node_a = fl.FunctionWithGui(count)
    node_b = fl.FunctionWithGui(count)
    node_a.set_async_stop_requested(True)  # a Stop left over from a previous run
    assert not node_b.async_stop_requested
    assert _invoke(node_a) == 100


def test_stop_still_sets_the_function_attribute() -> None:
    def f(x: int = 1) -> int:
        return x

    f_gui = fl.FunctionWithGui(f)
    f_gui.set_async_stop_requested(True)
    assert fl.get_fiat_attribute(f, "invoke_async_shall_stop", False)
