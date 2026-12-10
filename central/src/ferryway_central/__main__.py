"""Entry point: run the central with uvicorn."""

import uvicorn


def main() -> None:
    uvicorn.run("ferryway_central.app:create_app", factory=True, host="0.0.0.0", port=8080)  # noqa: S104


if __name__ == "__main__":
    main()
