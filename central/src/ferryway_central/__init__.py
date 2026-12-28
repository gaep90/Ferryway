"""Ferryway central."""

import os

# Set in the published images (deploy/central/Dockerfile); 0.0.0 in every other build.
__version__ = os.environ.get("FERRYWAY_VERSION") or "0.0.0"
