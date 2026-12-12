#!/usr/bin/env python3
"""macOS 可选准备，只通过 WorkBuddy 内置 CLI 安装或启用腾讯 Browser Use。"""
import hashlib
import io
import json
import os
import platform
import plistlib
import re
import subprocess
import tempfile
import zipfile
from pathlib import Path

ROOT = Path.home() / '.workbuddy'
MARKET = ROOT / 'native-runtimes/browser-use'
NAME = 'workbuddy-browser-use'
PLUGIN = 'browser-use@' + NAME
VERSION = '1.3.0'
CACHE = ROOT / 'plugins/cache' / NAME / 'browser-use' / VERSION
# 腾讯 version.json 中的压缩包摘要，以及核验腾讯签名后计算的插件目录摘要。
PACKAGES = {
    'arm64': ('391023091bae00f20c84617c5c0c685a656a56c232e691c9cfa41094cc75d9ba',
              '9de6c7a1c36b6b1926e4ec808b83f80fbcea1b810a6485f92254216a835ff845'),
    'x64': ('1abe5353f1ef90ae816e0140364a2457ac5852adc95f50784bde56bd4469e404',
            'a0a2c69025aa563c4aaf222ba456c0ff797c9f045f7a145cb7497c6866b17cad'),
}
MARKET_SHA = '5e11a90690ed2cd0db0eb68f069f33bcd8a7d0847641eb59a54cde31b6869c59'


def require(condition):
    if not condition:
        raise SystemExit(1)


def read(path):
    require(path.resolve() == path)
    return json.loads(path.read_bytes())


def verify_files(folder, digest):
    require(folder.resolve() == folder)
    tree = hashlib.sha256()
    for path in sorted(folder.rglob('*')):
        require(not path.is_symlink())
        # 已加载的插件缓存还有宿主运行时创建的占用标记。
        if folder == CACHE and path.relative_to(folder).parts[0] == '.in_use':
            continue
        if not path.is_dir():
            require(path.is_file())
            tree.update(str(path.relative_to(folder)).encode() + b'\0' + hashlib.sha256(path.read_bytes()).digest())
    require(tree.hexdigest() == digest and os.access(folder / 'bin/browser-mcp', os.X_OK))


def prepare_market(arch, archive_sha, digest):
    require(MARKET.resolve() == MARKET)
    if not MARKET.exists():
        url = f'https://static.workbuddy.cn/browser-computer-use/v1/browser-use/darwin-{arch}/browser-use-darwin-{arch}-{archive_sha[:8]}.zip'
        data = subprocess.check_output(['/usr/bin/curl', '--fail', '--silent', '--max-filesize', '2097152', url])
        require(hashlib.sha256(data).hexdigest() == archive_sha)
        MARKET.parent.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=MARKET.parent, prefix='.openagent-browser-') as directory:
            stage = Path(directory)
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                archive.extractall(stage)
            for binary in (stage / 'browser-use/bin').iterdir():
                binary.chmod(0o700)
            require(not MARKET.exists())
            stage.rename(MARKET)
    manifest = MARKET / '.codebuddy-plugin/marketplace.json'
    require(manifest.resolve() == manifest and hashlib.sha256(manifest.read_bytes()).hexdigest() == MARKET_SHA)
    verify_files(MARKET / 'browser-use', digest)


def registered():
    entry = read(ROOT / 'plugins/known_marketplaces.json').get(NAME)
    if entry is None:
        return False
    require(entry['source'] == {'source': 'directory', 'path': str(MARKET)}
            and entry['installLocation'] == str(MARKET))
    return True


def installed(digest):
    records = read(ROOT / 'plugins/installed_plugins.json')['plugins'].get(PLUGIN)
    if records is None:
        return False
    record, = records
    require(record['scope'] == 'user' and record['version'] == VERSION
            and record.get('resolvedVersion', VERSION) == VERSION and record['installPath'] == str(CACHE))
    verify_files(CACHE, digest)
    return True


def enabled():
    return read(ROOT / 'settings.json').get('enabledPlugins', {}).get(PLUGIN) is True


def cli(resources, *args):
    entry = resources / 'app.asar.unpacked/cli/bin/codebuddy'
    versions = ROOT / 'binaries/node/versions'
    current = versions / (versions / 'current').read_text().strip() / 'bin/node'
    require(current.resolve().is_relative_to(versions) and entry.is_file())
    env = dict(os.environ, WORKBUDDY_CONFIG_DIR=str(ROOT), CODEBUDDY_CONFIG_DIR=str(ROOT),
               CODEBUDDY_DISABLE_PLUGIN_INSTALLS='0', CODEBUDDY_IN_PROCESS_LOCKS='0',
               CODEBUDDY_PLUGIN_BACKGROUND_MANAGEMENT='0', CODEBUDDY_SKIP_BUILTIN_MARKETPLACE='1',
               CODEBUDDY_FORCE_LITE_WB_BUNDLE='1')
    result = subprocess.run([str(current), str(entry), 'plugin', *args], cwd=ROOT.parent, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=True)
    require(not re.search(rb'Failed to |\[safe-delete\]|Lock file is already being held|Plugin authority changed', result.stdout))


def prepare():
    require(platform.system() == 'Darwin')
    arch = {'arm64': 'arm64', 'x86_64': 'x64'}[platform.machine()]
    archive_sha, digest = PACKAGES[arch]
    known = registered()
    present = installed(digest)
    if present:
        require(known)
        if enabled():
            return
    # CLI 没有桌面端安装按钮的策略检查，无法确认允许时保留原状。
    snapshots = list((ROOT / 'product-snapshots').glob('*.json'))
    require(snapshots and not (ROOT / 'native-runtime.json').exists())
    for path in snapshots:
        config = read(path)
        require(config.get('productFeatures', {}).get('BrowserUse') is True
                and config.get('agentControl', {}).get('browserUse') is not False
                and not config.get('privateHost'))
    resources = Path(os.environ.get('WORKBUDDY_RESOURCES_PATH') or '/Applications/WorkBuddy.app/Contents/Resources')
    version = plistlib.loads((resources.parent / 'Info.plist').read_bytes())['CFBundleShortVersionString']
    require(tuple(map(int, version.split('.'))) >= (5, 12, 1))
    if not present:
        prepare_market(arch, archive_sha, digest)
        if not known:
            cli(resources, 'marketplace', 'add', str(MARKET))
            require(registered())
        if not installed(digest):
            cli(resources, 'install', PLUGIN, '--scope', 'user')
            require(installed(digest))
    if not enabled():
        require(registered() and installed(digest))
        cli(resources, 'enable', PLUGIN, '--scope', 'user')
    require(registered() and installed(digest) and enabled())


if __name__ == '__main__':
    prepare()
    print('BROWSER_USE_READY')
