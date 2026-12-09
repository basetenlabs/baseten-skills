# Blaxel to Baseten Sandboxes migration evaluations and tests

This directory holds the offline unit test suite and live end-to-end scenario matrix for the
[`blaxel-migrate-to-baseten` skill](../../skills/blaxel-migrate-to-baseten/). Agent prompt and assertion definitions
live alongside the skill at [`skills/blaxel-migrate-to-baseten/evals/evals.json`](../../skills/blaxel-migrate-to-baseten/evals/evals.json).

## Offline unit tests

Run the full offline suite from the repository root (Python 3 standard library only, no network calls):

```sh
python3 evals/blaxel-migrate-to-baseten/test_preflight.py -v
```

The 46 tests cover read-only Blaxel API enforcement, static code/YAML/Dockerfile/IDE/MCP/CLI scanning, live workspace
inspection logic, migration plan generation, secret redaction, archive verification, and error sanitization.

## Live end-to-end scenario matrix

`evals/blaxel-migrate-to-baseten/scenario_matrix.py` exercises 17 end-to-end scenarios (`S01` through `S17`) against
fresh throwaway Blaxel workspaces and Baseten Sandboxes, cleaning up created resources afterward. Run a scenario from
the repository root with `BASETEN_API_KEY` and either `BL_WORKSPACE` + `BL_API_KEY` (or `BL_TOKEN`) or
`--login-workspace`:

```sh
python3 evals/blaxel-migrate-to-baseten/scenario_matrix.py S01 /tmp/blaxel-migration-runs --login-workspace <WORKSPACE>
```

## Agent evaluation status

No dated with-skill vs. baseline agent evaluation report has been committed under `evals/blaxel-migrate-to-baseten/results/` yet. When adding a dated agent sweep against `skills/blaxel-migrate-to-baseten/evals/evals.json`, follow the [contribution guidelines](../../CONTRIBUTING.md).
