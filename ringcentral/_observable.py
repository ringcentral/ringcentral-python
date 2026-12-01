import asyncio
from concurrent.futures import Future
from contextvars import ContextVar, copy_context
from threading import Lock
from weakref import WeakValueDictionary

from observable import EventNotFound, HandlerNotFound
from observable import Observable as UpstreamObservable


_callback_dispatch = ContextVar("_callback_dispatch", default=None)
_token_request_locks = WeakValueDictionary()
_token_request_locks_guard = Lock()


def _call_on_callback_loop(callback, *args, **kwargs):
    dispatch = _callback_dispatch.get()
    if dispatch is None:
        return callback(*args, **kwargs)
    return dispatch(callback, args, kwargs)


async def _offload_with_callbacks(operation):
    """Keep SDK callbacks on the loop when offloading synchronous token adapters."""
    loop = asyncio.get_running_loop()
    caller_context = copy_context()
    dispatch_lock = Lock()
    finished = False
    pending_callback = None

    def dispatch(callback, args, kwargs):
        nonlocal pending_callback
        result = Future()

        def invoke():
            if not result.set_running_or_notify_cancel():
                return
            try:
                result.set_result(callback(*args, **kwargs))
            except BaseException as error:
                result.set_exception(error)

        with dispatch_lock:
            if finished:
                raise asyncio.CancelledError
            pending_callback = result
            loop.call_soon_threadsafe(invoke, context=caller_context.copy())
        return result.result()

    def invoke_operation():
        token = _callback_dispatch.set(dispatch)
        try:
            return operation()
        finally:
            _callback_dispatch.reset(token)

    try:
        return await asyncio.to_thread(invoke_operation)
    finally:
        with dispatch_lock:
            finished = True
            if pending_callback is not None:
                pending_callback.cancel()


def _web_socket_token_lock(owner, login_generation=None):
    key = (asyncio.get_running_loop(), id(owner), login_generation)
    with _token_request_locks_guard:
        lock = _token_request_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _token_request_locks[key] = lock
    return lock


async def _offload_web_socket_token(owner, operation, *, login_generation=None, validate=None):
    """Keep a started synchronous token request alive through setup cancellation."""
    loop = asyncio.get_running_loop()
    lock = _web_socket_token_lock(owner, login_generation)

    def release_when_done(task):
        lock.release()
        if not task.cancelled():
            task.exception()

    # A queued setup can cancel before starting HTTP. Once started, a request
    # keeps its callback bridge and the lock until the result has been handled.
    await lock.acquire()
    if validate is not None:
        try:
            validate()
        except BaseException:
            lock.release()
            raise
    request = _offload_with_callbacks(operation)
    try:
        task = loop.create_task(request)
    except BaseException:
        request.close()
        lock.release()
        raise
    task.add_done_callback(release_when_done)
    await asyncio.wait((task,))
    result = task.result()
    if validate is not None:
        validate()
    return result


class Observable(UpstreamObservable):
    """Keep the SDK's callback behavior on observable 1.x."""

    @property
    def events(self):
        # Share the registry with upstream registration and removal.
        return self._events

    @events.setter
    def events(self, events):
        self._events = events

    def off(self, event=None, *handlers):
        try:
            super().off(event, *handlers)
        except EventNotFound as error:
            error.args = (error.event,)
            raise
        except HandlerNotFound as error:
            error.args = (error.event, error.handler)
            raise
        return True

    def once(self, event, *handlers):
        def register(*callbacks):
            def notify(*args, **kwargs):
                for callback in callbacks:
                    callback(*args, **kwargs)
                self.off(event, notify)

            return self.on(event, notify)

        if handlers:
            return register(*handlers)
        return lambda handler: register(handler)

    def trigger(self, event, *args, **kwargs):
        return _call_on_callback_loop(self._trigger_callbacks, event, *args, **kwargs)

    def _trigger_callbacks(self, event, *args, **kwargs):
        # Use the live list so a handler can remove callbacks pending in this dispatch.
        handlers = self.events.get(event)
        if not handlers:
            return False
        for handler in handlers:
            handler(*args, **kwargs)
        return True
