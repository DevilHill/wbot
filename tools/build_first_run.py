"""Build the downloadable greeting flow with the SDK from this release."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import venv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.assistant.version import VERSION


def build_demo(wheelhouse, output_dir):
    example = ROOT / 'examples' / 'assistant-demo'
    manifest = json.loads((example / 'wbot.json').read_text(encoding='utf-8'))
    manifest['version'] = VERSION
    output_dir.mkdir(parents=True, exist_ok=True)
    archive = output_dir.resolve() / f"{manifest['name']}-{VERSION}.wbot.zip"
    with tempfile.TemporaryDirectory(prefix='wbot-demo-') as directory:
        project = Path(directory)
        (project / 'wbot.json').write_text(json.dumps(manifest, ensure_ascii=False), encoding='utf-8')
        shutil.copyfile(example / 'main.py', project / 'main.py')
        venv.EnvBuilder(with_pip=False).create(project / '.venv')
        python = project / '.venv' / 'Scripts' / 'python.exe'
        subprocess.run([sys.executable, '-m', 'pip', '--python', str(python), 'install',
                        '--no-index', '--find-links', str(wheelhouse.resolve()), 'wbot'], check=True)
        subprocess.run([str(python), '-X', 'utf8', str(ROOT / 'app' / 'automation_package.py'),
                        'build', str(project), '--with-runtime', '--output', str(archive)],
                       stdout=subprocess.DEVNULL, check=True)
    return archive


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('wheelhouse', type=Path, help='Directory prepared by pip wheel .')
    parser.add_argument('output_dir', type=Path)
    args = parser.parse_args()
    print(build_demo(args.wheelhouse, args.output_dir))
