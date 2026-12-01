from observable import EventNotFound, HandlerNotFound
from observable import Observable as UpstreamObservable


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
        # Use the live list so a handler can remove callbacks pending in this dispatch.
        handlers = self.events.get(event)
        if not handlers:
            return False
        for handler in handlers:
            handler(*args, **kwargs)
        return True
