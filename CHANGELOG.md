# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Types of changes:
- `Added`: for new features.
- `Improved`: for improvements to existing functionality.
- `Deprecated`: for soon-to-be removed features.
- `Removed`: for now removed features.
- `Fixed`: for any bug fixes.
- `Dependencies`: for updates to external libraries or packages.

## Unreleased

### Added
- Added support for Python 3.15. Releases now publish CPython 3.15 wheels for Linux x86_64, macOS x86_64 and arm64, and Windows x86_64 ([#489](https://github.com/qBraid/pyqasm/pull/489), [#488](https://github.com/qBraid/pyqasm/issues/488)).

### Improved / Modified
- `validate()` and `unroll()` take about 40% less time for a circuit of 3,000 gates, and `depth()` about 60% less. `copy()`, which every operation with `in_place=False` calls, takes about 70% less ([#513](https://github.com/qBraid/pyqasm/pull/513)).

- `loads()` and `load()` are faster on circuits of plain gate, `measure`, `reset` and `barrier` lines. pyqasm builds the nodes of those lines straight from the text and leaves the rest to the `openqasm3` parser. The program it returns is the same, source spans included. Errors are the same too, except where a limit of Python itself, such as the recursion limit, ended the parse. This works with `openqasm3` 1.0.0 to 1.0.2; with any other release pyqasm calls `openqasm3.parse` as before ([#513](https://github.com/qBraid/pyqasm/pull/513)).

### Deprecated

### Removed
- Dropped support for Python 3.10, which reached end of life in October 2026. pyqasm now requires Python 3.11 or later, and releases no longer publish 3.10 wheels. The CI lock files in `.github/requirements/` are recompiled for Python 3.11 with the same pins ([#489](https://github.com/qBraid/pyqasm/pull/489), [#488](https://github.com/qBraid/pyqasm/issues/488)).

### Fixed
- `unroll()` accepts `inv @` on a custom gate whose body contains `nop`, and keeps each `nop` in the inverted body. Before, it raised `ValidationError: Unsupported / undeclared QASM operation: nop` ([#485](https://github.com/qBraid/pyqasm/pull/485), [#477](https://github.com/qBraid/pyqasm/issues/477)).
- `publish-lab-env.yml` files a publish request before it approves the environment. Since qBraid/qbraid-api#1334 the server approves only an environment with an open request, so every run failed at approve with `Environment must have status REQUESTED or PENDING to publish`. The request counts toward the API key owner's publish quota and notifies the platform admins ([#491](https://github.com/qBraid/pyqasm/pull/491), [#490](https://github.com/qBraid/pyqasm/issues/490)).

### Dependencies
- Bumped `ossf/scorecard-action` from 2.5.0 to 2.6.0 ([#494](https://github.com/qBraid/pyqasm/pull/494)).
- Bumped `github/codeql-action/upload-sarif` from 4.38.1 to 4.39.5 ([#497](https://github.com/qBraid/pyqasm/pull/497)).
- Raised the `sphinx-autodoc-typehints` upper bound in the `docs` extra from `<3.2` to `<3.7` ([#499](https://github.com/qBraid/pyqasm/pull/499)).
- Raised the `pillow` upper bound in the `test` and `visualization` extras from `<12.4.0` to `<13.1.0` ([#500](https://github.com/qBraid/pyqasm/pull/500)).
- Raised the `sphinx` upper bound in the `docs` extra from `<8.3.0` to `<9.1.0` ([#501](https://github.com/qBraid/pyqasm/pull/501)).

### Other

## Past Release Notes

Archive of changelog entries from previous releases:

- [v1.4.0](https://github.com/qBraid/pyqasm/releases/tag/v1.4.0)
- [v1.3.0](https://github.com/qBraid/pyqasm/releases/tag/v1.3.0)
- [v1.2.1](https://github.com/qBraid/pyqasm/releases/tag/v1.2.1)
- [v1.2.0](https://github.com/qBraid/pyqasm/releases/tag/v1.2.0)
- [v1.1.0](https://github.com/qBraid/pyqasm/releases/tag/v1.1.0)
- [v1.0.4](https://github.com/qBraid/pyqasm/releases/tag/v1.0.4)
- [v1.0.3](https://github.com/qBraid/pyqasm/releases/tag/v1.0.3)
- [v1.0.2](https://github.com/qBraid/pyqasm/releases/tag/v1.0.2)
- [v1.0.1](https://github.com/qBraid/pyqasm/releases/tag/v1.0.1)
- [v1.0.0](https://github.com/qBraid/pyqasm/releases/tag/v1.0.0)
- [v0.5.0](https://github.com/qBraid/pyqasm/releases/tag/v0.5.0)
- [v0.4.0](https://github.com/qBraid/pyqasm/releases/tag/v0.4.0)
- [v0.3.2](https://github.com/qBraid/pyqasm/releases/tag/v0.3.2)
- [v0.3.1](https://github.com/qBraid/pyqasm/releases/tag/v0.3.1)
- [v0.3.0](https://github.com/qBraid/pyqasm/releases/tag/v0.3.0)
- [v0.2.1](https://github.com/qBraid/pyqasm/releases/tag/v0.2.1)
- [v0.2.0](https://github.com/qBraid/pyqasm/releases/tag/v0.2.0)
- [v0.1.0](https://github.com/qBraid/pyqasm/releases/tag/v0.1.0)
- [v0.1.0-alpha](https://github.com/qBraid/pyqasm/releases/tag/v0.1.0-alpha)
- [v0.0.3](https://github.com/qBraid/pyqasm/releases/tag/v0.0.3)
- [v0.0.2](https://github.com/qBraid/pyqasm/releases/tag/v0.0.2)
- [v0.0.1](https://github.com/qBraid/pyqasm/releases/tag/v0.0.1)
