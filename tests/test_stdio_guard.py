"""Regression: frozen windowed exe has sys.stdout/stderr = None; uvicorn's
default formatter must still configure without crashing (v0.6.7 fix)."""
import run_app


class TestStdioGuard:
    def test_noop_when_stdio_present(self, capsys):
        run_app.ensure_stdio()
        # untouched -> capsys still owns the streams
        import sys
        assert sys.stdout is not None and sys.stderr is not None

    def test_replaces_none_streams(self, monkeypatch):
        import sys
        monkeypatch.setattr(sys, "stdout", None)
        monkeypatch.setattr(sys, "stderr", None)
        run_app.ensure_stdio()
        assert sys.stdout is not None and sys.stderr is not None
        sys.stdout.write("")  # writable
        sys.stderr.write("")

    def test_uvicorn_logging_configures_with_none_stdout(self, monkeypatch):
        import sys

        from uvicorn.config import Config

        monkeypatch.setattr(sys, "stdout", None)
        run_app.ensure_stdio()
        cfg = Config(app=lambda: None, lifespan="off")  # would raise pre-fix
        cfg.configure_logging()
