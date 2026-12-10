"""FastAPI application factory."""

from fastapi import FastAPI

from ferryway_central import __version__


def create_app() -> FastAPI:
    app = FastAPI(title="Ferryway", version=__version__, docs_url=None, redoc_url=None)

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/v1/version")
    async def version() -> dict[str, str]:
        return {"version": __version__}

    return app
