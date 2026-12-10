"""Entry point: run the central with uvicorn."""

import uvicorn

from ferryway_central.config import Settings


def main() -> None:
    settings = Settings()
    uvicorn.run(
        "ferryway_central.app:create_app",
        factory=True,
        host=settings.listen_host,
        port=settings.listen_port,
        proxy_headers=False,  # the app applies FERRYWAY_TRUSTED_PROXIES itself
    )


if __name__ == "__main__":
    main()
