"""Run each suite in a separate process so Qt and platform stubs stay local."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory


def check(module):
    with TemporaryDirectory() as home:
        env = dict(os.environ, QT_QPA_PLATFORM='offscreen', HOME=home,
                   USERPROFILE=home, XDG_DATA_HOME=home, LOCALAPPDATA=home, XDG_CONFIG_HOME=home)
        result = subprocess.run([sys.executable, '-m', 'unittest', module], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        passed = result.returncode == 0 and 'Ran 0 tests' not in result.stdout
        summary = [line for line in result.stdout.splitlines() if line.startswith('Ran ')]
        print(module, ' '.join(summary) if passed and summary else result.stdout, flush=True)
        return passed


if __name__ == '__main__':
    names = {path.stem for path in Path(__file__).parent.glob('*.py') if not path.name.startswith('_')}
    if len(sys.argv) > 1:
        requested = set(sys.argv[1:])
        if not requested <= names:
            sys.exit('Available suites: ' + ', '.join(sorted(names)))
        names = requested
    suites = ['tests.' + name for name in sorted(names)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(check, suites))
    sys.exit(0 if results and all(results) else 1)
