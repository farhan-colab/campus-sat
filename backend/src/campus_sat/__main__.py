"""Dev server entrypoint: `python -m campus_sat`.

Serves the dev app (FakeIB over the dev fixture, Registrar actor, configured
database) on port 8000 so the frontend dev proxy has an API to talk to.
"""

from __future__ import annotations

import uvicorn

from campus_sat.main import build_dev_app


def main() -> None:
    uvicorn.run(build_dev_app(), host="127.0.0.1", port=8000)


if __name__ == "__main__":
    main()
