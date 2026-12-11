# Contributing to OctoPTZ

Thank you for your interest in contributing to OctoPTZ! Contributions of every size are welcome.

## Ways to Contribute

- **Camera reports.** These are the most useful contribution right now. Use the [camera report template](../../issues/new?template=camera_report.md); it moves a model from *expected* to *verified* in [docs/compatibility.md](docs/compatibility.md).
- Report bugs or request features through [GitHub Issues](../../issues).
- Write a driver for a new camera protocol ([guide](docs/developer/drivers.md)).
- Improve the documentation or translations.

## Development Setup

```bash
git clone https://github.com/maxhayim/OctoPrint-OctoPTZ.git
cd OctoPrint-OctoPTZ
python -m venv .venv && . .venv/bin/activate
pip install -e ".[develop,tracking]"
pytest -q -m "not integration"     # fast unit tests
pytest -q                          # everything; needs ffmpeg and mediamtx on PATH
```

To try it in a real OctoPrint: `octoprint serve --basedir /tmp/op-dev` and enable the virtual printer under Settings → Virtual Printer.

## Code Style

- Follow **PEP 8** with a line length of 120; run `flake8 octoprint_octoptz tests` (configured in `.flake8`).
- Keep OctoPrint's printer thread free: no blocking I/O in hooks or event handlers.
- Never import OpenCV or numpy into OctoPrint's process; use the vision worker.
- Run external programs with argument lists, never shell strings built from user input.
- No secrets in logs, exceptions, URLs shown to users or test fixtures.

## Branches

- **`main` always holds the latest release.** The OctoPrint Plugin Repository installs OctoPTZ from `main.zip`, so nothing unreleased goes there.
- **`develop`** is where work happens. At each release, `develop` is merged into `main`, then the release is tagged on `main`.

## Pull Request Guidelines

1. **Fork** the repository.
2. Create a branch from `develop`: `git checkout -b feature/my-change develop`, and open the pull request against `develop`.
3. Add or update tests, and run `pytest`.
4. Update `CHANGELOG.md` under *Unreleased*.
5. Open a pull request describing what changed and how you tested it. Say whether you tested on real hardware, and which.

## Honesty about testing

Don't mark a camera ✅ verified, or a protocol as tested, unless it actually ran against that hardware or client. Simulated and unit-tested features are marked as such.

## Community

By contributing you agree to follow the [Code of Conduct](CODE_OF_CONDUCT.md).
