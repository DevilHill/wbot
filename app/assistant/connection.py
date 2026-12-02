"""持久保存后台设置，由独立执行服务负责绑定、拉取和回报 OC 作业。"""
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor, wait
import logging
import re
from pathlib import Path
import secrets
import threading
import time
from uuid import uuid4

from .connection_store import ConnectionStore
from .flow_preparation import FlowPreparation
from .remote_client import GatewayClient, GatewayError, normalize_server_url


ACTIVE_STATES = {'preparing', 'running', 'stopping'}
TERMINAL_STATES = {'succeeded', 'failed', 'stopped', 'interrupted'}
BINDING_STATES = {'pending', 'approved', 'rejected', 'revoked'}
LOG_SYNC_BYTES = 512 * 1024
POLL_INTERVAL = 2


class ConnectionService:
    def __init__(self, state_dir, execution):
        self.state_dir = Path(state_dir)
        self.execution = execution
        self.store = ConnectionStore(self.state_dir / 'connection.sqlite3')
        self._settings_lock = threading.RLock()
        self._operation = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None

    def start(self):
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name='assistant-oc-connection', daemon=True)
        self._thread.start()

    @contextmanager
    def settings_session(self):
        """固定本次操作的连接配置，避免检查或安装途中切换更新来源。"""
        if not self._operation.acquire(timeout=6):
            raise RuntimeError('正在与 OC 同步任务，请稍后重试')
        try:
            if self._stop.is_set():
                raise RuntimeError('Assistant 连接服务正在停止')
            yield self.store.settings()
        finally:
            self._operation.release()

    @contextmanager
    def remote_session(self):
        """一次开发者操作固定使用当前已批准身份，期间不能切换后台。"""
        with self.settings_session() as settings:
            self.require_approved(settings)
            yield settings, GatewayClient(settings, stop=self._stop)

    @staticmethod
    def require_approved(settings):
        if not settings or not settings['enabled'] or settings['binding_state'] != 'approved':
            raise PermissionError('请先在 Assistant 连接 OC，并等待管理员批准设备绑定')

    def close(self):
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=15)

    def snapshot(self):
        with self._settings_lock:
            settings = self.store.settings()
        if settings is None:
            return {'server_url': '', 'device_name': '', 'device_id': '', 'binding_state': 'unconfigured',
                    'verification_code': '', 'last_connected_at': None, 'error': '', 'transport_secure': False,
                    'pending_reports': 0}
        public = {key: settings.get(key) for key in ('server_url', 'device_name', 'device_id',
                  'binding_state', 'verification_code', 'last_connected_at', 'error')}
        if not settings['enabled']:
            public['binding_state'] = 'disconnected'
        public['transport_secure'] = settings['server_url'].startswith('https://')
        public['pending_reports'] = self._pending_reports()
        public['has_binding_credentials'] = bool(settings.get('enrolled') or settings.get('binding_key'))
        return public

    def _pending_reports(self):
        count = 0
        for journal in self.store.unfinished_jobs():
            if journal.get('failure'):
                count += 1
            elif journal['assistant_job_id']:
                try:
                    count += self.execution.get_job(journal['assistant_job_id'])['state'] in TERMINAL_STATES
                except KeyError:
                    count += 1
        return count

    def _busy(self):
        return self.execution.updating or any(job['state'] in ACTIVE_STATES for job in self.execution.job_summary()['items'])

    def _require_idle(self):
        if self._busy():
            raise ValueError('当前有任务执行，请完成后再切换或断开后台')

    def _cancel_unstarted(self, settings):
        if settings is None:
            return
        journal = self.store.unfinished_job(settings['device_id'])
        if journal is None or journal['assistant_job_id'] or journal.get('failure'):
            return
        existing = self.execution.store.job_for_request(journal['command']['request_id'])
        if existing:
            journal['assistant_job_id'] = existing['id']
        else:
            journal.update(failure='设备已断开或切换后台，此任务未启动', failure_state='stopped')
        self.store.save_job(journal)

    def connect(self, server_url, device_name, binding_key=""):
        if not isinstance(binding_key, str) or (binding_key.strip() and not re.fullmatch(r"wbot_[A-Za-z0-9_-]{43}", binding_key.strip())):
            raise ValueError("请填写 OC 管理端生成的完整接入 Key")
        binding_key = binding_key.strip()
        server_url = normalize_server_url(server_url)
        if not isinstance(device_name, str) or not device_name.strip() or len(device_name) > 120:
            raise ValueError('设备名称须为 1–120 个字符')
        device_name = device_name.strip()
        if not self._operation.acquire(blocking=False):
            raise ValueError('正在同步后台，请稍后重试')
        try:
            with self._settings_lock:
                settings = self.store.settings()
                same = (settings and settings['server_url'] == server_url and settings['device_name'] == device_name)
                if same and settings['binding_state'] not in ('rejected', 'revoked'):
                    settings.update(enabled=True, error='')
                else:
                    self._require_idle()
                    self._cancel_unstarted(settings)
                    profile = self.store.profile(server_url, device_name)
                    if profile and profile['binding_state'] not in ('rejected', 'revoked'):
                        settings = dict(profile, enabled=True, error='')
                    else:
                        settings = {'server_url': server_url, 'device_name': device_name, 'device_id': uuid4().hex,
                                    'secret': secrets.token_urlsafe(32), 'binding_state': 'connecting',
                                    'verification_code': '', 'last_connected_at': None, 'error': '',
                                    'enabled': True, 'enrolled': False}
                if binding_key and not settings.get('enrolled'):
                    settings['binding_key'] = binding_key
                self.store.save_settings(settings)
        finally:
            self._operation.release()
        self._wake.set()
        return self.snapshot()

    def disconnect(self):
        if not self._operation.acquire(blocking=False):
            raise ValueError('正在同步后台，请稍后重试')
        try:
            with self._settings_lock:
                settings = self.store.settings()
                self._require_idle()
                self._cancel_unstarted(settings)
                if settings:
                    settings.update(enabled=False, error='')
                    self.store.save_settings(settings)
        finally:
            self._operation.release()
        return self.snapshot()

    def _save_device(self, settings, device):
        if (not isinstance(device, dict) or device.get('id') != settings['device_id']
                or device.get('binding_state') not in BINDING_STATES):
            raise ValueError('OC 返回的绑定身份或状态无效')
        settings.pop('binding_key', None)
        settings.update(binding_state=device['binding_state'], verification_code=device.get('verification_code', ''),
                        last_connected_at=time.time(), error='', enrolled=True)
        with self._settings_lock:
            self.store.save_settings(settings)

    def _run(self):
        while not self._stop.is_set():
            self._wake.clear()
            previous = self.store.settings()
            try:
                self.synchronize()
            except Exception as exc:
                if not isinstance(exc, (OSError, ValueError, RuntimeError)):
                    logging.exception('Assistant OC 同步发生异常')
                with self._settings_lock:
                    settings = self.store.settings()
                    if settings and previous and settings['device_id'] == previous['device_id']:
                        settings['error'] = str(exc)[:1000] or '连接同步失败，请检查后台服务'
                        self.store.save_settings(settings)
            self._wake.wait(POLL_INTERVAL)

    def synchronize(self):
        with self._operation:
            if self.execution.updating:
                return
            settings = self.store.settings()
            if settings is None or not settings['enabled'] or self._stop.is_set():
                return
            client = GatewayClient(settings, stop=self._stop)
            self._report_previous_identity(settings)
            if not settings['enrolled']:
                health = client.request('/api/agent/health')
                if health.get('product') != 'wbot-oc-agent' or health.get('protocol_version') != 1:
                    raise ValueError('该地址不是兼容的 OC 设备接入服务，请确认接入端口')
                enrollment = {'device_id': settings['device_id'], 'name': settings['device_name'], 'secret': settings['secret']}
                binding_key = settings.get('binding_key', '')
                if health.get('binding_key_required') and not binding_key:
                    raise ValueError('请在设置中填写 OC 管理端生成的接入 Key')
                endpoint = '/api/agent/enroll'
                if binding_key:
                    enrollment['binding_key'] = binding_key
                    endpoint = '/api/v1/agent/enroll'
                response = client.request(endpoint, enrollment)
                self._save_device(settings, response.get('device'))
            journal = self.store.unfinished_job(settings['device_id'])
            if journal:
                self._report(client, journal)
            response = client.request('/api/agent/poll', {
                'active_job_id': journal['command']['id'] if journal and not journal['terminal_reported'] else None,
                'busy': self._busy()})
            self._save_device(settings, response.get('device'))
            self._stop_requested(journal, response.get('stop_job_ids', []))
            if journal and not journal['terminal_reported']:
                if journal['assistant_job_id'] is None and not journal.get('failure'):
                    if settings['binding_state'] == 'approved':
                        self._execute(client, settings, journal, response)
                    else:
                        journal['failure'] = '设备绑定已撤销或拒绝，未启动本机任务'
                        self.store.save_job(journal)
                return
            command = response.get('job')
            if command is not None and settings['binding_state'] == 'approved':
                self._receive_job(client, settings, command, response)

    def _report_previous_identity(self, settings):
        for journal in self.store.unfinished_jobs():
            if journal['device_id'] == settings['device_id'] or journal.get('retry_at', 0) > time.time():
                continue
            profile = self.store.profile_for_device(journal['device_id'])
            if profile is None or profile['server_url'] != settings['server_url']:
                continue
            # 只向当前选中的 OC 补报旧身份，切换后台不会继续联系此前的服务器。
            try:
                self._report(GatewayClient(profile, stop=self._stop), journal)
            except (OSError, ValueError, KeyError) as exc:
                journal.update(retry_at=time.time() + 30, report_error=str(exc)[:1000])
                self.store.save_job(journal)
            break

    def _receive_job(self, client, settings, command, poll_response=None):
        if (not isinstance(command, dict) or not isinstance(command.get('id'), str)
                or not command['id'].isalnum() or len(command['id']) > 128
                or not isinstance(command.get('request_id'), str)
                or command['request_id'] != 'oc-' + command['id']
                or not isinstance(command.get('parameters'), dict)):
            raise ValueError('OC 作业格式无效')
        journal = self.store.job(settings['device_id'], command['id'])
        if journal is None:
            journal = {'device_id': settings['device_id'], 'command': command, 'assistant_job_id': None,
                       'sequence': 1, 'pending_report': None, 'terminal_reported': False, 'failure': ''}
            self.store.save_job(journal)
        elif journal['command'] != command:
            raise ValueError('OC 已领取作业内容发生变化，拒绝重复执行')
        if not journal['terminal_reported']:
            self._execute(client, settings, journal, poll_response or {})

    def _execute(self, client, settings, journal, poll_response):
        command = journal['command']
        existing = self.execution.store.job_for_request(command['request_id'])
        if existing is not None:
            if existing['package_id'] != command['package_id'] or existing['parameters'] != command['parameters']:
                raise ValueError('远程作业与已持久化的本机任务不符')
            journal['assistant_job_id'] = existing['id']
            self.store.save_job(journal)
            return
        if self._busy() or self._stop.is_set():
            return
        if poll_response.get('job') != command:
            journal['failure'] = 'OC 已撤回或更改此作业，未启动本机任务'
            self.store.save_job(journal)
            return
        if not self._prepare_for_execution(client, settings, journal, poll_response):
            return
        try:
            job = self.execution.submit(command['package_id'], command['parameters'], command['request_id'])
            journal['assistant_job_id'] = job['id']
        except (OSError, ValueError, RuntimeError) as exc:
            journal['failure'] = str(exc)[:2000]
        self.store.save_job(journal)

    def _prepare_for_execution(self, client, settings, journal, response):
        command = journal['command']
        preparation = FlowPreparation(command)
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix='assistant-oc-prepare') as worker:
            prepared = worker.submit(preparation.run, client, self.execution)
            try:
                return self._monitor_preparation(client, settings, journal, response, preparation, prepared)
            finally:
                preparation.cancelled.set()

    def _monitor_preparation(self, client, settings, journal, response, preparation, prepared):
        command = journal['command']
        while not self._stop.is_set():
            done, _ = wait([prepared], timeout=POLL_INTERVAL)
            if self._stop.is_set():
                break
            if preparation.cancelled.is_set():
                if done:
                    break
                # Verification may still be unwinding after OC acknowledged the stop.
                device = client.request('/api/agent/poll', {'active_job_id': None, 'busy': True})['device']
                self._save_device(settings, device)
                continue
            if done:
                try:
                    prepared.result()
                except (OSError, ValueError, RuntimeError) as exc:
                    journal['failure'] = str(exc)[:2000]
                    self.store.save_job(journal)
                    break
            body = {'active_job_id': command['id'], 'busy': True}
            if response.get('supports_preparation_progress') is True:
                body['prepare_progress'] = preparation.progress()
            # Poll once even when preparation finishes between heartbeats. A stop
            # recorded during verification must win before submitting local work.
            response = client.request('/api/agent/poll', body)
            self._save_device(settings, response.get('device'))
            if command['id'] in response.get('stop_job_ids', []):
                preparation.cancelled.set()
                self._stop_requested(journal, [command['id']])
                self._report(client, journal)
            elif settings['binding_state'] != 'approved' or response.get('job') != command:
                preparation.cancelled.set()
                journal['failure'] = 'OC 已撤回此作业或设备授权已变更，未启动本机任务'
                self.store.save_job(journal)
                self._report(client, journal)
            elif done:
                return not self._stop.is_set()
        return False

    @staticmethod
    def _log_tail(content):
        encoded = content.encode('utf-8')
        if len(encoded) <= LOG_SYNC_BYTES:
            return content
        note = '[远程仅同步最近 512 KiB 日志；完整本机日志请在 Assistant 查看]\n'
        return note + encoded[-(LOG_SYNC_BYTES - len(note.encode('utf-8'))):].decode('utf-8', errors='ignore')

    def _report(self, client, journal):
        if journal['pending_report'] is None:
            if journal['assistant_job_id'] is None and not journal.get('failure'):
                return
            if journal.get('failure'):
                report = {'state': journal.get('failure_state', 'failed'), 'assistant_job_id': None, 'started_at': None,
                          'finished_at': time.time(), 'result': None, 'error': journal['failure'], 'log': ''}
            else:
                job = self.execution.get_job(journal['assistant_job_id'])
                report = {key: job.get(key) for key in ('state', 'started_at', 'finished_at', 'result', 'error')}
                report.update(assistant_job_id=job['id'], log=self._log_tail(self.execution.read_log(job['id'])))
            report['sequence'] = journal['sequence']
            journal['pending_report'] = report
            self.store.save_job(journal)
        report = journal['pending_report']
        response = client.request('/api/agent/jobs/' + journal['command']['id'] + '/report', report)
        if not isinstance(response.get('job'), dict) or response['job'].get('id') != journal['command']['id']:
            raise GatewayError('OC 未确认运行结果，请稍后重试')
        journal.update(sequence=journal['sequence'] + 1, pending_report=None,
                       terminal_reported=report['state'] in TERMINAL_STATES)
        self.store.save_job(journal)
        if response.get('stop_requested'):
            self._stop_requested(journal, [journal['command']['id']])

    def _stop_requested(self, journal, identifiers):
        if not journal or journal['terminal_reported'] or journal['command']['id'] not in identifiers:
            return
        if not journal['assistant_job_id']:
            existing = self.execution.store.job_for_request(journal['command']['request_id'])
            if existing:
                journal['assistant_job_id'] = existing['id']
                self.store.save_job(journal)
        if journal['assistant_job_id']:
            self.execution.stop_job(journal['assistant_job_id'])
        else:
            journal['failure'] = 'OC 已取消此任务，未启动本机执行'
            journal['failure_state'] = 'stopped'
            self.store.save_job(journal)
