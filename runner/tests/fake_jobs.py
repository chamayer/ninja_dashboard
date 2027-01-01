"""Jobs used by the tests. No live services."""

import json
import subprocess
import time


def ok(ctx):
    return f"preview={ctx.preview} settings={json.dumps(ctx.settings)}"


def fail(ctx):
    raise RuntimeError("secret-in-output")


def fail_once(ctx):
    marker = ctx.data_dir / "tried"
    if not marker.exists():
        marker.touch()
        raise RuntimeError("first attempt")
    return "second attempt"


def slow(ctx):
    (ctx.data_dir / "started").touch()
    time.sleep(60)


def leaves_process(ctx):
    child = subprocess.Popen(["sleep", "60"])
    (ctx.data_dir / "pid").write_text(str(child.pid))
    time.sleep(60)
