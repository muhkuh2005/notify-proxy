"""Coverage for child interpreters started by tests.

Child processes are not measured by pytest-cov on their own. When coverage is
active in this process, `coverage_env` points the child at a generated rcfile
via ``COVERAGE_PROCESS_START`` (honoured by coverage's ``a1_coverage.pth``); the
child writes a parallel data file next to ours and pytest-cov combines it at the
end of the run. Without ``--cov`` nothing extra is written.
"""
import os
import textwrap

import coverage


def coverage_env(tmp_path) -> dict:
    """Env that makes a child interpreter record coverage into our data set."""
    current = coverage.Coverage.current()
    if current is None:
        return {}
    rcfile = tmp_path / "child-coverage.rc"
    rcfile.write_text(textwrap.dedent(f"""\
        [run]
        source = app
        branch = {current.config.branch}
        parallel = true
        data_file = {os.path.abspath(current.config.data_file)}
    """))
    return {"COVERAGE_PROCESS_START": str(rcfile)}
