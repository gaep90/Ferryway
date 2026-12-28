# Publishing the images

- Two images on GitHub's registry: `ghcr.io/gaep90/ferryway-central` and
  `ghcr.io/gaep90/ferryway-agent`, for amd64 and arm64.
- Published only by `.github/workflows/images.yml`, when a tag `vX.Y.Z` is pushed. No other
  event publishes anything. The tag must be on a commit whose `ci` run on `main` is green.
- Each architecture is built on its own runner, the central is started once and must answer
  `/healthz`, then the two are joined under `X.Y.Z` and `latest`.
- The published central proposes the agent image of its own version in the enrolment command
  (`FERRYWAY_AGENT_IMAGE`, set at build time). A value saved in Node settings still wins. Images
  built with `./dev images` keep `ferryway-agent:dev`.
- A package made by the first run is private: the owner makes it public once, in its settings.
- Not done: signatures and SBOMs.
