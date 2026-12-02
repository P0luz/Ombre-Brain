"""热更新来源白名单 + 自动 pip 安装闸门（安全加固 #2）。

do-update 会把远端 zip 覆盖到 src/ 并（旧行为）自动 pip install，等于把「谁能改
config.update」放大成 RCE。默认只信官方仓、自动 pip 默认关闭。
"""
import hashlib
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

import web.meta as meta
import web._shared as sh


@pytest.fixture(autouse=True)
def _restore():
    old = sh.config
    yield
    sh.config = old


def test_official_repo_allowed(monkeypatch):
    monkeypatch.delenv("OMBRE_ALLOW_CUSTOM_UPDATE_REPO", raising=False)
    assert meta._update_repo_allowed("P0luz/Ombre-Brain")
    assert meta._update_repo_allowed("p0luz/ombre-brain")   # 大小写不敏感
    assert meta._update_repo_allowed("/P0luz/Ombre-Brain/")  # 容忍多余斜杠


def test_foreign_repo_rejected_by_default(monkeypatch):
    monkeypatch.delenv("OMBRE_ALLOW_CUSTOM_UPDATE_REPO", raising=False)
    assert not meta._update_repo_allowed("attacker/evil")
    assert not meta._update_repo_allowed("p0luz/ombre-brain-evil")


def test_foreign_repo_allowed_via_optin(monkeypatch):
    monkeypatch.setenv("OMBRE_ALLOW_CUSTOM_UPDATE_REPO", "1")
    assert meta._update_repo_allowed("myfork/ombre-brain")


def test_pip_install_disabled_by_default(monkeypatch):
    monkeypatch.delenv("OMBRE_UPDATE_ALLOW_PIP", raising=False)
    monkeypatch.setattr(sh, "config", {})
    assert meta._pip_install_allowed() is False


def test_pip_install_enabled_via_config(monkeypatch):
    monkeypatch.delenv("OMBRE_UPDATE_ALLOW_PIP", raising=False)
    monkeypatch.setattr(sh, "config", {"update": {"allow_pip_install": True}})
    assert meta._pip_install_allowed() is True


def test_pip_install_enabled_via_env(monkeypatch):
    monkeypatch.setattr(sh, "config", {})
    monkeypatch.setenv("OMBRE_UPDATE_ALLOW_PIP", "1")
    assert meta._pip_install_allowed() is True


@pytest.mark.parametrize(
    ("current", "target", "expected"),
    [
        ("2.6.1", "v2.4.6", True),
        ("2.6.1", "2.6.1", False),
        ("2.6.1", "2.7.0", False),
        ("2.6", "2.6.0", False),
        ("dev", "2.4.6", False),
    ],
)
def test_hot_update_downgrade_guard(current, target, expected):
    assert meta._is_version_downgrade(current, target) is expected


def test_hot_update_defaults_to_same_main_branch_as_version_check():
    source = open(meta.__file__, encoding="utf-8").read()
    assert '_ucfg.get("channel") or "branch"' in source


def test_ci_lock_verification_freezes_package_index_snapshot():
    repo_root = Path(meta.__file__).resolve().parents[2]
    workflow = (repo_root / ".github" / "workflows" / "tests.yml").read_text(
        encoding="utf-8"
    )
    _, remainder = workflow.split("      - name: Verify dependency lockfiles", 1)
    step = remainder.split("\n      - name:", 1)[0]

    match = re.search(
        r"(?m)^\s+UV_EXCLUDE_NEWER:\s*['\"]([^'\"]+)['\"]\s*$",
        step,
    )
    assert match, "lock 校验必须固定包索引时间，避免无输入变更时发生解析漂移"
    cutoff_text = match.group(1)
    assert cutoff_text.endswith("Z"), "lock 索引时间必须使用明确的 UTC 时间"
    cutoff = datetime.fromisoformat(cutoff_text[:-1] + "+00:00")
    assert cutoff.tzinfo == timezone.utc
    assert cutoff <= datetime.now(timezone.utc)

    assert step.count("uv pip compile ") == 2
    assert "--upgrade" not in step
    assert "--exclude-newer" not in step, (
        "cutoff 必须通过环境变量传入，避免 uv 把参数写进 lock 头部造成纯文本漂移"
    )
    reset_command = "rm -f requirements.lock.txt requirements-dev.lock.txt"
    assert reset_command in step, "lock 校验必须从空输出重建，不能依赖已有 pin 偏好"
    assert step.index(reset_command) < step.index("uv pip compile ")


def test_release_archive_omits_loose_requirements_but_keeps_lock():
    repo_root = Path(meta.__file__).resolve().parents[2]
    attributes = (repo_root / ".gitattributes").read_text(encoding="utf-8")
    active_rules = {
        line.strip()
        for line in attributes.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }

    assert "/requirements.txt export-ignore" in active_rules
    assert "/requirements.lock.txt export-ignore" not in active_rules
    assert "COPY requirements.lock.txt ./" in (repo_root / "Dockerfile").read_text(
        encoding="utf-8"
    )


def test_legacy_archive_compatibility_requires_284_release_lock():
    """requirements.lock.txt 内容钉死的绊线：任何改动都必须是一次清醒决定，不能顺手改掉。

    2026-08-09：为修复 cryptography==49.0.0 的 PYSEC-2026-3552（无 fix 版本可选，
    只能升级到 50.0.0），推进了 CI 的 UV_EXCLUDE_NEWER 快照并重新生成了两份锁，
    连带升级了 mcp/openai/uvicorn 等包。这是一次明确接受的破坏性变更：仍在跑
    v2.8.4 之前旧更新器逻辑、且尚未升级过一次的部署实例，这次热更新后可能无法
    再走旧的 legacy 依赖回退路径，需要用户手动升级一次。基线哈希已推进到新内容；
    下一次改锁文件时，请再一次有意识地评估这条兼容性问题，而不是让测试直接绿。

    2026-08-25（3.6.1）：新增 `tzdata`。评估结论是这次远轻于 2026-08-09 那次——

    - lock diff 是**纯增量的 4 行**，只多一个 `tzdata==2026.3`，既有包的版本
      一个都没动，解析树没有重新收敛。上次是升 cryptography 连带把
      mcp/openai/uvicorn 一起带上去，那是明确接受的破坏性变更。
    - `tzdata` 是无依赖的纯数据包，不参与任何解析约束。
    - 旧更新器仍会把「依赖变了」判为真并触发一次依赖安装，这条路径本身没变，
      变的只是要多装一个叶子包。

    为什么值得跨这条线：`zoneinfo` 只查宿主机的 IANA 库，`python:*-slim` 与
    Windows 都没有。缺了它 `utils.get_tzinfo()` 会静默兜底成固定 +08:00——
    配 America/New_York 的用户拿到东八区的解锁时间，且没有任何提示。
    详见 3.6.1 的 CHANGELOG。

    2026-09-30（testing）：pip-audit 报 pyjwt==2.13.0 十个 CVE（CVE-2026-102265 等，无 fix 版本，
    只能升到 2.14.0，而 2.14.0 发布于 2026-09-11，旧快照 2026-08-01 看不见它），于是把
    UV_EXCLUDE_NEWER 推进到 2026-09-12 重新生成两份锁。评估结论是这次和 2026-08-09 那次同类，
    是一次明确接受的破坏性变更，不是纯增量：

    - 发布锁动了 31 个包，其中 openai 2.52.0→3.13.0 是大版本（httpx2 系列跟着进来，tqdm/distro/
      colorama 随之退出），mcp 1.29.0→1.30.0，starlette 1.3.1→1.6.0，sse-starlette 3.4.6→3.4.11，
      pydantic-settings 2.14.2→2.15.0，其余是补丁级。
    - 旧更新器仍会判「依赖变了」并触发一次依赖安装；v2.8.4 之前、没有 lock 感知回退的实例，
      这次热更新后同样可能走不通旧的 legacy 回退路径，需要手动升级一次——和 08-09 一样。
    - 新锁在推进当天跑 pip-audit 无已知漏洞；全量测试见 CI。

    2026-12-01（testing）：pip-audit 报 pyjwt==2.14.0（PYSEC-2026-4141 / PYSEC-2026-4183，2.15.0 起修复）
    和 certifi==2026.7.22（PYSEC-2026-4320，2026.10.18 起修复）。这次**没有推进整体快照**：
    UV_EXCLUDE_NEWER 仍是 2026-09-12，只在仓库根的 uv.toml 里用 exclude-newer-package 对这两个包
    单独放宽到 2026-12-01，解析到 pyjwt 2.15.1 和 certifi 2026.11.20。评估结论是轻量变更，
    和 2026-08-25 加 tzdata 那次同类，不是 08-09 / 09-30 那种破坏性变更：

    - 发布锁的 diff 只有这两个包的版本号和哈希共 14 行，其余包的版本一个都没动，解析树没有重新收敛。
    - 两个都是间接依赖（pyjwt 经 mcp，certifi 经 httpx / httpcore），源码不直接 import。
    - 旧更新器仍会把「依赖变了」判为真并触发一次依赖安装，这条路径本身没变。
    - 新锁在当天跑 pip-audit 无已知漏洞。
    - 以后整体推进快照超过 2026-12-01 时，把 uv.toml 里对应条目删掉。
    """
    repo_root = Path(meta.__file__).resolve().parents[2]
    lock_bytes = (repo_root / "requirements.lock.txt").read_bytes()
    normalized = lock_bytes.replace(b"\r\n", b"\n").replace(b"\r", b"\n")

    assert hashlib.sha256(normalized).hexdigest() == (
        "2512afd3bf86af1404ab0d2058513469852b8c19947d55c9fcbc255cbc851f5d"
    ), (
        "requirements.lock.txt 已变化：确认这次变化是否会影响还没升级过的旧版"
        "热更新器（尤其 v2.8.4 之前、缺少 lock 感知回退逻辑的实例），评估后再把"
        "这里的基线哈希推进到新内容"
    )


def test_dependency_check_uses_release_lock_and_normalizes_line_endings(tmp_path):
    old_source = b"mcp>=1.0.0\r\n"
    new_source = b"mcp>=1.27,<2\n"
    old_lock = b"mcp==1.28.1 \\\r\n    --hash=sha256:abc\r\n"
    new_lock = b"mcp==1.28.1 \\\n    --hash=sha256:abc\n"
    (tmp_path / "requirements.txt").write_bytes(old_source)
    (tmp_path / "requirements.lock.txt").write_bytes(old_lock)

    assert meta._requirements_changed(
        str(tmp_path), new_source, new_lock
    ) is False
    assert meta._requirements_changed(
        str(tmp_path), old_source, b"mcp==1.28.2\n"
    ) is True


def test_dependency_check_falls_back_to_source_for_legacy_archive(tmp_path):
    (tmp_path / "requirements.txt").write_bytes(b"mcp>=1.0.0\r\n")

    assert meta._requirements_changed(
        str(tmp_path), b"mcp>=1.0.0\n", None
    ) is False
    assert meta._requirements_changed(
        str(tmp_path), b"mcp>=1.27,<2\n", None
    ) is True


def test_dependency_check_falls_back_to_configured_image_root(
    monkeypatch, tmp_path
):
    runtime_root = tmp_path / "runtime"
    image_root = tmp_path / "image"
    runtime_root.mkdir()
    image_root.mkdir()
    (image_root / "requirements.lock.txt").write_bytes(b"mcp==1.28.1\r\n")
    monkeypatch.setenv("OMBRE_IMAGE_ROOT", str(image_root))

    assert meta._requirements_changed(
        str(runtime_root),
        b"mcp>=1.27,<2\n",
        b"mcp==1.28.1\n",
    ) is False


def test_dependency_check_without_any_baseline_remains_fail_closed(
    monkeypatch, tmp_path
):
    monkeypatch.delenv("OMBRE_IMAGE_ROOT", raising=False)
    monkeypatch.setattr(sh, "in_docker", lambda: False)
    monkeypatch.setattr(meta, "_runtime_satisfies_locked_versions", lambda _data: False)

    assert meta._requirements_changed(
        str(tmp_path), b"new-package==1\n", b"new-package==1 --hash=sha256:abc\n"
    ) is True
    assert meta._requirements_changed(
        str(tmp_path), None, b"new-package==1 --hash=sha256:abc\n"
    ) is True


def test_new_lock_never_falls_back_to_matching_source_without_lock_baseline(
    monkeypatch, tmp_path
):
    monkeypatch.delenv("OMBRE_IMAGE_ROOT", raising=False)
    monkeypatch.setattr(sh, "in_docker", lambda: False)
    monkeypatch.setattr(meta, "_runtime_satisfies_locked_versions", lambda _data: False)
    source = b"package>=1\n"
    (tmp_path / "requirements.txt").write_bytes(source)

    assert meta._requirements_changed(
        str(tmp_path), source, b"package==1 --hash=sha256:abc\n"
    ) is True


def test_missing_lock_baseline_accepts_exactly_satisfied_runtime(monkeypatch, tmp_path):
    monkeypatch.delenv("OMBRE_IMAGE_ROOT", raising=False)
    monkeypatch.setattr(sh, "in_docker", lambda: False)
    checked = []

    def satisfied(data):
        checked.append(data)
        return True

    monkeypatch.setattr(meta, "_runtime_satisfies_locked_versions", satisfied)
    lock = b"package==1 \\\n    --hash=sha256:" + b"a" * 64 + b"\n"

    assert meta._requirements_changed(str(tmp_path), None, lock) is False
    assert checked == [meta._normalize_dependency_manifest(lock)]


def test_changed_lock_remains_changed_even_if_runtime_probe_would_pass(
    monkeypatch, tmp_path
):
    (tmp_path / "requirements.lock.txt").write_bytes(b"package==1\n")

    def unexpected_probe(_data):
        raise AssertionError("已有 lock 不同属于真实迁移，不应走缺基线兼容探测")

    monkeypatch.setattr(meta, "_runtime_satisfies_locked_versions", unexpected_probe)

    assert meta._requirements_changed(
        str(tmp_path), None, b"package==2 --hash=sha256:" + b"b" * 64 + b"\n"
    ) is True


def test_runtime_lock_probe_is_local_read_only_and_cleans_temp_file(
    monkeypatch, tmp_path
):
    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        requirement_path = Path(command[-1])
        captured["path"] = requirement_path
        captured["content"] = requirement_path.read_bytes()
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    lock = b"package==1 \\\n    --hash=sha256:" + b"c" * 64 + b"\n"

    assert meta._runtime_satisfies_locked_versions(lock) is True
    command = captured["command"]
    assert "--dry-run" in command
    assert "--no-index" in command
    assert "--no-deps" in command
    assert "--require-hashes" in command
    assert "--no-cache-dir" in command
    assert captured["kwargs"]["timeout"] == 60
    assert captured["content"] == lock
    assert not captured["path"].exists()


def test_runtime_lock_probe_accepts_repository_release_lock_syntax(monkeypatch):
    repo_root = Path(meta.__file__).resolve().parents[2]
    captured = {}

    def fake_run(command, **_kwargs):
        captured["content"] = Path(command[-1]).read_bytes()
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    lock = (repo_root / "requirements.lock.txt").read_bytes()

    assert meta._runtime_satisfies_locked_versions(lock) is True
    assert b"mcp==1.30.0" in captured["content"]


def test_runtime_lock_probe_nonzero_result_fails_closed_and_cleans_temp(
    monkeypatch,
):
    captured = {}

    def fake_run(command, **_kwargs):
        captured["path"] = Path(command[-1])
        return subprocess.CompletedProcess(command, 1)

    monkeypatch.setattr(subprocess, "run", fake_run)
    lock = b"package==1 \\\n    --hash=sha256:" + b"e" * 64 + b"\n"

    assert meta._runtime_satisfies_locked_versions(lock) is False
    assert not captured["path"].exists()


def test_runtime_lock_probe_timeout_and_invalid_utf8_fail_closed(monkeypatch):
    captured = {}

    def timeout(command, **_kwargs):
        captured["path"] = Path(command[-1])
        raise subprocess.TimeoutExpired(command, 60)

    monkeypatch.setattr(subprocess, "run", timeout)
    lock = b"package==1 \\\n    --hash=sha256:" + b"f" * 64 + b"\n"

    assert meta._runtime_satisfies_locked_versions(lock) is False
    assert not captured["path"].exists()
    assert meta._runtime_satisfies_locked_versions(b"package==1\n\xff") is False


@pytest.mark.parametrize(
    "lock",
    [
        b"--index-url=https://attacker.invalid/simple\npackage==1\n",
        b"package @ https://attacker.invalid/package.whl#sha256=abc\n",
        b"-e ../local-package\n",
        b"package==1\n",
        b"package>=1 --hash=sha256:" + b"d" * 64 + b"\n",
    ],
)
def test_runtime_lock_probe_rejects_unsafe_or_unhashed_syntax(monkeypatch, lock):
    def unexpected_run(*_args, **_kwargs):
        raise AssertionError("不安全 lock 不能交给 pip 解析")

    monkeypatch.setattr(subprocess, "run", unexpected_run)
    assert meta._runtime_satisfies_locked_versions(lock) is False


def test_lock_install_enforces_hashes(monkeypatch, tmp_path):
    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    target = tmp_path / "requirements.lock.txt"
    data = b"package==1 --hash=sha256:abc\n"

    result = meta._install_update_requirements(
        str(target), data, require_hashes=True
    )

    assert result.returncode == 0
    assert target.read_bytes() == data
    assert "--require-hashes" in captured["command"]
    assert captured["command"][-2:] == ["-r", str(target)]
