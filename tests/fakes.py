from types import SimpleNamespace
from uuid import uuid4


def scope():
    return {**{key: str(uuid4()) for key in ('organizationId', 'ownerUserId', 'connectionId', 'sessionId')},
            'provider': 'boss', 'generation': 1}


class FakeDesktop:
    def __init__(self):
        self.calls = []
        self.closed = False
        self.confirmed = True
        self.fail_action = False
        self.allow_input = True
        self.image = (b'\xff\xd8test\xff\xd9', 1280, 800)

    def capture(self):
        return self.image

    def is_alive(self):
        return not self.closed

    def verify_login(self):
        return {'loginVerified': True}

    def login_input_allowed(self, action):
        return self.allow_input

    def act(self, action, permitted):
        if not permitted():
            raise RuntimeError('input denied')
        self.calls.append(action)
        if self.fail_action:
            raise RuntimeError('private input')

    def close(self):
        self.closed = self.confirmed
        return self.confirmed

    def login_surface(self):
        return SimpleNamespace(states=SimpleNamespace(), documents=lambda: [])

    inspection_surface = login_surface

    def publication_context(self):
        return SimpleNamespace()

    def paste_text(self, text, permitted):
        raise AssertionError('fixture does not allow external input')
