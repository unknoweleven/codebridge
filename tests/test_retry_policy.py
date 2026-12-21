"""Retry policy after the quick restarts are exhausted (0.6.46 field report):
a TLS-handshake-timeout to api-v2.zrok.io burned the 3 quick restarts (2/5/10s
- about 17s) and the share stayed dead forever until the user noticed.

Now: TRANSIENT (network) failures get a fresh round every 5 minutes;
PERMANENT failures (dead token -> 401) give up immediately because retrying
cannot change the answer. zrok wraps DNS/TLS failures in 'authentication
attempt failed' wording, so classification checks network evidence FIRST."""
import collections
import threading
import types

import app.process_manager as pm

DNS_WRAPPED_IN_AUTH = ('[ERROR]: unable to run share (error listening: failed '
                       'to listen: no apiSession, authentication attempt '
                       'failed: Post "https://cc7da54f-x.production'
                       '.netfoundry.io:443/edge/client/v1/authenticate": '
                       'dial tcp: lookup cc7da54f-x.production.netfoundry.io: '
                       'no such host)')

TLS_TIMEOUT = ('zzz.zrok.io\': Post "https://api-v2.zrok.io/api/v2/'
               'clientVersionCheck": net/http: TLS handshake timeout)')

AUTH_401 = ('[ERROR]: unable to run share (error listening: failed to listen: '
            '401 unauthorized; check the account token)')


def _make_proc(log_lines):
    p = pm.ManagedProcess.__new__(pm.ManagedProcess)
    p.logs = collections.deque(log_lines, maxlen=pm.LOG_LINES)
    return p


def test_classification_network_errors_are_transient():
    assert _make_proc([DNS_WRAPPED_IN_AUTH])._failure_is_permanent() is False
    assert _make_proc([TLS_TIMEOUT])._failure_is_permanent() is False


def test_classification_auth_401_is_permanent():
    assert _make_proc([AUTH_401])._failure_is_permanent() is True


def test_classification_no_error_line_defaults_transient():
    assert _make_proc(["hello", '{"level":"info"}'])._failure_is_permanent() \
        is False


class _FakeDead:
    """A Popen stand-in that is already dead: wait() returns 1 immediately."""

    def wait(self, timeout=None):
        return 1

    def poll(self):
        return 1


def _monitor_proc(log_lines, monkeypatch, stop_after_launches):
    monkeypatch.setattr(pm, "RESTART_DELAYS", [0.01, 0.01, 0.01])
    monkeypatch.setattr(pm, "RETRY_ROUND_SECONDS", 0.01)
    p = pm.ManagedProcess.__new__(pm.ManagedProcess)
    p.name = "share"
    p.lock = threading.Lock()
    p._stopping = threading.Event()
    p.auto_restart = True
    p._gave_up = False
    p.logs = collections.deque(log_lines, maxlen=pm.LOG_LINES)
    p.log = lambda line: p.logs.append(line)
    launches = {"n": 0}

    def fake_launch():
        launches["n"] += 1
        if launches["n"] >= stop_after_launches:
            p._stopping.set()
        p.proc = _FakeDead()

    p._launch = fake_launch
    p.proc = _FakeDead()
    p._monitor()
    return p, launches["n"]


def test_transient_failure_retries_in_rounds(monkeypatch):
    p, launches = _monitor_proc([TLS_TIMEOUT], monkeypatch,
                                stop_after_launches=4)
    # initial + 3 quick restarts exhausted -> transient -> ONE more round
    # launched after the 5-min wait (patched to 0.01s), then the test's stop
    assert launches == 4
    assert p._gave_up is False
    # "5 min" comes from RETRY_ROUND_SECONDS, patched to 0.01s here
    assert any("network not ready (transient failure)" in line
               for line in p.logs)


def test_permanent_failure_gives_up_without_retry_round(monkeypatch):
    p, launches = _monitor_proc([AUTH_401], monkeypatch,
                                stop_after_launches=99)
    # initial + 3 quick restarts, then permanent -> gave up, NO extra launch
    assert launches == 3
    assert p._gave_up is True
    assert any("permanent failure" in line for line in p.logs)
    assert not any("retrying in" in line for line in p.logs)


# --- enable-failure auto-retry (0.6.46 field report: 重建隧道时网络正好断,
# enable 失败后 share 没再启动,隧道死到用户手动再点) -------------------------

def test_schedule_retry_flags_and_stops_on_success(monkeypatch):
    import types
    monkeypatch.setattr(pm, "RETRY_ROUND_SECONDS", 0.01)
    mgr = pm.ProcessManager.__new__(pm.ProcessManager)
    mgr.store = None
    mgr._lock = threading.Lock()
    mgr._zrok_sig = ""            # nothing synced yet
    mgr._zrok_error = "zrok enable failed: tls timeout"
    mgr._zrok_env_retry = None
    mgr._zrok_env_retry_stop = threading.Event()
    mgr._zrok_env_retrying = False
    synced = []

    def fake_sync(cfg):
        synced.append(cfg)
        mgr._zrok_sig = "synced"   # success on the first retry round

    monkeypatch.setattr(mgr, "_sync_tunnel", fake_sync)

    cfg = {"zrok": {"enabled": True, "api_token": "tok", "api_endpoint": ""}}
    mgr._schedule_zrok_env_retry(cfg)

    thread = mgr._zrok_env_retry
    assert thread is not None and thread.is_alive()
    assert mgr._zrok_env_retrying is True
    thread.join(timeout=5)
    assert not thread.is_alive()          # exited after the successful sync
    assert len(synced) == 1               # exactly one retry round ran
    assert mgr._zrok_env_retrying is False


def test_schedule_retry_does_not_stack_threads(monkeypatch):
    monkeypatch.setattr(pm, "RETRY_ROUND_SECONDS", 30)
    mgr = pm.ProcessManager.__new__(pm.ProcessManager)
    mgr.store = None
    mgr._lock = threading.Lock()
    mgr._zrok_sig = ""
    mgr._zrok_error = "x"
    mgr._zrok_env_retry = types.SimpleNamespace(is_alive=lambda: True)
    mgr._zrok_env_retry_stop = threading.Event()
    mgr._zrok_env_retrying = False

    mgr._schedule_zrok_env_retry({"zrok": {"enabled": True}})
    # an existing live retry thread means the call is a no-op (no stacking)
    assert isinstance(mgr._zrok_env_retry, types.SimpleNamespace)
    assert mgr._zrok_env_retrying is True
