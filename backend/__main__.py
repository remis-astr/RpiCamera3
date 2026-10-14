from __future__ import annotations

import uvicorn

from backend.config import load_config


def main() -> None:
    cfg = load_config()
    uvicorn.run(
        "backend.api.app:app",
        host=cfg["api"]["host"],
        port=cfg["api"]["port"],
        reload=False,
    )


if __name__ == "__main__":
    main()
