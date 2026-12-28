import threading

from weaveengine import parallel
from weaveengine.board import Board


def test_single_cpu_checkpoint_waits_for_validation_and_can_cancel():
    from weaveengine.bounded import SearchObserver, _empty
    import queue
    messages, stop, ack = queue.Queue(), threading.Event(), threading.Event()
    observer = SearchObserver(messages, stop, None, 100, 1, ack)
    finished = threading.Event()
    thread = threading.Thread(target=lambda: (observer.publish(_empty(Board.rectangle(5, 5))), finished.set()))
    thread.start()
    assert messages.get(timeout=1)[0] == "candidate"
    assert not finished.is_set()
    ack.set()
    thread.join(timeout=1)
    assert finished.is_set()
    failures = []
    def publish_until_cancelled():
        try:
            observer.publish(_empty(Board.rectangle(5, 5)))
        except parallel.Stopped:
            failures.append("cancelled")
    thread = threading.Thread(target=publish_until_cancelled)
    thread.start()
    assert messages.get(timeout=1)[0] == "candidate"
    stop.set()
    thread.join(timeout=1)
    assert failures == ["cancelled"] and not thread.is_alive()
