"""Install and verify the pinned Foundry dependency trees."""
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
LOCK = Path(__file__).with_name('dependencies.json')


def tree_hash(root):
    if not root.is_dir() or root.is_symlink():
        raise ValueError(f'{root.name}: expected a dependency directory')
    entries = []
    for folder, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [name for name in dirs if name != '.git']
        entries.extend(Path(folder)/name for name in (*dirs,*files) if name != '.git')
    result = sha256()
    for path in sorted(entries, key=lambda p: p.relative_to(root).as_posix().encode()):
        mode = path.lstat().st_mode
        kind = 'd' if stat.S_ISDIR(mode) else 'f'
        if kind == 'f' and not stat.S_ISREG(mode):
            raise ValueError(f'{root.name}: unexpected file type')
        result.update(path.relative_to(root).as_posix().encode() + b'\0')
        result.update(f'{kind}\0{stat.S_IMODE(mode):04o}\0'.encode())
        if kind == 'f':
            result.update(sha256(path.read_bytes()).digest())
    return result.hexdigest()


def verify(path, expected):
    result = tree_hash(path)
    if result != expected:
        raise ValueError(f'{path.name}: dependency tree differs ({result})')
    print(f'{path.name} {result}', flush=True)


def main():
    dependencies = json.loads(LOCK.read_bytes())
    lib = ROOT/'lib'
    lib.mkdir(exist_ok=True)
    missing = []
    for name,pin in dependencies.items():
        path = lib/name
        if path.exists() or path.is_symlink():
            verify(path,pin['sha256'])
        else:
            missing.append(name)
    if not missing:
        return
    with tempfile.TemporaryDirectory(prefix='dma-deps-') as name:
        scratch = Path(name)
        os.umask(0o022)
        refs = [f'{name}={dependencies[name]["repository"]}@rev={dependencies[name]["revision"]}' for name in missing]
        subprocess.run(['forge','install','--root',str(scratch),'--no-git',*refs],cwd=scratch,check=True)
        for name in missing:
            verify(scratch/'lib'/name,dependencies[name]['sha256'])
        with tempfile.TemporaryDirectory(prefix='.install-',dir=lib) as staging:
            for name in missing:
                temporary = Path(staging)/name
                shutil.copytree(scratch/'lib'/name,temporary,ignore=shutil.ignore_patterns('.git'))
                temporary.rename(lib/name)


if __name__ == '__main__':
    try:
        main()
    except (OSError,ValueError,subprocess.CalledProcessError) as error:
        raise SystemExit(str(error)) from None
