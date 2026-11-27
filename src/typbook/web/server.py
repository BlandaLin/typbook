import webbrowser
from collections.abc import Callable
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from threading import Thread

import uvicorn

from typbook.web.app import create_app


def serve(
    *,
    host: str,
    port: int,
    workspace: Path,
    db: Path | None,
    open_browser: bool,
    announce: Callable[[str], None],
) -> None:
    try:
        version("python-multipart")
    except PackageNotFoundError:
        raise ModuleNotFoundError("python-multipart is required", name="python_multipart") from None
    app = create_app(workspace=workspace, db=db)
    url = f"http://{host}:{port}/?token={app.state.session_token}"

    class WorkbenchServer(uvicorn.Server):
        async def startup(self, sockets=None) -> None:
            await super().startup(sockets=sockets)
            if self.started:
                announce(url)
                if open_browser:
                    Thread(target=webbrowser.open, args=(url,), daemon=True).start()

    config = uvicorn.Config(
        app, host=host, port=port, access_log=False, proxy_headers=False,
        timeout_graceful_shutdown=3,
    )
    WorkbenchServer(config).run()
