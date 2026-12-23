"""Install the pinned Windows runtime beside the app, without importing user data."""
import base64
import hashlib
from http.client import HTTPException
import json
from importlib import metadata
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.parse import urlsplit
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SETUP = ROOT / 'setup'
RT = ROOT / '.runtime'
MARK = RT / 'ready'
NODE = RT / 'tools/node.exe'
CAPTURE = ROOT / 'nf/native/windows_capture.pyd'
NODE_URL = 'https://nodejs.org/dist/v24.21.0/win-x64/node.exe'
NODE_SHA = 'ba4e6d110e8c1592a1ecd390f6b05f3da124b13871a5be62b341a07a853c6c32'
CAP_SHA = '9464e5a6a05e980418eeab6b3a774441b4c737ba6bd596ff0d1eead3e48bf7aa'
NPM = {
    'bindings': ['bindings.js', 'LICENSE.md'],
    'file-uri-to-path': ['index.js', 'LICENSE'],
    'loopback-capture': ['dist/index.cjs', 'dist/index.mjs', 'LICENSE',
                         'prebuilds/win32-x64/loopback_capture_addon.node'],
}
PY = [sys.executable, '-I', '-B', '-X', 'utf8']


def check(ok, msg):
    if not ok:
        raise RuntimeError(msg)


def read(path):
    return json.loads(path.read_text('utf-8-sig'))


def fingerprint(p, kind='sha256'):
    with p.open('rb') as f:
        return hashlib.file_digest(f, kind).hexdigest()


def fetch(url, place, digest, size=None, kind='sha256'):
    check(url.startswith(('https://files.pythonhosted.org/', 'https://nodejs.org/dist/',
                          'https://registry.npmjs.org/')), '非指定来源')
    def verified(path):
        return (path.is_file() and (size is None or path.stat().st_size == size)
                and fingerprint(path, kind) == digest)

    if verified(place):
        print('  复用已校验的文件', place.name, flush=True)
        return place
    host = urlsplit(url).hostname
    partial = place.with_name(place.name + '.part')
    place.parent.mkdir(exist_ok=True, parents=True)
    for attempt in range(1, 4):
        print(f'  下载并校验 {place.name}（{host}，尝试 {attempt}/3）', flush=True)
        try:
            with urllib.request.urlopen(url, timeout=90) as inp, partial.open('wb') as out:
                check(inp.url.startswith('https://'), '拒绝不安全的重定向')
                for block in iter(lambda: inp.read(256 * 1024), b''):
                    out.write(block)
                    if out.tell() > (size or 150_000_000):
                        raise OSError('文件过大')
            if not verified(partial):
                raise OSError('内容不完整或校验失败')
            partial.replace(place)
            return place
        except (OSError, HTTPException) as err:
            if attempt == 3:
                raise RuntimeError(
                    f'{place.name} 下载或校验失败。请检查到 {host} 的网络连接、磁盘空间和写入权限，'
                    '然后重新运行 Start.cmd。已校验的其他组件会保留。'
                ) from err
            print('  下载或写入未完成，即将重试。', flush=True)
            time.sleep(2 * attempt)
        finally:
            partial.unlink(missing_ok=True)


def publish(p, data):
    if p.is_file() and p.read_bytes() == data:
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=p.parent, delete=False) as f:
        tmp = Path(f.name)
        f.write(data)
    try:
        tmp.replace(p)
    finally:
        tmp.unlink(missing_ok=True)


def install():
    cache = RT / 'downloads'
    wheels = []
    saved = []
    print('[2/4] 准备 Qt、音频与网络依赖', flush=True)
    for item in read(SETUP / 'python-lock.json'):
        name = item['filename']
        check(Path(name).name == name and name.endswith('.whl'), 'wheel 文件名异常')
        wheel = fetch(item['url'], cache/name, item['sha256'], item['bytes'])
        saved.append(wheel)
        if item['name'].replace('_', '-').lower() == 'windows-capture':
            with zipfile.ZipFile(wheel) as z:
                raw = z.read('windows_capture/windows_capture.pyd')
            check(hashlib.sha256(raw).hexdigest() == CAP_SHA, '窗口采集文件校验失败')
            publish(CAPTURE, raw)
        else:
            wheels.append(wheel)
    # Some Qt wheel entries exceed MAX_PATH even under short user folders.
    prefix = str(RT / 'tools')
    prefix = '\\\\?\\UNC\\' + prefix[2:] if prefix.startswith('\\\\') else '\\\\?\\' + prefix
    subprocess.run(PY + ['-m', 'pip', '--isolated', '--disable-pip-version-check',
                         'install', '--prefix', prefix, '--no-index', '--no-deps', '--no-cache-dir',
                         '--no-compile', '--quiet', '--force-reinstall', *wheels], check=True)
    print('[3/4] 准备本地音乐控制与音频采集', flush=True)
    if not NODE.is_file() or fingerprint(NODE) != NODE_SHA:
        node = fetch(NODE_URL, cache/'node.exe', NODE_SHA)
        node.replace(NODE)
    lock = read(ROOT / 'ncm_pkg/package-lock.json')['packages']
    for package, names in NPM.items():
        item = lock['node_modules/' + package]
        kind, b64 = item['integrity'].split('-', 1)
        check(kind == 'sha512', 'npm 校验类型不符')
        bundle = fetch(item['resolved'], cache/(package+'.tgz'), base64.b64decode(b64).hex(), kind=kind)
        saved.append(bundle)
        with tarfile.open(bundle, 'r:gz') as tgz:
            for rel in ['package.json', *names]:
                obj = tgz.getmember('package/' + rel)
                check(obj.isfile() and obj.size <= 20_000_000, rel + ' 类型或长度异常')
                with tgz.extractfile(obj) as f:
                    publish(ROOT / 'ncm_pkg/node_modules' / package / rel, f.read())
    return saved


def verify_manifest():
    # A git checkout has no archive manifest. Published ZIPs include one.
    manifest = ROOT / 'SHA256SUMS.txt'
    if not manifest.exists():
        return
    lines = manifest.read_text('utf-8').splitlines()
    check(lines, '压缩包文件清单为空，请重新完整解压。')
    for line in lines:
        digest, sep, name = line.partition('  ')
        file = (ROOT / name).resolve()
        check(sep and file.is_relative_to(ROOT) and file.is_file()
              and fingerprint(file) == digest, '压缩包文件校验失败 ' + name)


def smoke():
    """Check installed packages and render prerequisites in a disposable profile."""
    verify_manifest()
    check((RT / 'tools/Lib/site-packages/PySide6/plugins/platforms/qwindows.dll').is_file(),
          '缺少 Qt 桌面组件，请运行 Start.cmd --setup 修复。')
    check(fingerprint(NODE) == NODE_SHA and fingerprint(CAPTURE) == CAP_SHA,
          '本地控制或采集模块完整性异常')
    here = ROOT / 'ncm_pkg'
    lock = read(here / 'package-lock.json')['packages']
    for name, files in NPM.items():
        folder = here / 'node_modules' / name
        check(read(folder / 'package.json')['version'] == lock['node_modules/' + name]['version'],
              'Node 组件版本不匹配 ' + name)
        check(all((folder / f).is_file() for f in files), '缺少 Node 组件 ' + name)
    for entry in read(SETUP / 'python-lock.json'):
        if entry['name'] != 'windows-capture':
            check(metadata.version(entry['name']) == entry['version'],
                  'Python 依赖版本不匹配 ' + entry['name'])
    for name in ('audio-processes.wsf', 'index.html', 'audio-bar.html'):
        check((here / name).is_file(), '缺少本地服务文件 ' + name)
    config = read(here / 'config.json')
    check(isinstance(config, dict) and isinstance(config.get('exePath'), str), '本地服务配置格式错误')
    for name in ('server.js', 'audio.js', 'audio-levels.js', 'mcp-server.mjs'):
        subprocess.run([NODE, '--check', name], check=True, cwd=here)
    subprocess.run([NODE, '-e', "if(typeof require('loopback-capture').LoopbackCapture!=='function')process.exit(2)"],
                   check=True, cwd=here)
    subprocess.run(PY + ['-m', 'pip', '--isolated', '--disable-pip-version-check', 'check'], check=True)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as testhome:
        os.environ.update(QT_QPA_PLATFORM='offscreen', NETEASEFLIGHT_HOME=testhome)
        subprocess.run(PY + [ROOT/'main.py', '--help'], check=True, cwd=ROOT, stdout=subprocess.DEVNULL)
        sys.path.insert(0, str(ROOT))
        from PySide6.QtWidgets import QApplication
        from PySide6.QtGui import QImage, QFontDatabase
        import requests, psutil, comtypes, pycaw.pycaw
        import nf
        from nf import app, ncm_console, config
        from nf.ui import overlay, quick_panel, lyric_window, glass_wgc
        check(Path(ncm_console._node_exe()).resolve() == NODE.resolve(), 'Node 路径不匹配')
        check(ncm_console._pkg_dir() == here, '控制服务目录不匹配')
        check(glass_wgc._load_native() is not None, '无法载入窗口采集组件')
        qt = QApplication.instance() or QApplication([])
        for name in ('Inter.ttf', 'NotoSansSC.ttf'):
            face = ROOT / 'nf/assets/fonts' / name
            check(QFontDatabase.addApplicationFont(str(face)) >= 0, '无法加载 ' + name)
        for p in [ROOT/'release_assets/NeteaseFloat.ico', *ROOT.glob('nf/assets/*.png')]:
            check(not QImage.fromData(p.read_bytes()).isNull(), '图片解码失败 ' + p.name)
        print(f'NeteaseFloat {nf.__version__} 已通过离屏自检。', flush=True)


def main():
    check(os.name == 'nt' and sys.version_info[:3] == (3, 13, 17) and sys.maxsize > 2**32,
          '请解压完整目录，使用 Start.cmd 启动 Windows x64 运行环境。')
    check(Path(sys.executable).resolve().parent == (RT/'tools').resolve(), 'Python 路径不匹配')
    os.chdir(ROOT)
    for key in ('NODE_OPTIONS', 'NODE_PATH', 'PYTHONPATH', 'PYTHONHOME', 'NETEASEFLIGHT_HOME'):
        os.environ.pop(key, None)
    os.environ['PATH'] = os.pathsep.join([str(RT/'tools'), str(RT/'tools/Lib/site-packages/PySide6'), os.environ['PATH']])
    if sys.argv[1:] == ['--check']:
        smoke()
        return
    check(len(sys.argv) == 1, '未知参数')
    import msvcrt
    with (RT / 'installer.lock').open('a+b') as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError('另一个安装窗口可能正在运行，请等待其完成后再启动。') from exc
        if MARK.is_file() and subprocess.call(PY + [Path(__file__), '--check']) == 0:
            return
        MARK.unlink(missing_ok=True)
        saved = install()
        print('[4/4] 离屏自检，不启动音乐客户端', flush=True)
        subprocess.run(PY + [Path(__file__), '--check'], check=True)
        MARK.write_text('ok\n', encoding='ascii')
        # Keep complete, verified downloads until *all* installation stages pass.
        for path in saved:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                print('  下载缓存正在使用，已保留', path.name)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        sys.exit('已取消。再次运行 Start.cmd 可复用已校验的下载。')
    except (FileNotFoundError, ImportError) as exc:
        sys.exit(f'缺少运行组件。请完整解压并运行 Start.cmd --setup。详细信息 {exc}')
    except PermissionError as exc:
        sys.exit(f'文件被占用或没有写入权限。请先退出灵动岛并使用个人可写目录。详细信息 {exc}')
    except subprocess.CalledProcessError as exc:
        sys.exit(f'依赖安装或自检失败（返回码 {exc.returncode}），请检查上方提示并重试 Start.cmd --setup。')
    except (OSError, RuntimeError, ValueError, tarfile.TarError, zipfile.BadZipFile) as exc:
        sys.exit(f'未完成安装或自检。{exc}')
