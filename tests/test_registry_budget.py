"""The compatibility CLI must work without a sibling checkout in backend CI."""
from pathlib import Path
import runpy
import shutil
import subprocess
import sys

import pytest

SOURCE = Path(__file__).parents[1] / 'ops/registry_budget.py'


def checkout(tmp_path, include_canonical):
    shim = tmp_path / 'liv_ay_backend/ops/registry_budget.py'
    shim.parent.mkdir(parents=True)
    shutil.copyfile(SOURCE, shim)
    canonical = tmp_path / 'chofam-deploy/gcp/registry_budget.py'
    if include_canonical:
        canonical.parent.mkdir(parents=True)
        canonical.write_text(
            'from pathlib import Path\n'
            'import sys\n'
            'FREE_BYTES = 536870912\n'
            'def main():\n'
            '    Path(__file__).with_suffix(".called").write_text("called")\n'
            '    print("canonical tool", *sys.argv[1:])\n'
            '    return 0\n', encoding='utf-8')
    return shim, canonical


def test_missing_operations_checkout_fails_explicitly(tmp_path):
    shim, _ = checkout(tmp_path, include_canonical=False)
    with pytest.raises(RuntimeError, match='chofam-deploy/gcp/registry_budget.py is required'):
        runpy.run_path(str(shim))


def test_import_delegates_without_running_cleanup(tmp_path):
    shim, canonical = checkout(tmp_path, include_canonical=True)
    exported = runpy.run_path(str(shim))
    assert exported['FREE_BYTES'] == 536870912
    assert callable(exported['main'])
    assert not canonical.with_suffix('.called').exists()


def test_cli_executes_the_canonical_entrypoint(tmp_path):
    shim, canonical = checkout(tmp_path, include_canonical=True)
    result = subprocess.run([sys.executable, str(shim), '--help'],
                            capture_output=True, text=True, check=True)
    assert 'canonical tool --help' in result.stdout
    assert canonical.with_suffix('.called').read_text() == 'called'
