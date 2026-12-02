"""Run the exact release asset with the packaged Assistant Python in isolated mode."""
from pathlib import Path
import sys
import tempfile
import time

from app.assistant.execution import ExecutionService


def verify(archive):
    with tempfile.TemporaryDirectory(prefix='wbot-first-run-') as state:
        service = ExecutionService(state)
        try:
            package = service.install_package(archive)
            manifest = package['manifest']
            expected_name = f"assistant-demo-{manifest['version']}.wbot.zip"
            if archive.name != expected_name or manifest['name'] != 'assistant-demo' or manifest['schemaVersion'] != 2:
                raise ValueError(f'Unexpected example package: {archive.name}, {package["id"]}')
            job = service.submit(package['id'], {'name': '小王'})
            deadline = time.monotonic() + 60
            while job['state'] in ('preparing', 'running', 'stopping') and time.monotonic() < deadline:
                time.sleep(0.1)
                job = service.get_job(job['id'])
            log = service.read_log(job['id'])
            if job['state'] != 'succeeded' or job['result'] != {'message': '你好，小王'} or '你好，小王' not in log:
                raise RuntimeError(f'Greeting flow verification failed: {job}, log: {log}')
            print(f"{package['id']}: {job['result']['message']}")
        finally:
            service.shutdown()


if __name__ == '__main__':
    verify(Path(sys.argv[1]).resolve())
