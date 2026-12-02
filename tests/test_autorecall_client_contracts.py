"""客户端契约测试：各家钩子的真实输入样例（tests/fixtures/autorecall_clients/<客户端>/cases.json）喂给 ob_hook.py。

样例来源写在每份 cases.json 的 sources 里：官方文档示例原样照抄、官方 schema、或能用的开源实现。
客户端改版后，重新取样例 / schema 放进来，这里会告诉你哪一条对不上。
"""

import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from unittest.mock import Mock

import pytest

from ombrebrain.autorecall import service
from ombrebrain.autorecall.client import install, ob_client, ob_gateway, ob_hook

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_autorecall_gateway import FakeOB, _wait  # noqa: E402

_ROOT = Path(__file__).resolve().parent / "fixtures" / "autorecall_clients"
_HOOK = Path(__file__).resolve().parents[1] / "src" / "ombrebrain" / "autorecall" / "client" / "ob_hook.py"


@pytest.fixture(params=[ob_hook, ob_gateway, ob_client, install], ids=["hook", "gateway", "sdk", "installer"])
def openers(request, monkeypatch):
    module = request.param
    direct = Mock()
    proxied = Mock()
    monkeypatch.setattr(module._DIRECT, "open", direct)
    monkeypatch.setattr(urllib.request, "urlopen", proxied)
    return module, direct, proxied


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_open_allows_http_and_https(openers, scheme):
    module, direct, proxied = openers
    remote = f"{scheme}://ob.example.test/"
    request = remote if module is install else urllib.request.Request(remote)
    local = urllib.request.Request(f"{scheme}://127.0.0.1/")

    assert module._open(request, 5) is proxied.return_value
    assert module._open(local, 5) is direct.return_value
    proxied.assert_called_once_with(request, timeout=5)
    direct.assert_called_once_with(local, timeout=5)


@pytest.mark.parametrize("url", ["file:///unused", "file://localhost/unused", "ftp://ob.example.test/"])
def test_open_rejects_other_schemes_before_opening(openers, url):
    module, direct, proxied = openers
    request = urllib.request.Request(url)
    with pytest.raises(ValueError):
        module._open(request, 5)
    if module is install:
        with pytest.raises(ValueError):
            module._open(url, 5)
    direct.assert_not_called()
    proxied.assert_not_called()


def test_hook_fingerprints_keep_legacy_values(tmp_path, monkeypatch):
    client_dir = tmp_path / "client"
    client_dir.mkdir()
    hook_source = client_dir / "ob_hook.py"
    hook_source.write_bytes(b"line 1\r\nline 2\r\n")
    monkeypatch.setattr(service, "__file__", str(tmp_path / "service.py"))
    monkeypatch.setattr(ob_hook, "__file__", str(hook_source))

    assert service.bundled_hook_hash() == "5e841ee02c64"
    assert ob_hook._script_hash() == "5e841ee02c64"


def _cases():
    out = []
    for path in sorted(_ROOT.glob("*/cases.json")):
        spec = json.loads(path.read_text(encoding="utf-8"))
        assert spec.get("sources"), f"{path} 没写样例来源"
        for case in spec["cases"]:
            out.append(pytest.param(path.parent, case, id=f"{spec['client']}:{case['name']}"))
    return out


def _schema(client_dir: Path, name: str) -> dict:
    return json.loads((client_dir / "schema" / f"{name}.schema.json").read_text(encoding="utf-8"))


@pytest.fixture
def ob():
    server = FakeOB()
    yield server
    server.server.shutdown()


@pytest.mark.parametrize("client_dir,case", _cases())
def test_client_contract(client_dir, case, ob, tmp_path):
    stdin = dict(case["stdin"])
    if "schema" in case:
        jsonschema = pytest.importorskip("jsonschema")
        jsonschema.validate(stdin, _schema(client_dir, case["schema"]))  # 样例本身符合官方 schema
    if "transcript_rows" in case:
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in case["transcript_rows"]),
                              encoding="utf-8")
        stdin["transcriptPath"] = str(transcript)

    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "OB_URL": ob.url, "OB_HOOK_TOKEN": "tok",
           "OB_RELAY": "0", "OB_RELAY_STATE": str(tmp_path / ".ob_relay.json")}
    result = subprocess.run([sys.executable, str(_HOOK), *case["argv"]], input=json.dumps(stdin, ensure_ascii=False),
                            capture_output=True, text=True, env=env, timeout=30)
    assert result.returncode == 0, result.stderr

    expected_out = case["expect_stdout"]
    if expected_out is None:
        assert result.stdout.strip() == ""
    else:
        produced = json.loads(result.stdout)
        assert produced == expected_out
        if "output_schema" in case:
            jsonschema = pytest.importorskip("jsonschema")
            jsonschema.validate(produced, _schema(client_dir, case["output_schema"]))  # 输出符合官方 schema

    post = case["expect_post"]
    if post is None:
        time.sleep(0.5)  # 存回复是交给后台发的，等它一会儿再确认确实没发
        assert ob.calls == []
        return
    assert _wait(lambda: any(c[0] == post["path"] for c in ob.calls), 10), f"OB 没收到 {post['path']}"
    body = [c[1] for c in ob.calls if c[0] == post["path"]][-1]
    for key, value in post.get("fields", {}).items():
        assert body.get(key) == value, f"{key}: {body.get(key)!r} != {value!r}"
    if "message" in post:
        message = body["messages"][-1]
        assert message["role"] == post["message"]["role"] and message["text"] == post["message"]["text"]
        assert message["key"].startswith(post["message"].get("key_prefix", ""))
    if "messages" in post:
        assert body["messages"] == post["messages"]
