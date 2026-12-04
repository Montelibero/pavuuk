"""FreeHand in a bubblewrap sandbox: the harness adapter (docs/architecture.md §4).

One run = one bwrap process. The sandbox has no network except a Unix-socket bridge
to the LLM proxy,
no secrets except a short-lived execution token (hidden from the model's shell by FreeHand's
shell_environment_policy), and sees only this topic's work/ and home/.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Settings
from .harness import HarnessInput, HarnessOutput
from .proxy import TokenMinter

log = logging.getLogger("pavuuk.freehand")

FORWARDER_PORT = 18777
FORWARDER_PORT_NET = 18778
SANDBOX_WORK = "/work"
SANDBOX_HOME = "/freehand-home"
SANDBOX_SESSION = "/session"
SANDBOX_UDS = "/session/llm_proxy.sock"
SANDBOX_UDS_NET = "/session/egress_net.sock"
TOKEN_ENV = "PAVUUK_PROXY_KEY"


class HarnessError(Exception):
    pass


@dataclass
class FreehandPaths:
    """Host paths that must be visible (read-only) inside the sandbox."""

    launcher: Path
    tool_dir: Path
    python_dir: Path
    forwarder: Path = Path(__file__).with_name("forwarder.py")

    @classmethod
    def discover(cls, launcher: str | None = None) -> FreehandPaths:
        launcher_path = launcher or shutil.which("freehand")
        if not launcher_path:
            raise HarnessError("freehand is not installed (uv tool install freehand-ai)")
        launcher_file = Path(launcher_path).resolve()  # <tool dir>/bin/freehand
        shebang = launcher_file.read_text(encoding="utf-8").splitlines()[0]
        if not shebang.startswith("#!"):
            raise HarnessError(f"{launcher_file} has no shebang")
        venv_python = Path(shebang[2:].strip())  # <tool dir>/bin/python (not resolved)
        tool_dir = venv_python.parent.parent  # the tool's venv
        # The venv's python is a symlink into uv's managed python dir, usually through an
        # unversioned alias dir (cpython-3.14-... -> cpython-3.14.7-...): bind the whole dir.
        python_dir = venv_python.resolve().parent.parent.parent
        return cls(launcher=launcher_file, tool_dir=tool_dir, python_dir=python_dir)


def render_freehand_config(home: Path, *, model: str) -> None:
    """FREEHAND_HOME/config.json for this topic's home."""
    home.mkdir(parents=True, exist_ok=True)
    cfg = {
        "provider": "openai-chat",
        "api_base": f"http://127.0.0.1:{FORWARDER_PORT}/v1",
        "api_key_env": TOKEN_ENV,
        "auth": "api_key",
        "model": model,
        "shell_environment_policy": {"ignore_default_excludes": False},
        "model_catalog_url": None,
        "compaction": {"enabled": True, "reserve_tokens": 16384, "keep_recent_tokens": 20000},
    }
    (home / "config.json").write_text(json.dumps(cfg, indent=1), encoding="utf-8")


def _existing(paths: list[str]) -> list[str]:
    return [str(Path(p)) for p in paths if Path(p).exists()]


def build_argv(
    paths: FreehandPaths,
    *,
    workdir: Path,
    home: Path,
    run_dir: Path,
    uds_host: Path,
    resume: str | None,
    model: str,
    uds_net: Path | None = None,
    quota_bytes: int = 0,
    notes_files: list[tuple[Path, Path]] | None = None,
    tmpfs_mb: int = 512,
    cpu_time_sec: int = 1800,
    max_file_mb: int = 500,
    max_procs: int = 256,
) -> tuple[list[str], list[str]]:
    """Returns (argv_without_secret, secret_args) — the latter go through a memfd `--args` fd.

    Network: the LLM proxy through `uds_host` always; the internet through `uds_net` (egress
    proxy, internal ranges denied) when given. Everything else is unreachable from inside.
    """
    for p in (workdir, home, run_dir):
        p.mkdir(parents=True, exist_ok=True)
    py = paths.tool_dir / "bin" / "python"
    launcher_in = str(paths.launcher)
    fh_args = [
        "--provider",
        "openai-chat",
        "--api-base",
        f"http://127.0.0.1:{FORWARDER_PORT}/v1",
        "--api-key-env",
        TOKEN_ENV,
        "--model",
        model,
        "--json",
    ]
    if resume:
        fh_args += ["--resume", resume]
    fh_args += ["-p", "-"]
    fwd = (
        f"{py} /runner/forwarder.py --uds {SANDBOX_UDS} --port {FORWARDER_PORT} "
        f"--uds-net {SANDBOX_UDS_NET} --port-net {FORWARDER_PORT_NET} "
        f"--quota-bytes {quota_bytes} --ready {SANDBOX_SESSION}/forwarder.ready &\n"
    )
    wait = (
        f"for i in $(seq 1 40); do [ -e {SANDBOX_SESSION}/forwarder.ready ] && break; "
        f"sleep 0.1; done\n"
    )
    # ulimit -f is in 512-byte blocks (POSIX sh); one call per limit so a shell that lacks
    # an option (dash has no -u) does not drop the others.
    limits = (
        f"ulimit -t {cpu_time_sec} 2>/dev/null\n"
        f"ulimit -f {max_file_mb * 2048} 2>/dev/null\n"
        f"ulimit -u {max_procs} 2>/dev/null\n"
        "ulimit -n 4096 2>/dev/null\n"
    )
    inner = fwd + wait + limits + f"exec {launcher_in} {' '.join(fh_args)}"
    argv = [
        "bwrap",
        "--die-with-parent",
        "--new-session",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--unshare-cgroup-try",
        "--cap-drop",
        "ALL",
        "--clearenv",
        "--unshare-net",
        "--ro-bind",
        "/usr",
        "/usr",
        "--symlink",
        "usr/bin",
        "/bin",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64",
        "/lib64",
    ]
    for etc in _existing(
        [
            "/etc/passwd",
            "/etc/group",
            "/etc/localtime",
            "/etc/ssl/certs",
            "/etc/ca-certificates.conf",
        ]
    ):
        argv += ["--ro-bind", etc, etc]
    for p in (paths.tool_dir, paths.python_dir, paths.launcher):
        argv += ["--ro-bind", str(p), str(p)]
    argv += [
        "--ro-bind",
        str(paths.forwarder),
        "/runner/forwarder.py",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--size",
        str(tmpfs_mb * 1024 * 1024),
        "--tmpfs",
        "/tmp",
        "--bind",
        str(workdir),
        SANDBOX_WORK,
        "--bind",
        str(home),
        SANDBOX_HOME,
        "--bind",
        str(run_dir),
        SANDBOX_SESSION,
        "--ro-bind",
        str(uds_host),
        SANDBOX_UDS,
    ]
    env: list[str] = [
        "HOME",
        SANDBOX_HOME,
        "FREEHAND_HOME",
        SANDBOX_HOME,
        "USER",
        "runner",
        "LOGNAME",
        "runner",
        "PATH",
        "/usr/local/bin:/usr/bin:/bin",
        "LANG",
        "C.UTF-8",
        "TMPDIR",
        "/tmp",
        "TERM",
        "dumb",
        "NO_COLOR",
        "1",
        "NO_PROXY",
        "127.0.0.1,localhost",
        "no_proxy",
        "127.0.0.1,localhost",
        "GIT_CONFIG_NOSYSTEM",
        "1",
        "GIT_CONFIG_GLOBAL",
        "/dev/null",
        "GIT_TERMINAL_PROMPT",
        "0",
        "GIT_AUTHOR_NAME",
        "Pavuuk",
        "GIT_AUTHOR_EMAIL",
        "pavuuk@localhost",
        "GIT_COMMITTER_NAME",
        "Pavuuk",
        "GIT_COMMITTER_EMAIL",
        "pavuuk@localhost",
    ]
    if uds_net is not None:
        argv += ["--ro-bind", str(uds_net), SANDBOX_UDS_NET]
    for host_path, sandbox_path in notes_files or []:  # user notes, read-only, present users only
        argv += ["--ro-bind", str(host_path), str(sandbox_path)]
        proxy = f"http://127.0.0.1:{FORWARDER_PORT_NET}"
        env += [
            "HTTP_PROXY",
            proxy,
            "HTTPS_PROXY",
            proxy,
            "http_proxy",
            proxy,
            "https_proxy",
            proxy,
        ]
    for k, v in zip(env[0::2], env[1::2], strict=True):
        argv += ["--setenv", k, v]
    argv += ["--chdir", SANDBOX_WORK, "--args", "__FD__", "--", "/bin/sh", "-c", inner]
    return argv, ["--setenv", TOKEN_ENV, "__TOKEN__"]


class FreehandHarness:
    name = "freehand"

    def __init__(
        self,
        settings: Settings,
        minter: TokenMinter,
        *,
        uds_host: Path,
        paths: FreehandPaths | None = None,
        uds_net: Path | None = None,
    ) -> None:
        if not shutil.which("bwrap"):
            raise HarnessError("bwrap (bubblewrap) is required")
        self.settings = settings
        self.minter = minter
        self.uds_host = Path(uds_host)
        self.uds_net = Path(uds_net) if uds_net else None
        self.paths = paths or FreehandPaths.discover()
        self.model = settings.llm_models[0] if settings.llm_models else "mock-a"

    async def run(self, inp: HarnessInput) -> HarnessOutput:
        from .harness import format_task

        if not self.uds_host.exists():
            raise HarnessError(
                f"proxy socket {self.uds_host} does not exist (is the proxy running?)"
            )
        home = inp.workdir.parent / "home"
        render_freehand_config(home, model=self.model)
        token = self.minter.mint(
            sid=inp.sid, user=inp.user, exec_id=inp.exec_id, ttl=self.settings.run_timeout + 120
        )
        argv, secret = build_argv(
            self.paths,
            workdir=inp.workdir,
            home=home,
            run_dir=inp.run_dir,
            uds_host=self.uds_host,
            resume=inp.session_id,
            model=self.model,
            uds_net=self.uds_net,
            quota_bytes=self.settings.egress_quota_mb * 1024 * 1024,
            notes_files=[
                (p.notes_file, Path("/users") / f"{p.addr}.md")
                for p in inp.participants
                if p.notes_file
            ],
            tmpfs_mb=self.settings.tmpfs_mb,
            cpu_time_sec=int(self.settings.run_timeout),
            max_file_mb=self.settings.max_file_mb,
        )
        (inp.run_dir / "bwrap.argv").write_text(
            json.dumps([a if a != "__FD__" else "<fd>" for a in argv], indent=1), encoding="utf-8"
        )
        # The token goes through an anonymous memfd, never on a command line.
        fd = os.memfd_create("pavuuk-bwrap-args", os.MFD_CLOEXEC)
        secret_args = [a.replace("__TOKEN__", token) for a in secret]
        os.write(fd, b"\0".join(a.encode() for a in secret_args) + b"\0")
        os.lseek(fd, 0, os.SEEK_SET)  # the child inherits the offset: rewind before exec
        argv = [str(fd) if a == "__FD__" else a for a in argv]

        task = format_task(inp, plain=self.settings.reply_plain_text)
        (inp.run_dir / "task.md").write_text(task, encoding="utf-8")
        t0 = time.time()
        proc = await asyncio.create_subprocess_exec(
            *argv,
            pass_fds=(fd,),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        os.close(fd)
        try:
            out, err = await asyncio.wait_for(
                proc.communicate(task.encode("utf-8")), self.settings.run_timeout
            )
        except TimeoutError:
            os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()
            raise HarnessError(  # noqa: B904
                f"harness timed out after {self.settings.run_timeout:.0f}s"
            ) from None
        (inp.run_dir / "stdout.jsonl").write_bytes(out)
        (inp.run_dir / "stderr.log").write_bytes(err)
        result = _parse_result(out)
        if not result:
            tail = err.decode("utf-8", "replace")[-800:]
            raise HarnessError(f"no result event from freehand (exit {proc.returncode}): {tail}")
        status = result.get("status")
        if status not in ("done", "replied"):  # replied = a resumed session got its answer
            raise HarnessError(
                f"freehand finished with status {status!r}: {str(result.get('summary'))[:300]}"
            )
        text = str(result.get("summary") or "").strip()
        meta = {
            "duration_s": round(time.time() - t0, 1),
            "usage": result.get("usage"),
            "exit_code": proc.returncode,
        }
        return HarnessOutput(text=text, session_id=result.get("session_id"), meta=meta)


def _parse_result(out: bytes) -> dict[str, Any] | None:
    result: dict[str, Any] | None = None
    session_id = None
    for line in out.splitlines():
        line = line.strip()
        if not line.startswith(b"{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "session":
            session_id = ev.get("id")
        elif ev.get("type") == "result":
            result = ev
    if result is not None:
        result["session_id"] = session_id
    return result


def ensure_socket_writable(path: Path) -> None:
    """The proxy socket must be reachable by the sandboxed process (same uid)."""
    st = os.stat(path)
    if not stat.S_ISSOCK(st.st_mode):
        raise HarnessError(f"{path} is not a socket")
