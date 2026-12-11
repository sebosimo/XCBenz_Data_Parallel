# Repository Map For Agents

This repository is `sebosimo/XCBenz_Data_Parallel`, the public XCBenz forecast
fetch, export, and publication repository.

Related repositories:

- `sebosimo/XCBenz_Web`: static Vite/React frontend for `https://xcbenz.com`.
- `sebosimo/XCBenz_Temps`: private legacy Streamlit backup/reference only.

## Production Ownership

- The Weather Server coordinator polls MeteoSwiss and is the primary
  publisher of browser-ready artifacts to
  `https://data.xcbenz.com/web_exports/`.
- Infomaniak is the production data source of truth.
- The Hetzner weather server checks the public manifest every 30 minutes and
  dispatches GitHub Actions only after two consecutive stale observations of
  the same complete CH1/CH2 source pair.
- GitHub Actions retains an independent six-hour schedule as a final recovery
  layer and rechecks the live manifest before heavy work.
- GitHub Actions is the only writer of the generated `data-web` branch. Direct
  server publishers must keep `XCBENZ_PUSH_DATA_BRANCH=false`. The coding-server
  primary forecast timer is inactive; that server runs greenfield live data.

The runner and poller retain their historical `coding_server` filenames, but
production invokes them from the weather-server image
(`deploy/weather-server/Dockerfile` and `run_forecast.sh`). Server operations
docs live in the private `sebosimo/Hetzner_Server` repo under `forecast-ops/`;
keep server paths, hostnames and runbooks out of this public repository.

Rules of thumb:

- Production fetcher, `locations.json`, manifest, cache layout, direct web
  exports, and publication safety changes belong here.
- UI and rendering changes belong in `XCBenz_Web`.
- If a change affects both generated data and app reading or display, update
  both repositories together.
- Keep private app code and thermal-model code out of this public repository.
- Do not manually force-push `main` or `data-web`.
- Preserve the shared remote publish lock, downgrade guard, atomic swap, and
  remote validation on every production publication path.
- Commit and push changes to `main` before building or deploying any production
  forecast or thermal-publisher image, and include the short Git SHA in the
  Docker image tag.

## Tests

Run `TEST_TMPDIR=/tmp python -m unittest discover -s tests -v` in the project
environment. Write tests as `unittest.TestCase` methods; this runner does not
discover standalone pytest-style functions. Publication tests execute the
real shell script with local fake transports and temporary export trees.
