"""Download and verify one assigned flow while its owner polls OC for control."""
from pathlib import Path
import tempfile
import threading


class FlowPreparation:
    def __init__(self, command):
        self.command = command
        self.cancelled = threading.Event()
        self._progress = ('downloading', 0)
        self._lock = threading.Lock()

    def progress(self):
        with self._lock:
            stage, received = self._progress
        return {'stage': stage, 'received': received, 'total': self.command['package_size']}

    def _set_progress(self, stage, received):
        with self._lock:
            self._progress = stage, received

    def run(self, client, execution):
        with tempfile.TemporaryDirectory(prefix='.oc-download-', dir=execution.state_dir) as directory:
            archive = Path(directory) / 'automation.wbot.zip'
            client.download(self.command, archive, self.cancelled,
                            on_progress=lambda count: self._set_progress('downloading', count))
            if self.cancelled.is_set():
                return
            size = self.command['package_size']
            self._set_progress('verifying', size)
            package = execution.install_package(archive)
            if package['id'] != self.command['package_id']:
                raise ValueError('下载的发布包与 OC 作业不匹配')
            self._set_progress('ready', size)
