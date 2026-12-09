import sys
p = sys.argv[1]
s = open(p).read()
if "_StartupHook" in s:
    print("server.py already patched"); sys.exit(0)
hook = '''class _StartupHook:
    """HUBLONG1205: run dispatcher recovery once the event loop is up."""

    def __init__(self, app, on_start):
        self.app = app
        self.on_start = on_start
        self._fired = False

    async def __call__(self, scope, receive, send):
        if not self._fired:
            self._fired = True
            import asyncio as _asyncio
            _asyncio.get_running_loop().create_task(self.on_start())
        await self.app(scope, receive, send)


def create_app() -> ASGIApp:'''
assert s.count("def create_app() -> ASGIApp:") == 1
s = s.replace("def create_app() -> ASGIApp:", hook, 1)
old = "    return HubAuthMiddleware(starlette_app, token=token)"
assert s.count(old) == 1
s = s.replace(old, "    return _StartupHook(HubAuthMiddleware(starlette_app, token=token), dispatcher.startup)")
old2 = '''        dispatch_info: dict[str, Any] = {"dispatched": False}
        if body.get("auto_dispatch", True):'''
if s.count(old2) == 1:
    s = s.replace(old2, '''        dispatcher.set_eta(int(task["id"]), float(body.get("eta_minutes") or 0))
''' + old2)
open(p, "w").write(s)
print("server.py patched")
