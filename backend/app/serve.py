"""Local single-process entry point with validated API_PORT."""
import sys

import uvicorn

from app.config import ConfigurationError, load_settings


def main():
    try:
        settings = load_settings()
    except ConfigurationError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    uvicorn.run("app.main:create_app", factory=True, host="127.0.0.1",
                port=settings.api_port, workers=1, proxy_headers=False, access_log=False,
                # Uvicorn >=0.36 uses a loop factory instead of the global policy.
                loop="asyncio:SelectorEventLoop" if sys.platform == "win32" else "asyncio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
