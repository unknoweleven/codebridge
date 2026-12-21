"""Share-URL watcher resilience (0.6.44 field report): the user's share
crashed twice (DNS storms), auto-restart brought it back, zrok published
'access your zrok share at the following endpoints: axzt2qcd3r11.shares.zrok.io'
... and the UI never showed it. Root cause: _watch_share_url polled
`while proc.is_running()`, so the FIRST subprocess exit killed the watcher,
and the ManagedProcess auto-restart (same object, new subprocess) started no
new one. The URL published by the restarted share was never parsed.

Also fixed here: the file-log tail thread re-read the whole log file from
byte 0 on every relaunch, duplicating the entire history in self.logs."""
import collections
import threading

import app.process_manager as pm
from app.tunnel import parse_share_url


def _endpoints_line(host: str) -> str:
    # the JSON-escaped shape zrok2 actually writes (0.6.44 log sample)
    return ('{"time":"2026-12-21T11:31:57Z","level":"INFO","source":{},'
            '"msg":"access your zrok share at the following endpoints:'
            '\\n ' + host + '"}')


def test_parse_handles_json_escaped_endpoints_line():
    assert parse_share_url(_endpoints_line("axzt2qcd3r11.shares.zrok.io")) \
        == "https://axzt2qcd3r11.shares.zrok.io"


class FakeProc:
    """Duck-typed ManagedProcess driven stepwise through the watcher loop."""

    def __init__(self):
        self.logs = collections.deque(maxlen=500)
        self._running = False
        self._alive = True

    def is_running(self):
        return self._running

    def watcher_should_live(self):
        return self._alive

    def log(self, line):
        self.logs.append(line)


def _run_watcher(mgr, steps):
    """Drive _watch_share_url synchronously. Each step mutates the fake proc
    at the point where the real watcher would sleep 2s. snaps[i] records the
    published-URL state AFTER loop body i, BEFORE step i runs."""
    key = "entry:e1:zrok_mcp"
    proc = FakeProc()
    proc._running = True
    proc.logs.append("[codebridge] started pid=1: zrok2 share public")
    state = {"i": 0, "snaps": []}

    def fake_sleep(_secs):
        # snapshot BEFORE applying the step = state after the loop body ran
        state["snaps"].append(mgr.zrok_urls.get(key))
        i = state["i"]
        state["i"] += 1
        if i < len(steps):
            steps[i](proc)

    real_sleep = pm.time.sleep
    pm.time.sleep = fake_sleep
    try:
        mgr._watch_share_url(key, proc)
    finally:
        pm.time.sleep = real_sleep
    return state["snaps"]


def _make_mgr():
    mgr = pm.ProcessManager.__new__(pm.ProcessManager)
    mgr.zrok_urls = {}
    return mgr


def test_watcher_survives_crash_restart_rejects_stale_captures_fresh():
    """Full lifecycle: publish -> crash -> restart -> stale URL must NOT be
    resurrected -> fresh URL captured -> give-up -> cleanup."""
    mgr = _make_mgr()
    snaps = _run_watcher(mgr, [
        # 1: share publishes its URL
        lambda p: p.logs.append(_endpoints_line("old111.shares.zrok.io")),
        # 2: share crashes (DNS storm) -> auto restart coming
        lambda p: setattr(p, "_running", False),
        # 3: auto-restart: SAME object, NEW subprocess, fresh domain
        lambda p: (setattr(p, "_running", True),
                   p.logs.append("[codebridge] started pid=2: zrok2 share public")),
        # 4: restarted share publishes its (different) URL
        lambda p: p.logs.append(_endpoints_line("new222.shares.zrok.io")),
        # 5: monitor gives up -> watcher must exit and clean up
        lambda p: (setattr(p, "_running", False), setattr(p, "_alive", False)),
    ])

    assert snaps[0] is None                                    # nothing yet
    assert snaps[1] == "https://old111.shares.zrok.io"         # captured
    assert snaps[2] is None                                    # crash wiped it
    # after restart, BEFORE the fresh URL appears, the OLD domain must NOT
    # resurrect from log history (fresh domain per relaunch)
    assert snaps[3] is None
    assert snaps[4] == "https://new222.shares.zrok.io"         # fresh captured
    assert mgr.zrok_urls == {}                                 # give-up cleanup


def test_watcher_stale_url_not_resurrected_when_share_never_republishes():
    """Share published, crashed, restarted - but the new share never got far
    enough to publish. The old domain from the previous launch's log history
    must never come back."""
    mgr = _make_mgr()
    snaps = _run_watcher(mgr, [
        lambda p: p.logs.append(_endpoints_line("old111.shares.zrok.io")),
        lambda p: setattr(p, "_running", False),               # crash
        lambda p: (setattr(p, "_running", True),               # restarted
                   p.logs.append("[codebridge] started pid=2: zrok2 share public")),
        lambda p: setattr(p, "_alive", False),                 # give up
    ])
    assert snaps[1] == "https://old111.shares.zrok.io"   # current launch's URL
    assert snaps[2] is None                              # crash wiped it
    assert snaps[3] is None                              # NOT resurrected
    assert mgr.zrok_urls == {}


def test_watcher_should_live_matrix():
    p = pm.ManagedProcess.__new__(pm.ManagedProcess)
    p._stopping = threading.Event()
    p.auto_restart = True
    p._gave_up = False
    p.proc = None

    class _Live:
        def poll(self):
            return None

    p.proc = _Live()
    assert p.watcher_should_live() is True          # running
    p._stopping.set()
    assert p.watcher_should_live() is False         # explicit stop wins
    p._stopping.clear()
    p.proc = None
    p._gave_up = True
    assert p.watcher_should_live() is False         # gave up after retries
    p._gave_up = False
    assert p.watcher_should_live() is True          # auto-restart pending
    p.auto_restart = False
    assert p.watcher_should_live() is False         # dead + no restart


def test_tail_thread_skips_previous_launch_content(tmp_path):
    log_file = tmp_path / "share.log"
    log_file.write_text("history from the previous launch\n", encoding="utf-8")
    history_end = log_file.stat().st_size

    proc = pm.ManagedProcess.__new__(pm.ManagedProcess)
    proc.log_file = log_file
    proc.logs = collections.deque(maxlen=500)
    proc.proc = None  # the tail thread exits at first EOF

    proc._tail_log_file(start_from=history_end)
    assert list(proc.logs) == []  # no history re-fed

    with open(log_file, "a", encoding="utf-8") as f:
        f.write("fresh line from this launch\n")
    proc._tail_log_file(start_from=history_end)
    assert list(proc.logs) == ["fresh line from this launch"]


# --- 0.6.45 field report: URL pollution -------------------------------------
# ziti error lines carry "errorType":"*url.Error" (hits the 'url' keyword) and
# their controller URL was truncated at the :443 port colon into a pathless
# "bare" URL -> the controller address was adopted as the share URL and
# OVERWROTE the real one in the UI.

_ERROR_LINE = ('{"error":"Post \\"https://cc7da54f-8086-4ff9-b96d-6137124f6380'
               '.production.netfoundry.io:443/edge/client/v1/sessions\\": '
               'context deadline exceeded","errorType":"*url.Error",'
               '"msg":"failure creating Bind session to service ei3qi5l1em4s"}')


def test_error_lines_cannot_pollute_the_share_url():
    assert parse_share_url(_ERROR_LINE) == ""


def test_announcement_line_accepts_custom_frontend_domain():
    # self-hosted zrok with a custom frontend domain: only the official
    # announcement line may carry a non-zrok.io URL
    line = ('{"msg":"access your zrok share at the following endpoints:'
            '\\n https://share.my-zrok.example.com"}')
    assert parse_share_url(line) == "https://share.my-zrok.example.com"


def test_frontendEndpoints_remains_primary():
    text = ('noise\n{"file":"sharePublic.go",'
            '"msg":"started frontend","frontendEndpoints":'
            '"https://abc.shares.zrok.io"}')
    assert parse_share_url(text) == "https://abc.shares.zrok.io"


def test_watcher_keeps_good_url_when_error_lines_arrive():
    """The real sequence from the field report: share publishes its URL, then
    ziti error lines stream past - the good URL must survive them."""
    mgr = _make_mgr()
    snaps = _run_watcher(mgr, [
        lambda p: p.logs.append(_endpoints_line("ei3qi5l1em4s.shares.zrok.io")),
        # 1: a burst of ziti error lines (latency probes, session refresh...)
        lambda p: (p.logs.append(_ERROR_LINE),
                   p.logs.append('{"msg":"latency timeout after [10s]"}')),
        # 2: the same error line again on a later poll
        lambda p: p.logs.append(_ERROR_LINE),
        lambda p: (setattr(p, "_running", False), setattr(p, "_alive", False)),
    ])
    assert snaps[1] == "https://ei3qi5l1em4s.shares.zrok.io"
    assert snaps[2] == "https://ei3qi5l1em4s.shares.zrok.io"  # NOT overwritten
    assert snaps[3] == "https://ei3qi5l1em4s.shares.zrok.io"
    assert mgr.zrok_urls == {}                                # death cleanup
