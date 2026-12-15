"""Real loopback FastAPI fixture with an in-memory browser for the Node RPC client."""
from contextlib import contextmanager
import json
import os
import socket
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread

import uvicorn

from boss_service.browser.account_store import AccountStore
from boss_service.local_api import create_app
from boss_service.protocol import AgentError


@contextmanager
def browser(store, key):
    class Browser:
        profile_ready = False

        def is_alive(self):
            return True

        def wait_for_input(self):
            Event().wait(.01)
            return True

        def open_recruiter(self):
            pass

        def page_state(self):
            return 'trusted'

        def capture(self):
            raise AgentError('DESKTOP_LOGIN_INPUT_FORBIDDEN')

        def verify_login(self):
            return {'loginVerified': True, 'loginFeedback': {
                'state': 'ready', 'stage': 'authenticated', 'reason': 'Fixture verified'}}

    bench = Browser()
    bench.runner = bench
    yield bench
    bench.profile_ready = True


if __name__ == '__main__':
    with TemporaryDirectory() as directory, socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        app = create_app(token=os.environ['BOSS_LOCAL_API_TOKEN'], store=AccountStore(directory),
                         browser=browser, platform_only=True)
        server = uvicorn.Server(uvicorn.Config(app, log_level='error', access_log=False))

        def shutdown():
            sys.stdin.read()
            server.should_exit = True

        Thread(target=shutdown, daemon=True).start()
        print(json.dumps({'endpoint': 'http://127.0.0.1:' + str(listener.getsockname()[1])}), flush=True)
        server.run(sockets=[listener])
